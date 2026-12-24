/*
 * ff_net_softap — authorize-gated SoftAP fallback Wi-Fi provisioning (`S-2`).
 *
 * Mirrors Improv BLE's `D-8` posture for browsers without Web Bluetooth:
 *  - Physical authorization (`ff_net_wifi_softap_authorize`) required per window.
 *  - Random per-window WPA2-PSK AP credentials + 16-char PoP token (never open AP).
 *  - Constant-time PoP verification with 5-attempt lockout, 120 s window, 3 opens/boot,
 *    600 s cooldown, Venue Offline Mode suppression, and `ff_cfg` > NVS priority.
 */

#define FF_NET_WIFI_INTERNAL_IMPL
#include "ff_net_wifi_internal.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#if !defined(FF_NET_SOFTAP_HOST_TEST)
#include "esp_event.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#if !defined(CONFIG_IDF_TARGET_ESP32H2)
#include "esp_wifi.h"
#endif
#include "freertos/FreeRTOS.h"
#include "sdkconfig.h"
#endif

#ifndef ESP_ERR_NO_MEM
#define ESP_ERR_NO_MEM 0x101
#endif
#ifndef ESP_ERR_INVALID_SIZE
#define ESP_ERR_INVALID_SIZE 0x104
#endif

#if (defined(CONFIG_FF_NET_SOFTAP_ENABLED) && !defined(CONFIG_IDF_TARGET_ESP32H2)) || \
    defined(FF_NET_SOFTAP_HOST_TEST)

#if !defined(FF_NET_SOFTAP_HOST_TEST)
#include "freertos/task.h"
#include "mbedtls/platform_util.h"
#endif

static const char *TAG = "ff-softap";

#define SOFTAP_WINDOW_S 120
#define SOFTAP_MAX_OPENS_PER_BOOT 3
#define SOFTAP_COOLDOWN_S 600
#define SOFTAP_COOLDOWN_US ((int64_t)SOFTAP_COOLDOWN_S * 1000000LL)
#define SOFTAP_MAX_BODY_BYTES 256
#define SOFTAP_MAX_FAILURES 5
#define SOFTAP_PSK_LEN 16
#define SOFTAP_POP_LEN 16
#define SOFTAP_SSID_MAX 32
#define SOFTAP_PSK_MIN 8
#define SOFTAP_PSK_MAX 63

typedef enum {
    FF_SOFTAP_STATE_IDLE = 0,
    FF_SOFTAP_STATE_AUTH_REQUIRED = 1,
    FF_SOFTAP_STATE_AUTHORIZED = 2,
    FF_SOFTAP_STATE_PROVISIONING = 3,
    FF_SOFTAP_STATE_PROVISIONED = 4,
} ff_softap_state_t;

static volatile bool s_softap_active;
static volatile bool s_softap_enabled = true;
static portMUX_TYPE s_softap_lock = portMUX_INITIALIZER_UNLOCKED;
static esp_timer_handle_t s_softap_timer;
static ff_softap_state_t s_softap_state = FF_SOFTAP_STATE_IDLE;
static int s_softap_open_count;
static int64_t s_softap_last_open_us = -SOFTAP_COOLDOWN_US;
static int s_softap_failures;
static char s_softap_ap_ssid[33];
static char s_softap_ap_pass[SOFTAP_PSK_LEN + 1];
static char s_softap_pop[SOFTAP_POP_LEN + 1];
#if !defined(FF_NET_SOFTAP_HOST_TEST)
static bool s_hw_want_up;
static uint32_t s_hw_gen;
static TaskHandle_t s_hw_task;
static bool s_hw_task_creating;
#endif

static void secure_zero(void *buf, size_t len)
{
#if !defined(FF_NET_SOFTAP_HOST_TEST)
    mbedtls_platform_zeroize(buf, len);
#else
    volatile unsigned char *p = (volatile unsigned char *)buf;
    while (len-- > 0U) {
        *p++ = 0U;
    }
#endif
}

