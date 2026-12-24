/*
 * The Arduino wrapper (R3-fw-3): the `fleetforge` component's second consumer, after
 * agent/main/agent_main.c. See Fleetforge.h for the API and what the library owns.
 *
 * It reaches the component through the public include/ only, plus ONE private setter,
 * ff_identity_set_app_versions() (ff_identity_internal.h), which exists because an Arduino
 * build's esp_app_desc_t.version is the core's IDF string, not the maker's version
 * (R3-spec-3 side finding). It does not include Arduino.h: it needs FreeRTOS, esp_* and
 * ff_* only, which keeps the core's headers away from this library's -Werror.
 *
 * The ESP-IDF build never compiles this file (the component's CMake SRCS is an explicit
 * list of .c files), and the body is guarded by ARDUINO anyway, so an ESP-IDF PlatformIO
 * consumer that globs src/ gets an empty object.
 *
 * Three things here are the library's rollback posture (CRITICAL.md: "Device-side confirm
 * timer / rollback path"), and a reviewer should find all three before anything else:
 *
 *  1. The build REFUSES a configuration that cannot roll back (#error below). A runtime
 *     check would be a warning nobody reads on a board nobody can reach.
 *  2. verifyRollbackLater() is overridden to return true. Arduino's initArduino() runs
 *     `if (!verifyRollbackLater()) { if PENDING_VERIFY && verifyOta() ->
 *     esp_ota_mark_app_valid_cancel_rollback(); }` BEFORE setup(), and the core's weak
 *     default returns false: left alone, every OTA'd Arduino image confirms itself at boot
 *     and automatic rollback is silently gone. The override lives in THIS translation unit,
 *     next to begin(), on purpose: PlatformIO links a library as a static archive, and an
 *     archive member is linked only when something pulls it in. begin() is what pulls this
 *     one in, so a sketch that calls begin() always carries the override, and a sketch that
 *     never calls it carries neither the override nor any of the library.
 *  3. begin() arms the confirm timer before anything that can fail or wait, exactly as
 *     agent_main.c's app_main does (R2-fw-4). Confirmation itself happens only inside
 *     ff_mqtt_run, on the announce PUBACK; nothing in this file confirms, marks or reboots.
 *
 * And one is the library's crash posture (R5-fw-6): right after the arm, begin() asks
 * ff_safe_mode_check() whether this boot is in safe mode (three crash resets within 60 s on
 * this confirmed image). If it is, begin() starts the library and then holds the calling
 * task forever (hold_in_safe_mode()), so the rest of setup() and loop() never run and the
 * board stays reachable for an update. It never reboots out of it.
 */

#if defined(ARDUINO)

#include "sdkconfig.h"

#if !CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE
#error "Fleetforge needs CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y: without it an OTA'd image that cannot reach the fleet can never roll back. The stock Arduino-ESP32 core has it; remove the custom_sdkconfig / sdkconfig line that turns it off."
#endif

#include "Fleetforge.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>

#include "esp_err.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "ff_cfg.h"
#include "ff_enroll.h"
#include "ff_identity.h"
#include "ff_identity_internal.h"
#include "ff_lib_version.h"
#include "ff_log.h"
#include "ff_mqtt.h"
#include "ff_net.h"
#include "ff_progress.h"
#include "ff_safe_mode.h"
#include "ff_safe_window.h"
#include "ff_sec.h"
#include "ff_selftest.h"
#include "ff_sleep.h"
#include "ff_store.h"
#include "ff_telemetry.h"
#include "ff_time.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"

static const char *TAG = "ff-lib";

/* The same numbers as agent_main.c, for the same reasons (see the comments there). */
#define NET_TIMEOUT_MS 30000
#define SNTP_TIMEOUT_MS 15000
#define ENROLL_RETRY_MIN_MS 60000
#define ENROLL_RETRY_MAX_MS 900000

/* The task app_main runs in, on the agent: CONFIG_ESP_MAIN_TASK_STACK_SIZE=8192
 * (agent/sdkconfig.defaults), priority ESP_TASK_MAIN_PRIO (1), core 0. The Arduino core's
 * own main task is 4096, too small for the TLS handshake ff_enroll does. */
#define FF_TASK_STACK 8192
#define FF_TASK_PRIO 1
#define FF_TASK_CORE 0

