/* Fleetforge sleepy MicroSurface v1 node (UI-5, UI-6, UI-9). */
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "esp_attr.h"
#include "esp_err.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "ff_cfg.h"
#include "ff_identity.h"
#include "ff_log.h"
#include "ff_micro_surface.h"
#include "ff_micro_surface_http.h"
#include "ff_ms_cache.h"
#include "ff_ms_esp_http.h"
#include "ff_ms_wake.h"
#include "ff_safe_window.h"
#include "ff_sec.h"
#include "ff_selftest.h"
#include "ff_sleep.h"
#include "ff_store.h"
#include "ff_telemetry.h"
#include "fleetforge_start.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "panel_stub.h"
#include "panel_waveshare_397.h"
#include "sdkconfig.h"

static const char *TAG = "surface-node";

#define SURFACE_RX_BUF_BYTES 16384u
#define SLEEP_WAIT_LIMIT_US (15LL * 1000000LL)
#define PENDING_VERIFY_WAIT_US (310LL * 1000000LL)
#define BATTERY_OFFLINE_CONNECT_US (20LL * 1000000LL)
#define USB_DEFAULT_POLL_S 60u
#define USB_MIN_POLL_S 30u
#define USB_MAX_POLL_S 3600u
#define VBUS_UNPLUG_DEBOUNCE_TICKS 2u

RTC_DATA_ATTR static ms_rtc_state_t s_rtc_state;
static ms_ui_guard_t s_ui_guard;

static bool safe_to_reboot(void *ctx)
{
    (void)ctx;
    return ms_ui_guard_is_safe(&s_ui_guard);
}

static ff_selftest_result_t on_selftest(void *ctx, char *reason, size_t len)
{
    (void)ctx, (void)reason, (void)len;
    return FF_SELFTEST_PENDING;
}

static ms_wake_reason_t detect_wake_reason(void)
{
    esp_sleep_wakeup_cause_t cause = esp_sleep_get_wakeup_cause();
    if (cause == ESP_SLEEP_WAKEUP_EXT1) return MS_WAKE_EXT1_BUTTON;
    if (cause == ESP_SLEEP_WAKEUP_TIMER) return MS_WAKE_TIMER;
    return MS_WAKE_COLD;
}

static bool is_pending_verify_boot(void)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    if (running == NULL || esp_ota_get_state_partition(running, &state) != ESP_OK) {
        return false;
    }
    return state == ESP_OTA_IMG_PENDING_VERIFY;
}

#if CONFIG_MS_FAULT_INJECT_MODE != 0
static int fault_inject_transport(void *ctx, const ms_http_request_t *req, ms_http_response_t *resp)
{
    (void)ctx, (void)req;
#if CONFIG_MS_FAULT_INJECT_MODE == 1
    static const char k_bad[] = "{\"v\":1,\"gen\":1,\"etag\":\"e1\",\"title\":\"bad\\u0000\"}";
    size_t n = sizeof(k_bad) - 1u;
    if (n > resp->body_cap) n = resp->body_cap;
    memcpy(resp->body_buf, k_bad, n);
    resp->status_code = 200;
    resp->body_len = n;
    return 0;
#elif CONFIG_MS_FAULT_INJECT_MODE == 2
    (void)resp;
    return -1;
#else
    static const char k_ok[] =
        "{\"v\":1,\"gen\":1,\"etag\":\"inj1\",\"title\":\"Node\","
        "\"blocks\":[{\"kind\":\"card\",\"id\":\"c1\",\"label\":\"Status\",\"value\":\"ok\"}]}";
    size_t n = sizeof(k_ok) - 1u;
    if (n > resp->body_cap) n = resp->body_cap;
    memcpy(resp->body_buf, k_ok, n);
    resp->status_code = 200;
    resp->body_len = n;
    return 0;
#endif
}
#endif