static void zero_window_secrets(void)
{
    secure_zero(s_softap_ap_pass, sizeof(s_softap_ap_pass));
    secure_zero(s_softap_pop, sizeof(s_softap_pop));
}

static bool ct_str_eq(const char *a, const char *b, size_t expected_len)
{
    if (a == NULL || b == NULL) {
        return false;
    }
    size_t alen = strnlen(a, expected_len + 1);
    size_t blen = strnlen(b, expected_len + 1);
    uint8_t diff = (uint8_t)(alen != expected_len) | (uint8_t)(blen != expected_len);
    for (size_t i = 0; i < expected_len; i++) {
        uint8_t ca = i < alen ? (uint8_t)a[i] : 0U;
        uint8_t cb = i < blen ? (uint8_t)b[i] : 0U;
        diff |= (uint8_t)(ca ^ cb);
    }
    return diff == 0U;
}

static bool has_control_chars(const char *s)
{
    for (const unsigned char *p = (const unsigned char *)s; *p != '\0'; p++) {
        if (*p < 0x20U || *p == 0x7fU) {
            return true;
        }
    }
    return false;
}

static bool valid_ssid_and_psk(const char *ssid, const char *psk)
{
    if (ssid == NULL || psk == NULL) {
        return false;
    }
    size_t slen = strlen(ssid);
    if (slen == 0 || slen > SOFTAP_SSID_MAX || has_control_chars(ssid)) {
        return false;
    }
    size_t plen = strlen(psk);
    if (plen != 0 && (plen < SOFTAP_PSK_MIN || plen > SOFTAP_PSK_MAX)) {
        return false;
    }
    return !has_control_chars(psk);
}

static void generate_alnum(char *out, size_t len)
{
    static const char ALNUM[] = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
    const size_t alpha_len = sizeof(ALNUM) - 1U;
    /* Rejection-sample below the largest multiple of alpha_len to avoid modulo bias. */
    const uint8_t limit = (uint8_t)(256U - (256U % alpha_len));
    uint8_t raw[32];
    size_t n = len < sizeof(raw) ? len : sizeof(raw);
    size_t filled = 0U;
    while (filled < n) {
        esp_fill_random(raw, sizeof(raw));
        for (size_t i = 0U; i < sizeof(raw) && filled < n; i++) {
            if (raw[i] < limit) {
                out[filled++] = ALNUM[raw[i] % alpha_len];
            }
        }
    }
    secure_zero(raw, sizeof(raw));
    out[n] = '\0';
}

static const char *skip_ws(const char *p, const char *end)
{
    while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) {
        p++;
    }
    return p;
}

static const char *parse_json_string(const char *p, const char *end, char *out, size_t cap)
{
    if (p >= end || *p != '"') {
        return NULL;
    }
    p++;
    size_t idx = 0;
    while (p < end && *p != '"') {
        unsigned char c = (unsigned char)*p;
        if (c < 0x20U || c == 0x7fU) {
            return NULL;
        }
        if (c == '\\') {
            p++;
            if (p >= end) {
                return NULL;
            }
            char esc = *p;
            if (esc != '"' && esc != '\\' && esc != '/') {
                return NULL;
            }
            c = (unsigned char)esc;
        }
        if (idx + 1 >= cap) {
            return NULL;
        }
        out[idx++] = (char)c;
        p++;
    }
    if (p >= end || *p != '"') {
        return NULL;
    }
    out[idx] = '\0';
    return p + 1;
}