/* Every ESP_LOG tag in the component plus this file's. The stock core builds with
 * CONFIG_LOG_DEFAULT_LEVEL=ERROR and initArduino() sets "*" to it before setup(), which
 * would leave the serial console — this library's diagnostic surface, the enrollment
 * console reads it — showing errors only. library.json compiles the library with
 * LOG_LOCAL_LEVEL=ESP_LOG_INFO so the lines exist; this raises the runtime level for
 * exactly these tags and nothing of the sketch's or the core's.
 * tests/test_arduino_library.py pins this list to the TAGs in src/. */
static const char *const FF_LOG_TAGS[] = {
    "ff-cfg", "ff-enroll", "ff-eth", "ff-id", "ff-lib", "ff-log", "ff-mqtt", "ff-net",
    "ff-ota", "ff-ota-delta", "ff-progress", "ff-safe", "ff-safemode", "ff-sec",
    "ff-selftest", "ff-sleep", "ff-softap", "ff-store", "ff-tel", "ff-thread", "ff-time",
    "ff-txn", "ff-wifi",
};

FleetforgeClass Fleetforge;

static bool s_started;

/* See the file header, point 2. C linkage: the core declares it in a .c file. */
extern "C" bool verifyRollbackLater(void)
{
    return true;
}

/* Park, as agent_main.c does: the failures no retry can fix. Report HALTED once, then say
 * why every five minutes, forever. Never reboots, never returns. On an unconfirmed OTA
 * image the confirm timer armed in begin() still rolls back. */
static void park(const char *reason) __attribute__((noreturn));
static void park(const char *reason)
{
    ff_progress_report(FF_PROGRESS_HALTED, reason);

    while (true) {
        ESP_LOGE(TAG, "halted: %s", reason);
        vTaskDelay(pdMS_TO_TICKS(300000));
    }
}

/* Safe mode (R5-fw-6): park()'s twin, for a boot whose sketch crashed three times within 60 s.
 * The library runs (it was started just before); the sketch does not: begin() never returns,
 * so the rest of setup() and loop() are held until an update, a reboot command or a power
 * cycle. Says so every five minutes. Never reboots, never returns, never reports a stage:
 * safe mode is not `halted`. */
static void hold_in_safe_mode(void) __attribute__((noreturn));
static void hold_in_safe_mode(void)
{
    while (true) {
        ESP_LOGW(TAG, "safe mode: setup() and loop() are not running — only the fleetforge "
                      "agent is (an update, a reboot command or a power cycle leaves)");
        vTaskDelay(pdMS_TO_TICKS(300000));
    }
}

/* agent_main.c's recipe. initArduino() has already run nvs_flash_init() (with its own
 * erase on the same two errors), so this is normally a second init that returns ESP_OK. */
static esp_err_t nvs_ready(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_LOGW(TAG, "nvs is unusable (%s) — erasing it. ANY STORED CREDENTIAL IS NOW "
                      "GONE and this board will need a fresh enrollment token.",
                 esp_err_to_name(err));
        err = nvs_flash_erase();
        if (err == ESP_OK) {
            err = nvs_flash_init();
        }
    }
    return err;
}

/* agent_main.c's enroll ladder, unchanged: retry what can change, park on a refusal. */
static void enroll_until_credentialed(const ff_cfg_t *cfg, ff_cred_t *cred)
{
    uint32_t backoff_ms = ENROLL_RETRY_MIN_MS;
    while (true) {
        ff_progress_report(FF_PROGRESS_ENROLLING, NULL);

        esp_err_t err = ff_enroll(cfg, cred);
        if (err == ESP_OK) {
            /* Persist BEFORE connecting: the password exists exactly once. */
            if (ff_store_save(cred) != ESP_OK) {
                park("the credential could not be written to NVS");
            }
            ff_progress_report(FF_PROGRESS_ENROLLED, NULL);
            return;
        }
        if (err == ESP_ERR_INVALID_RESPONSE || err == ESP_ERR_INVALID_ARG) {
            park("this board's enrollment token was refused for good — re-flash ff_cfg "
                 "with a fresh ffe_ token (POST /v1/enrollment-tokens)");
        }
        ESP_LOGW(TAG, "retrying enrollment in %" PRIu32 " s", backoff_ms / 1000);
        vTaskDelay(pdMS_TO_TICKS(backoff_ms));
        backoff_ms = backoff_ms * 2 > ENROLL_RETRY_MAX_MS ? ENROLL_RETRY_MAX_MS : backoff_ms * 2;
    }
}