static void report_selftest_verdict(const ms_wake_result_t *res)
{
    bool st_ok = false;
    const char *st_reason = NULL;
    ms_verdict_action_t act = ms_selftest_verdict_ex(
        res, is_pending_verify_boot(), MS_SELFTEST_POLICY_ALLOW_DEGRADED, &st_ok, &st_reason);
    ESP_LOGI(TAG, "selftest verdict act=%d ok=%d reason=%s",
             (int)act, st_ok ? 1 : 0, st_reason != NULL ? st_reason : "none");
    if (act == MS_VERDICT_DEFER) {
        return;
    }
    if (!st_ok) {
        /* Give ff_log's 5 s flush loop one window to ship diagnostic lines before rollback. */
        vTaskDelay(pdMS_TO_TICKS(5500));
    }
    for (int attempt = 0; attempt < 25; attempt++) {
        if (ff_selftest_report(st_ok, st_reason) != ESP_ERR_INVALID_STATE) {
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(100));
    }
}

static bool run_surface_cycle(const ms_http_client_t *client,
                              const ms_panel_port_t *panel,
                              const ms_cache_port_t *cache_port_ptr,
                              ms_wake_reason_t reason,
                              bool force_full_refresh,
                              ms_wake_result_t *out_res,
                              uint32_t *out_refresh_s)
{
    char *rx_buf = (char *)calloc(1u, SURFACE_RX_BUF_BYTES);
    ms_surface_t *work_surface = (ms_surface_t *)calloc(1u, sizeof(ms_surface_t));
    if (rx_buf == NULL || work_surface == NULL) {
        free(rx_buf);
        free(work_surface);
        ESP_LOGE(TAG, "out of heap allocating surface buffers");
        return false;
    }

    ms_ui_guard_enter(&s_ui_guard);
    (void)ms_wake_cycle(client, panel, cache_port_ptr, &s_rtc_state, reason,
                        force_full_refresh, rx_buf, SURFACE_RX_BUF_BYTES,
                        NULL, work_surface, out_res);
    ms_ui_guard_leave(&s_ui_guard);

    if (out_refresh_s != NULL && work_surface->refresh_s > 0) {
        uint32_t r = (uint32_t)work_surface->refresh_s;
        if (r < USB_MIN_POLL_S) r = USB_MIN_POLL_S;
        if (r > USB_MAX_POLL_S) r = USB_MAX_POLL_S;
        *out_refresh_s = r;
    }

    free(work_surface);
    free(rx_buf);
    return true;
}

static void emit_wake_telemetry(ms_wake_reason_t reason, const ms_wake_result_t *res,
                                bool on_usb, int battery_pct, int64_t boot_us)
{
    size_t free_int = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    size_t largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    uint32_t awake_ms = (uint32_t)((esp_timer_get_time() - boot_us) / 1000LL);
    int refresh_ms = waveshare_397_last_refresh_ms();

    ESP_LOGI(TAG, "ms_wake reason=%d outcome=%d http=%d parse=%d aldo3=%d stale=%d gen=%lld "
                  "ih=%u lb=%u awake_ms=%u vbus=%d bat=%d",
             (int)reason, (int)res->outcome, (int)res->http_status, (int)res->parse_status,
             res->panel_initialized ? 1 : 0, res->stale ? 1 : 0, (long long)res->gen,
             (unsigned)free_int, (unsigned)largest, (unsigned)awake_ms,
             on_usb ? 1 : 0, battery_pct);

    (void)ff_telemetry("ms_wake_outcome", (double)res->outcome);
    (void)ff_telemetry("ms_panel_init", res->panel_initialized ? 1.0 : 0.0);
    (void)ff_telemetry("ms_http_status", (double)res->http_status);
    (void)ff_telemetry("free_internal_heap", (double)free_int);
    (void)ff_telemetry("largest_free_block", (double)largest);
    (void)ff_telemetry("awake_ms", (double)awake_ms);
    (void)ff_telemetry("wake_cause", (double)reason);
    (void)ff_telemetry("vbus", on_usb ? 1.0 : 0.0);
    (void)ff_telemetry("battery_pct", (double)battery_pct);
    if (res->rendered && refresh_ms >= 0) {
        (void)ff_telemetry("epd_refresh_ms", (double)refresh_ms);
    }
    (void)ff_logf('I', "wake=%d out=%d aldo3=%d http=%d lb=%u ih=%u ms=%u vbus=%d bat=%d fw=%s",
                  (int)reason, (int)res->outcome, res->panel_initialized ? 1 : 0,
                  (int)res->http_status, (unsigned)largest, (unsigned)free_int,
                  (unsigned)awake_ms, on_usb ? 1 : 0, battery_pct, ff_identity_fw_version());
}