static esp_err_t parse_provision_json(const char *body, size_t len, char *pop_out, size_t pop_cap,
                                      char *ssid_out, size_t ssid_cap, char *psk_out,
                                      size_t psk_cap)
{
    const char *p = skip_ws(body, body + len);
    const char *end = body + len;
    if (p >= end || *p != '{') {
        return ESP_ERR_INVALID_ARG;
    }
    p = skip_ws(p + 1, end);
    if (p < end && *p == '}') {
        return ESP_ERR_INVALID_ARG;
    }

    bool seen_pop = false;
    bool seen_ssid = false;
    bool seen_psk = false;
    pop_out[0] = '\0';
    ssid_out[0] = '\0';
    psk_out[0] = '\0';

    while (p < end) {
        char key[16];
        p = parse_json_string(p, end, key, sizeof(key));
        if (p == NULL) {
            return ESP_ERR_INVALID_ARG;
        }
        p = skip_ws(p, end);
        if (p >= end || *p != ':') {
            return ESP_ERR_INVALID_ARG;
        }
        p = skip_ws(p + 1, end);

        if (strcmp(key, "pop") == 0 && !seen_pop) {
            p = parse_json_string(p, end, pop_out, pop_cap);
            seen_pop = true;
        } else if (strcmp(key, "ssid") == 0 && !seen_ssid) {
            p = parse_json_string(p, end, ssid_out, ssid_cap);
            seen_ssid = true;
        } else if (strcmp(key, "psk") == 0 && !seen_psk) {
            p = parse_json_string(p, end, psk_out, psk_cap);
            seen_psk = true;
        } else {
            return ESP_ERR_INVALID_ARG;
        }
        if (p == NULL) {
            return ESP_ERR_INVALID_ARG;
        }
        p = skip_ws(p, end);
        if (p >= end) {
            return ESP_ERR_INVALID_ARG;
        }
        if (*p == ',') {
            p = skip_ws(p + 1, end);
            continue;
        }
        if (*p == '}') {
            p = skip_ws(p + 1, end);
            return (p == end && seen_pop && seen_ssid) ? ESP_OK : ESP_ERR_INVALID_ARG;
        }
        return ESP_ERR_INVALID_ARG;
    }
    return ESP_ERR_INVALID_ARG;
}

#if !defined(FF_NET_SOFTAP_HOST_TEST)
_Static_assert(SOFTAP_MAX_BODY_BYTES == FF_SOFTAP_MAX_BODY_BYTES, "SoftAP body cap mismatch");
_Static_assert(SOFTAP_PSK_LEN == FF_SOFTAP_PSK_LEN, "SoftAP PSK length mismatch");

const char *softap_state_name_current(void)
{
    ff_softap_state_t st;
    portENTER_CRITICAL(&s_softap_lock);
    st = s_softap_state;
    portEXIT_CRITICAL(&s_softap_lock);
    switch (st) {
    case FF_SOFTAP_STATE_AUTH_REQUIRED:
        return "auth_required";
    case FF_SOFTAP_STATE_AUTHORIZED:
        return "authorized";
    case FF_SOFTAP_STATE_PROVISIONING:
        return "provisioning";
    case FF_SOFTAP_STATE_PROVISIONED:
        return "provisioned";
    default:
        return "idle";
    }
}

/* Sole owner of s_httpd and APSTA transitions so esp_timer, sys_evt, and httpd never block or race. */
static void softap_hw_task(void *arg)
{
    (void)arg;
    bool is_up = false;
    uint32_t active_gen = 0U;
    for (;;) {
        (void)ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        for (;;) {
            bool want_up;
            uint32_t gen;
            char ssid[sizeof(s_softap_ap_ssid)];
            char pass[sizeof(s_softap_ap_pass)];
            portENTER_CRITICAL(&s_softap_lock);
            want_up = s_hw_want_up;
            gen = s_hw_gen;
            if (want_up) {
                memcpy(ssid, s_softap_ap_ssid, sizeof(ssid));
                memcpy(pass, s_softap_ap_pass, sizeof(pass));
            } else {
                ssid[0] = '\0';
                pass[0] = '\0';
            }
            portEXIT_CRITICAL(&s_softap_lock);

            if (want_up && (!is_up || gen != active_gen)) {
                if (is_up) {
                    softap_hw_stop_impl();
                    is_up = false;
                }
                if (softap_hw_start_impl(ssid, pass) == ESP_OK) {
                    is_up = true;
                    active_gen = gen;
                } else {
                    portENTER_CRITICAL(&s_softap_lock);
                    if (s_hw_gen == gen) {
                        s_hw_want_up = false;
                        s_softap_active = false;
                        s_softap_state = FF_SOFTAP_STATE_IDLE;
                        s_softap_failures = 0;
                        zero_window_secrets();
                    }
                    portEXIT_CRITICAL(&s_softap_lock);
                }
                secure_zero(pass, sizeof(pass));
            } else if (!want_up && is_up) {
                secure_zero(pass, sizeof(pass));
                softap_hw_stop_impl();
                is_up = false;
            } else {
                secure_zero(pass, sizeof(pass));
                break;
            }
        }
    }
}