/* esp_netif_init() and the default event loop may already exist: the core, or a sketch
 * that ignored the header's advice, can have created them. That is not an error here. */
static bool created_or_existing(esp_err_t err)
{
    return err == ESP_OK || err == ESP_ERR_INVALID_STATE;
}

/* agent_main.c's app_main after its fault-test blocks, calling the public ff_* only. */
static void fleetforge_task(void *arg)
{
    (void)arg;

    ESP_LOGI(TAG, "fleetforge library %s, firmware %s", FF_LIB_VERSION,
             ff_identity_fw_version());

    if (nvs_ready() != ESP_OK) {
        park("nvs cannot be mounted, so no credential can be stored");
    }

    ff_cfg_t cfg;
    if (ff_cfg_load(&cfg) != ESP_OK) {
        park("no usable ff_cfg partition — flash it at the partition table's ff_cfg offset "
             "(agent/tools/ff_cfg.py)");
    }
    ff_cfg_log(&cfg);

    /* S0-fw-4: a token this board has not seen before means re-enroll. Not fatal. */
    (void)ff_store_sync_token(cfg.token);

    ff_progress_init(&cfg);

    if (ff_identity_init() != ESP_OK) {
        park("no eFuse MAC, therefore no device_id");
    }

    if (!created_or_existing(esp_netif_init())) {
        park("esp_netif_init failed");
    }
    if (!created_or_existing(esp_event_loop_create_default())) {
        park("the default event loop could not be created");
    }

    while (ff_net_bring_up(&cfg, pdMS_TO_TICKS(NET_TIMEOUT_MS)) != ESP_OK) {
        ESP_LOGW(TAG, "no network yet; waiting for the link");
        vTaskDelay(pdMS_TO_TICKS(5000));
    }

    ff_progress_report(FF_PROGRESS_LINK_UP, ff_cfg_link_name(cfg.link));
    if (esp_reset_reason() == ESP_RST_BROWNOUT) {
        ff_progress_report(FF_PROGRESS_BROWNOUT,
                           "the 3.3 V rail collapsed during the previous boot");
    }

    (void)ff_time_sync(cfg.ntp, SNTP_TIMEOUT_MS);
    ff_progress_report(FF_PROGRESS_TIME_SYNCED, NULL);

    ff_cred_t cred;
    esp_err_t stored = ff_store_load(&cred);
    if (stored == ESP_ERR_NVS_NOT_FOUND) {
        enroll_until_credentialed(&cfg, &cred);
    } else if (stored != ESP_OK) {
        /* Deliberately NOT enrolling: that would burn a second single-use token. */
        park("the stored credential is present but unusable; erase NVS to re-enroll");
    } else if (!ff_store_matches_api_base(&cred, cfg.api_base)) {
        ESP_LOGW(TAG, "this board holds a credential issued by %s but ff_cfg now points at "
                      "%s. Keeping the credential, but the broker may refuse it.",
                 cred.api_base, cfg.api_base);
    }

    /* Never returns. */
    esp_err_t err = ff_mqtt_run(&cfg, &cred);
    ESP_LOGE(TAG, "the mqtt session could not be started: %s", esp_err_to_name(err));
    park("no mqtt session");
}