static void wait_sleep_ready(void)
{
    int64_t limit_us = is_pending_verify_boot() ? PENDING_VERIFY_WAIT_US : SLEEP_WAIT_LIMIT_US;
    int64_t t0 = esp_timer_get_time();
    while (!ff_is_ready_for_sleep() && (esp_timer_get_time() - t0) < limit_us) {
        vTaskDelay(pdMS_TO_TICKS(100));
    }
    ESP_LOGI(TAG, "sleep_ready=%d wake_s=%d", ff_is_ready_for_sleep() ? 1 : 0,
             CONFIG_MS_FIXED_WAKE_S);
}

void app_main(void)
{
    int64_t boot_us = esp_timer_get_time();
    fleetforge_start();
    ff_set_selftest(on_selftest, NULL);
    ff_set_safe_window_cb(safe_to_reboot, NULL);
    ff_set_power_class(FF_POWER_SLEEPY, CONFIG_MS_FIXED_WAKE_S);

    bool on_usb = true;
    int battery_pct = -1;
#if defined(CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397) && CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397
    if (waveshare_397_pmic_init() != ESP_OK) {
        ESP_LOGW(TAG, "AXP2101 PMIC init failed; assuming USB always-on");
    }
    waveshare_397_reclaim_wake_gpios();
    on_usb = waveshare_397_vbus_in();
    battery_pct = waveshare_397_battery_pct();
#endif

    ff_cfg_t cfg;
    ff_cred_t cred;
    memset(&cfg, 0, sizeof(cfg));
    memset(&cred, 0, sizeof(cred));
#if CONFIG_MS_FAULT_INJECT_MODE != 0
    for (int wait_i = 0; wait_i < 25 && !ff_is_connected(); wait_i++) {
        vTaskDelay(pdMS_TO_TICKS(200));
    }
    if (ff_cfg_load(&cfg) != ESP_OK || ff_store_load(&cred) != ESP_OK) {
        ESP_LOGW(TAG, "fault-inject mode %d: running standalone without stored credential",
                 CONFIG_MS_FAULT_INJECT_MODE);
        strlcpy(cfg.api_base, "http://127.0.0.1", sizeof(cfg.api_base));
        strlcpy(cred.device_id, "020000000001", sizeof(cred.device_id));
        strlcpy(cred.mqtt_pass, "fault-inject-only", sizeof(cred.mqtt_pass));
    }
#else
    int64_t conn_t0 = esp_timer_get_time();
    while (!ff_is_connected()) {
        if (!on_usb && !is_pending_verify_boot() &&
            (esp_timer_get_time() - conn_t0) >= BATTERY_OFFLINE_CONNECT_US) {
            ESP_LOGW(TAG, "battery wake offline after 20 s; proceeding with stale cycle");
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(200));
    }

    if (ff_cfg_load(&cfg) != ESP_OK || ff_store_load(&cred) != ESP_OK) {
        ESP_LOGE(TAG, "config or credential unavailable; parking UI");
        for (;;) {
            vTaskDelay(pdMS_TO_TICKS(60000));
        }
    }
#endif

    const ms_cache_port_t *cache_port_ptr = NULL;
#if CONFIG_MS_OFFLINE_CACHE_LITTLEFS
    uint8_t *cache_scratch = (uint8_t *)calloc(1u, MS_CACHE_SCRATCH_BYTES);
    ms_cache_fs_port_t fs_port;
    ms_cache_fs_ctx_t fs_ctx;
    ms_cache_port_t cache_port;
    if (cache_scratch != NULL && ms_cache_littlefs_mount("/littlefs", "storage") == ESP_OK) {
        ms_cache_posix_fs_port(&fs_port);
        if (ms_cache_port_init(&fs_ctx, &fs_port, MS_CACHE_DEFAULT_PATH,
                               cache_scratch, MS_CACHE_SCRATCH_BYTES, &cache_port)) {
            cache_port_ptr = &cache_port;
        }
    }
#endif

    ms_esp_http_cfg_t http_cfg = {.timeout_ms = 15000, .cert_pem = cfg.ca_pem};
    ms_http_client_t client = {
        .base_url = cred.api_base[0] != '\0' ? cred.api_base : cfg.api_base,
        .device_id = cred.device_id,
        .mqtt_password = cred.mqtt_pass,
#if CONFIG_MS_FAULT_INJECT_MODE != 0
        .transport = fault_inject_transport,
        .transport_ctx = NULL,
#else
        .transport = ms_esp_http_transport,
        .transport_ctx = &http_cfg,
#endif
        .max_attempts = MS_HTTP_DEFAULT_ATTEMPTS,
    };
    (void)http_cfg;

    ms_panel_port_t panel;
#if defined(CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397) && CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397
    waveshare_397_panel_port(&panel, CONFIG_MS_FAULT_INJECT_MODE == 3);
#else
    surface_panel_stub_port(&panel, CONFIG_MS_FAULT_INJECT_MODE == 3);
#endif

    ms_wake_reason_t reason = detect_wake_reason();
    ms_wake_result_t res;
    memset(&res, 0, sizeof(res));
    uint32_t usb_poll_s = USB_DEFAULT_POLL_S;
    if (!run_surface_cycle(&client, &panel, cache_port_ptr, reason,
                           reason == MS_WAKE_EXT1_BUTTON, &res, &usb_poll_s)) {
        for (;;) {
            vTaskDelay(pdMS_TO_TICKS(60000));
        }
    }

    emit_wake_telemetry(reason, &res, on_usb, battery_pct, boot_us);

#if CONFIG_MS_FAULT_INJECT_MODE != 0
    if (!ff_is_connected() && is_pending_verify_boot()) {
        ff_set_offline_mode(true);
    }
#endif
    report_selftest_verdict(&res);
    wait_sleep_ready();

#if defined(CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397) && CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397 && \
    defined(CONFIG_SURFACE_NODE_DEEP_SLEEP_ENABLE) && CONFIG_SURFACE_NODE_DEEP_SLEEP_ENABLE
    if (!on_usb && !is_pending_verify_boot()) {
#if CONFIG_MS_OFFLINE_CACHE_LITTLEFS
        free(cache_scratch);
#endif
        waveshare_397_enter_deep_sleep((uint32_t)CONFIG_MS_FIXED_WAKE_S);
    }

    /* USB-powered desk mode: stay connected for MQTT/OTA/rollback while polling for
     * 304/200 changes, rotary button refreshes, and USB unplug -> battery sleep restart. */
    int64_t next_poll_us = esp_timer_get_time() + (int64_t)usb_poll_s * 1000000LL;
    int64_t last_vbus_us = esp_timer_get_time();
    unsigned unplug_ticks = 0u;
    bool btn_was_down = waveshare_397_any_rotary_pressed();

    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(100));
        int64_t now_us = esp_timer_get_time();

        bool btn_down = waveshare_397_any_rotary_pressed();
        bool btn_edge = btn_down && !btn_was_down;
        btn_was_down = btn_down;

        if (btn_edge || now_us >= next_poll_us) {
            ms_wake_reason_t cycle_reason = btn_edge ? MS_WAKE_EXT1_BUTTON : MS_WAKE_TIMER;
            int64_t cycle_t0 = esp_timer_get_time();
            ms_wake_result_t cycle_res;
            memset(&cycle_res, 0, sizeof(cycle_res));
            if (run_surface_cycle(&client, &panel, cache_port_ptr, cycle_reason,
                                  btn_edge, &cycle_res, &usb_poll_s)) {
                battery_pct = waveshare_397_battery_pct();
                emit_wake_telemetry(cycle_reason, &cycle_res, true, battery_pct, cycle_t0);
            }
            next_poll_us = esp_timer_get_time() + (int64_t)usb_poll_s * 1000000LL;
        }

        if ((now_us - last_vbus_us) >= 1000000LL) {
            last_vbus_us = now_us;
            if (!waveshare_397_vbus_in() && !is_pending_verify_boot()) {
                unplug_ticks++;
                if (unplug_ticks >= VBUS_UNPLUG_DEBOUNCE_TICKS) {
                    (void)ff_logf('I', "USB unplugged; restarting into battery sleep mode");
                    wait_sleep_ready();
                    esp_restart();
                }
            } else {
                unplug_ticks = 0u;
            }
        }
    }
#else
#if CONFIG_MS_OFFLINE_CACHE_LITTLEFS
    free(cache_scratch);
#endif
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(60000));
    }
#endif
}