static bool softap_hw_ensure_task(void)
{
    portENTER_CRITICAL(&s_softap_lock);
    if (s_hw_task != NULL) {
        portEXIT_CRITICAL(&s_softap_lock);
        return true;
    }
    if (s_hw_task_creating) {
        portEXIT_CRITICAL(&s_softap_lock);
        return false;
    }
    s_hw_task_creating = true;
    portEXIT_CRITICAL(&s_softap_lock);

    TaskHandle_t created = NULL;
    BaseType_t ok = xTaskCreate(softap_hw_task, "ff_softap_hw", 4096, NULL, 4, &created);
    portENTER_CRITICAL(&s_softap_lock);
    if (ok == pdPASS && created != NULL) {
        s_hw_task = created;
    }
    s_hw_task_creating = false;
    portEXIT_CRITICAL(&s_softap_lock);
    return ok == pdPASS && created != NULL;
}

static void softap_hw_notify(void)
{
    TaskHandle_t task;
    portENTER_CRITICAL(&s_softap_lock);
    task = s_hw_task;
    portEXIT_CRITICAL(&s_softap_lock);
    if (task != NULL) {
        xTaskNotifyGive(task);
    }
}

static void softap_schedule_deferred_stop(uint64_t delay_us)
{
    esp_timer_handle_t timer;
    portENTER_CRITICAL(&s_softap_lock);
    timer = s_softap_timer;
    portEXIT_CRITICAL(&s_softap_lock);
    if (timer != NULL) {
        (void)esp_timer_stop(timer);
        if (esp_timer_start_once(timer, delay_us) == ESP_OK) {
            return;
        }
    }
    portENTER_CRITICAL(&s_softap_lock);
    s_hw_want_up = false;
    portEXIT_CRITICAL(&s_softap_lock);
    softap_hw_notify();
}
#else
static bool softap_hw_ensure_task(void) { return true; }
static void softap_hw_notify(void) {}
#endif

static void on_softap_timeout(void *arg)
{
    (void)arg;
    ff_net_softap_window_stop();
}