bool FleetforgeClass::begin(const char *fw_version)
{
    /* Before the timer, and unable to fail or return: so that the timer's own line ("OTA
     * boot: N s from now to reach the fleet or roll back") reaches the console. */
    for (size_t i = 0; i < sizeof FF_LOG_TAGS / sizeof FF_LOG_TAGS[0]; i++) {
        esp_log_level_set(FF_LOG_TAGS[i], ESP_LOG_INFO);
    }

    /* R2-fw-4, FIRST of everything that can fail: see the file header, point 3. Inert on
     * a serially flashed image; idempotent on a second call. */
    ff_mqtt_arm_confirm_timer();

    /* R5-fw-6, right after the arm and before the twice-called check, so the first call is
     * the one that counts (it is idempotent). Needs no NVS and no netif. */
    const bool safe_mode = ff_safe_mode_check();

    if (s_started) {
        ESP_LOGE(TAG, "Fleetforge.begin() was called twice; the second call is ignored");
        return false;
    }
    if (ff_identity_set_app_versions(fw_version, FF_LIB_VERSION) != ESP_OK) {
        ESP_LOGE(TAG, "Fleetforge.begin(fw_version): the version must be 1-31 printable "
                      "ASCII characters, e.g. \"1.0.0\"; the library is not started");
        return false;
    }
    if (xTaskCreatePinnedToCore(fleetforge_task, "fleetforge", FF_TASK_STACK, NULL,
                                FF_TASK_PRIO, NULL, FF_TASK_CORE) != pdPASS) {
        ESP_LOGE(TAG, "cannot create the fleetforge task (out of memory?); the library is "
                      "not started");
        return false;
    }
    s_started = true;
    if (safe_mode) {
        hold_in_safe_mode(); /* the library runs; setup() and loop() do not (file header) */
    }
    return true;
}

/* R4-fw-2: the maker API, through the component's public include/ (ff_telemetry.h). */
bool FleetforgeClass::metric(const char *name, double value)
{
    return ff_telemetry(name, value) == ESP_OK;
}

/* R5-fw-1: the maker API (ff_selftest.h). The sketch's callback takes no arguments and
 * answers through selfTestDone(), so the C function always says "pending"; an answer the
 * sketch gave inside its callback has already won (first answer wins). */
static void (*s_sketch_selftest)();

static ff_selftest_result_t sketch_selftest(void *, char *, size_t)
{
    s_sketch_selftest();
    return FF_SELFTEST_PENDING;
}

bool FleetforgeClass::onSelfTest(void (*test)())
{
    if (test == nullptr || s_sketch_selftest != nullptr) {
        return false;
    }
    s_sketch_selftest = test;
    if (ff_set_selftest(sketch_selftest, nullptr) != ESP_OK) {
        s_sketch_selftest = nullptr;
        return false;
    }
    return true;
}

bool FleetforgeClass::selfTestDone(bool passed, const char *reason)
{
    return ff_selftest_report(passed, reason) == ESP_OK;
}

/* R5-fw-5: the maker API (ff_safe_window.h). The sketch's rule takes no arguments; the C rule
 * forwards its answer. Called only from the library's own tasks, never from an ISR or the
 * esp_timer task. */
static bool (*s_sketch_safe_window)();

static bool sketch_safe_window(void *)
{
    return s_sketch_safe_window();
}

bool FleetforgeClass::onSafeWindow(bool (*isSafe)())
{
    if (isSafe == nullptr || s_sketch_safe_window != nullptr) {
        return false;
    }
    s_sketch_safe_window = isSafe;
    if (ff_set_safe_window_cb(sketch_safe_window, nullptr) != ESP_OK) {
        s_sketch_safe_window = nullptr;
        return false;
    }
    return true;
}

/* R5-fw-7: the maker API (ff_sleep.h), one call each. The enumerators are mapped explicitly,
 * so the Arduino enum's values never have to match the C one's. */
bool FleetforgeClass::setPowerClass(PowerClass powerClass, uint32_t wakeIntervalSeconds)
{
    ff_power_class_t power_class;
    switch (powerClass) {
    case ALWAYS_ON:
        power_class = FF_POWER_ALWAYS_ON;
        break;
    case SLEEPY:
        power_class = FF_POWER_SLEEPY;
        break;
    default:
        return false;
    }
    return ff_set_power_class(power_class, wakeIntervalSeconds) == ESP_OK;
}

bool FleetforgeClass::isConnected()
{
    return ff_is_connected();
}

bool FleetforgeClass::isReadyForSleep()
{
    return ff_is_ready_for_sleep();
}

bool FleetforgeClass::logf(char level, const char *fmt, ...)
{
    if (fmt == nullptr) {
        return false;
    }
    char buf[192];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    return ff_logf(level, "%s", buf) == ESP_OK;
}

bool FleetforgeClass::getSecret(const char *key, char *buf, uint32_t cap)
{
    return ff_get_secret(key, buf, cap) == ESP_OK;
}

bool FleetforgeClass::setOfflineMode(bool offline)
{
    return ff_set_offline_mode(offline) == ESP_OK;
}

#endif /* ARDUINO */