esp_err_t ff_net_softap_window_start(void)
{
    int64_t now_us = esp_timer_get_time();
    bool eligible;
    esp_timer_handle_t timer;
    portENTER_CRITICAL(&s_softap_lock);
    eligible = s_softap_enabled && !s_venue_offline && !s_softap_active && !s_have_ip &&
               s_softap_open_count < SOFTAP_MAX_OPENS_PER_BOOT &&
               (now_us - s_softap_last_open_us) >= SOFTAP_COOLDOWN_US;
    timer = s_softap_timer;
    portEXIT_CRITICAL(&s_softap_lock);
    if (!eligible) {
        return ESP_ERR_INVALID_STATE;
    }

    if (timer == NULL) {
        const esp_timer_create_args_t args = {
            .callback = &on_softap_timeout,
            .name = "ff_softap",
        };
        esp_timer_handle_t created = NULL;
        if (esp_timer_create(&args, &created) != ESP_OK || created == NULL) {
            return ESP_ERR_NO_MEM;
        }
        bool keep = false;
        portENTER_CRITICAL(&s_softap_lock);
        if (s_softap_timer == NULL) {
            s_softap_timer = created;
            keep = true;
        }
        timer = s_softap_timer;
        portEXIT_CRITICAL(&s_softap_lock);
#if !defined(FF_NET_SOFTAP_HOST_TEST)
        if (!keep) {
            (void)esp_timer_delete(created);
        }
#else
        (void)keep;
#endif
    }
    if (!softap_hw_ensure_task()) {
        return ESP_ERR_NO_MEM;
    }

    uint8_t suffix[2] = {0};
    char new_ssid[sizeof(s_softap_ap_ssid)];
    char new_pass[sizeof(s_softap_ap_pass)];
    char new_pop[sizeof(s_softap_pop)];
    esp_fill_random(suffix, sizeof(suffix));
    snprintf(new_ssid, sizeof(new_ssid), "fleetforge-setup-%02x%02x", suffix[0], suffix[1]);
    generate_alnum(new_pass, SOFTAP_PSK_LEN);
    generate_alnum(new_pop, SOFTAP_POP_LEN);

    now_us = esp_timer_get_time();
    portENTER_CRITICAL(&s_softap_lock);
    eligible = s_softap_enabled && !s_venue_offline && !s_softap_active && !s_have_ip &&
               s_softap_open_count < SOFTAP_MAX_OPENS_PER_BOOT &&
               (now_us - s_softap_last_open_us) >= SOFTAP_COOLDOWN_US;
    if (eligible) {
        memcpy(s_softap_ap_ssid, new_ssid, sizeof(s_softap_ap_ssid));
        memcpy(s_softap_ap_pass, new_pass, sizeof(s_softap_ap_pass));
        memcpy(s_softap_pop, new_pop, sizeof(s_softap_pop));
        s_softap_open_count++;
        s_softap_last_open_us = now_us;
        s_softap_active = true;
        s_softap_state = FF_SOFTAP_STATE_AUTH_REQUIRED;
        s_softap_failures = 0;
#if !defined(FF_NET_SOFTAP_HOST_TEST)
        s_hw_want_up = true;
        s_hw_gen++;
#endif
    }
    portEXIT_CRITICAL(&s_softap_lock);
    secure_zero(new_pass, sizeof(new_pass));
    secure_zero(new_pop, sizeof(new_pop));
    if (!eligible) {
        return ESP_ERR_INVALID_STATE;
    }

    (void)esp_timer_stop(timer);
    if (esp_timer_start_once(timer, (uint64_t)SOFTAP_WINDOW_S * 1000000ULL) != ESP_OK) {
        ff_net_softap_window_stop();
        return ESP_FAIL;
    }
    softap_hw_notify();
    ESP_LOGI(TAG, "SoftAP fallback open (%s) for %d s (physical auth required)",
             new_ssid, SOFTAP_WINDOW_S);
    return ESP_OK;
}

void ff_net_softap_window_stop(void)
{
    bool was_active;
    esp_timer_handle_t timer;
    portENTER_CRITICAL(&s_softap_lock);
    was_active = s_softap_active;
    s_softap_active = false;
    if (s_softap_state != FF_SOFTAP_STATE_PROVISIONED) {
        s_softap_state = FF_SOFTAP_STATE_IDLE;
    }
    s_softap_failures = 0;
    zero_window_secrets();
#if !defined(FF_NET_SOFTAP_HOST_TEST)
    s_hw_want_up = false;
#endif
    timer = s_softap_timer;
    portEXIT_CRITICAL(&s_softap_lock);

    if (timer != NULL) {
        (void)esp_timer_stop(timer);
    }
    softap_hw_notify();
    if (was_active) {
        ESP_LOGI(TAG, "closing SoftAP fallback window");
    }
}

bool ff_net_softap_is_active(void)
{
    return s_softap_active;
}

bool ff_net_softap_get_window_info(char *ssid_out, size_t ssid_cap, char *pass_out,
                                   size_t pass_cap, char *pop_out, size_t pop_cap)
{
    if (ssid_out != NULL && ssid_cap > 0U) secure_zero(ssid_out, ssid_cap);
    if (pass_out != NULL && pass_cap > 0U) secure_zero(pass_out, pass_cap);
    if (pop_out != NULL && pop_cap > 0U) secure_zero(pop_out, pop_cap);
    if (ssid_out == NULL || pass_out == NULL || pop_out == NULL ||
        ssid_cap < sizeof(s_softap_ap_ssid) || pass_cap < sizeof(s_softap_ap_pass) ||
        pop_cap < sizeof(s_softap_pop)) {
        return false;
    }
    bool ok = false;
    portENTER_CRITICAL(&s_softap_lock);
    if (s_softap_active && s_softap_enabled && !s_venue_offline &&
        s_softap_state == FF_SOFTAP_STATE_AUTHORIZED) {
        memcpy(ssid_out, s_softap_ap_ssid, sizeof(s_softap_ap_ssid));
        memcpy(pass_out, s_softap_ap_pass, sizeof(s_softap_ap_pass));
        memcpy(pop_out, s_softap_pop, sizeof(s_softap_pop));
        ok = true;
    }
    portEXIT_CRITICAL(&s_softap_lock);
    return ok;
}

void ff_net_wifi_set_softap_enabled(bool enabled)
{
    s_softap_enabled = enabled;
    if (!enabled) {
        ff_net_softap_window_stop();
    }
}

void ff_net_wifi_softap_authorize(void)
{
    portENTER_CRITICAL(&s_softap_lock);
    if (s_softap_active && s_softap_enabled && !s_venue_offline &&
        s_softap_state == FF_SOFTAP_STATE_AUTH_REQUIRED) {
        s_softap_state = FF_SOFTAP_STATE_AUTHORIZED;
        s_softap_failures = 0;
    }
    portEXIT_CRITICAL(&s_softap_lock);
}

esp_err_t ff_net_softap_submit_credentials(const char *pop_token, const char *ssid,
                                           const char *psk)
{
    bool allowed;
    ff_softap_state_t state_now;
    char expected_pop[SOFTAP_POP_LEN + 1];
    portENTER_CRITICAL(&s_softap_lock);
    allowed = s_softap_active && s_softap_enabled && !s_venue_offline;
    state_now = s_softap_state;
    memcpy(expected_pop, s_softap_pop, sizeof(expected_pop));
    portEXIT_CRITICAL(&s_softap_lock);
    if (!allowed || state_now != FF_SOFTAP_STATE_AUTHORIZED) {
        secure_zero(expected_pop, sizeof(expected_pop));
        return ESP_ERR_INVALID_STATE;
    }

    bool pop_ok = ct_str_eq(pop_token, expected_pop, SOFTAP_POP_LEN);
    secure_zero(expected_pop, sizeof(expected_pop));
    if (!pop_ok) {
        bool lockout = false;
        portENTER_CRITICAL(&s_softap_lock);
        s_softap_failures++;
        if (s_softap_failures >= SOFTAP_MAX_FAILURES) {
            lockout = true;
            s_softap_active = false;
            s_softap_state = FF_SOFTAP_STATE_IDLE;
            s_softap_failures = 0;
            zero_window_secrets();
        }
        portEXIT_CRITICAL(&s_softap_lock);
        if (lockout) {
            ESP_LOGW(TAG, "SoftAP closed after %d failed PoP attempts", SOFTAP_MAX_FAILURES);
#if defined(FF_NET_SOFTAP_HOST_TEST)
            if (s_softap_timer != NULL) {
                (void)esp_timer_stop(s_softap_timer);
            }
#else
            softap_schedule_deferred_stop(10000ULL);
#endif
        }
        return ESP_ERR_INVALID_ARG;
    }

    if (!valid_ssid_and_psk(ssid, psk)) {
        return ESP_ERR_INVALID_ARG;
    }

    esp_err_t err = ff_net_wifi_save_nvs(ssid, psk);
    if (err != ESP_OK) {
        return err;
    }

    bool still_allowed;
    portENTER_CRITICAL(&s_softap_lock);
    still_allowed = s_softap_enabled && !s_venue_offline;
    s_softap_active = false;
    s_softap_state = still_allowed ? FF_SOFTAP_STATE_PROVISIONING : FF_SOFTAP_STATE_IDLE;
    s_softap_failures = 0;
    zero_window_secrets();
    portEXIT_CRITICAL(&s_softap_lock);

#if defined(FF_NET_SOFTAP_HOST_TEST)
    if (s_softap_timer != NULL) {
        (void)esp_timer_stop(s_softap_timer);
    }
#else
    softap_schedule_deferred_stop(200000ULL);
#endif
    if (still_allowed) {
        (void)esp_event_post(WIFI_EVENT, FF_WIFI_EVENT_IMPROV_CRED, NULL, 0, 0);
    }
    return ESP_OK;
}

esp_err_t ff_net_softap_handle_json(const char *body, size_t len)
{
    bool allowed;
    ff_softap_state_t state_now;
    portENTER_CRITICAL(&s_softap_lock);
    allowed = s_softap_active && s_softap_enabled && !s_venue_offline;
    state_now = s_softap_state;
    portEXIT_CRITICAL(&s_softap_lock);
    if (!allowed || state_now != FF_SOFTAP_STATE_AUTHORIZED) {
        return ESP_ERR_INVALID_STATE;
    }
    if (body == NULL || len == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (len > SOFTAP_MAX_BODY_BYTES) {
        return ESP_ERR_INVALID_SIZE;
    }

    char pop[32];
    char ssid[FF_CFG_MAX_SSID];
    char psk[FF_CFG_MAX_PSK];
    esp_err_t err = parse_provision_json(body, len, pop, sizeof(pop), ssid, sizeof(ssid), psk,
                                         sizeof(psk));
    if (err == ESP_OK) {
        err = ff_net_softap_submit_credentials(pop, ssid, psk);
    }
    secure_zero(pop, sizeof(pop));
    secure_zero(ssid, sizeof(ssid));
    secure_zero(psk, sizeof(psk));
    return err;
}

void softap_on_sta_disconnected(void)
{
    portENTER_CRITICAL(&s_softap_lock);
    if (s_softap_state == FF_SOFTAP_STATE_PROVISIONING) {
        s_softap_state = FF_SOFTAP_STATE_IDLE;
    }
    portEXIT_CRITICAL(&s_softap_lock);
}

void softap_on_got_ip(void)
{
    portENTER_CRITICAL(&s_softap_lock);
    if (s_softap_state == FF_SOFTAP_STATE_PROVISIONING || s_softap_active) {
        s_softap_state = FF_SOFTAP_STATE_PROVISIONED;
    }
    portEXIT_CRITICAL(&s_softap_lock);
    ff_net_softap_window_stop();
}

#else

void ff_net_wifi_set_softap_enabled(bool enabled)
{
    (void)enabled;
}

void ff_net_wifi_softap_authorize(void) {}

esp_err_t ff_net_softap_window_start(void)
{
    return ESP_ERR_NOT_SUPPORTED;
}

void ff_net_softap_window_stop(void) {}

bool ff_net_softap_is_active(void)
{
    return false;
}

bool ff_net_softap_get_window_info(char *ssid_out, size_t ssid_cap, char *pass_out,
                                   size_t pass_cap, char *pop_out, size_t pop_cap)
{
    if (ssid_out != NULL && ssid_cap > 0U) memset(ssid_out, 0, ssid_cap);
    if (pass_out != NULL && pass_cap > 0U) memset(pass_out, 0, pass_cap);
    if (pop_out != NULL && pop_cap > 0U) memset(pop_out, 0, pop_cap);
    return false;
}

esp_err_t ff_net_softap_submit_credentials(const char *pop_token, const char *ssid,
                                           const char *psk)
{
    (void)pop_token;
    (void)ssid;
    (void)psk;
    return ESP_ERR_NOT_SUPPORTED;
}

esp_err_t ff_net_softap_handle_json(const char *body, size_t len)
{
    (void)body;
    (void)len;
    return ESP_ERR_NOT_SUPPORTED;
}

void softap_on_sta_disconnected(void) {}
void softap_on_got_ip(void) {}

#endif
