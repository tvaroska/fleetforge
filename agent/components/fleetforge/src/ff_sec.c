/*
 * ff_sec — rotating project secrets in NVS (`ff_sec`), synced over HTTPS when `dn/cfg`
 * advances `secrets_rev` (SEC-fw-1).
 *
 * Security rules:
 *   1. Secret values are NEVER logged — only key names, counts, and revision numbers.
 *   2. `GET /v1/device-secrets` is authenticated with the board's per-device broker
 *      credential (`Authorization: Basic base64(device_id:mqtt_pass)`) over TLS.
 *   3. `ff_sec_synced()` is read by `ff_mqtt_sleep_blocker()`, so a sleepy e-ink wake stays
 *      awake while a secret rotation fetch is in flight and goes back to sleep once stored.
 */

#include "ff_sec.h"
#include "ff_sec_internal.h"

#include <inttypes.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "ff_cfg_internal.h"
#include "ff_identity_internal.h"
#include "ff_store_internal.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mbedtls/base64.h"
#include "mbedtls/platform_util.h"
#include "nvs.h"

static const char *TAG = "ff-sec";

#define SECRETS_PATH "/v1/device-secrets"
#define SECRETS_TIMEOUT_MS 20000
#define SECRETS_MAX_RESPONSE 4096
#define SECRETS_TASK_STACK 6144
#define SECRETS_TASK_PRIO 4
#define SECRETS_MAX_RETRIES 3
#define SECRETS_RETRY_BASE_MS 1000
#define SECRETS_MAX_RETRY_ROUNDS 5
#define SECRETS_PERIODIC_RETRY_US (60LL * 1000000LL)
#define SECRETS_MAX_STALE_KEYS 32

static const ff_cfg_t *s_cfg;
static const ff_cred_t *s_cred;
static esp_mqtt_client_handle_t s_client;
static char s_topic_announce[96];

static volatile uint32_t s_local_rev;
static volatile uint32_t s_target_rev;
static volatile uint32_t s_failed_rev;
static volatile uint32_t s_retry_rounds;
static volatile bool s_sync_in_flight;
static portMUX_TYPE s_sec_lock = portMUX_INITIALIZER_UNLOCKED;
static esp_timer_handle_t s_retry_timer;
static StaticTask_t s_sec_tcb;
static StackType_t *s_sec_stack;
static TaskHandle_t s_sec_task;

static void start_sync_task(void);

/* Shared key rule with server `SECRET_KEY_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}$"` (D-7).
 * Leading alphanumeric character prevents collision with reserved `_rev` (`FF_SEC_KEY_REV`). */
static bool valid_secret_key(const char *key)
{
    if (key == NULL || key[0] == '\0' || strcmp(key, FF_SEC_KEY_REV) == 0) {
        return false;
    }
    char c0 = key[0];
    const bool ok0 =
        (c0 >= 'a' && c0 <= 'z') || (c0 >= 'A' && c0 <= 'Z') || (c0 >= '0' && c0 <= '9');
    if (!ok0) {
        return false;
    }
    size_t len = 1;
    for (; key[len] != '\0'; len++) {
        if (len >= 15) {
            return false;
        }
        char c = key[len];
        const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                        (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

esp_err_t ff_get_secret(const char *key, char *out, size_t cap)
{
    if (!valid_secret_key(key) || out == NULL || cap < 2) {
        return ESP_ERR_INVALID_ARG;
    }
    out[0] = '\0';

    nvs_handle_t handle;
    esp_err_t err = nvs_open(FF_SEC_NAMESPACE, NVS_READONLY, &handle);
    if (err != ESP_OK) {
        return err;
    }
    size_t actual = cap;
    err = nvs_get_str(handle, key, out, &actual);
    nvs_close(handle);
    if (err == ESP_ERR_NVS_INVALID_LENGTH) {
        out[0] = '\0';
        return ESP_ERR_INVALID_SIZE;
    }
    if (err != ESP_OK) {
        out[0] = '\0';
    }
    return err;
}

static void secrets_retry_timer_cb(void *arg)
{
    (void)arg;
    bool should_start = false;
    portENTER_CRITICAL(&s_sec_lock);
    if (!s_sync_in_flight && s_local_rev < s_target_rev &&
        s_retry_rounds < SECRETS_MAX_RETRY_ROUNDS) {
        s_retry_rounds++;
        should_start = true;
    }
    portEXIT_CRITICAL(&s_sec_lock);
    if (should_start) {
        start_sync_task();
    }
}

static void schedule_periodic_retry(void)
{
    if (s_local_rev >= s_target_rev || s_retry_rounds >= SECRETS_MAX_RETRY_ROUNDS) {
        return;
    }
    if (s_retry_timer == NULL) {
        const esp_timer_create_args_t args = {
            .callback = secrets_retry_timer_cb,
            .name = "ff_sec_retry",
        };
        if (esp_timer_create(&args, &s_retry_timer) != ESP_OK) {
            return;
        }
    }
    (void)esp_timer_stop(s_retry_timer);
    (void)esp_timer_start_once(s_retry_timer, SECRETS_PERIODIC_RETRY_US);
}

void ff_sec_init(const ff_cfg_t *cfg, const ff_cred_t *cred)
{
    s_cfg = cfg;
    s_cred = cred;
    s_local_rev = 0;
    s_retry_rounds = 0;

    nvs_handle_t handle;
    if (nvs_open(FF_SEC_NAMESPACE, NVS_READONLY, &handle) == ESP_OK) {
        uint32_t rev = 0;
        if (nvs_get_u32(handle, FF_SEC_KEY_REV, &rev) == ESP_OK) {
            s_local_rev = rev;
        }
        nvs_close(handle);
    }
    if (s_target_rev < s_local_rev) {
        s_target_rev = s_local_rev;
    }
    ESP_LOGI(TAG, "secrets_rev %" PRIu32 " in NVS", s_local_rev);
}

uint32_t ff_sec_rev(void)
{
    return s_local_rev;
}

bool ff_sec_synced(void)
{
    return !s_sync_in_flight && (s_local_rev >= s_target_rev || s_failed_rev >= s_target_rev);
}

static esp_err_t store_secrets_json(const cJSON *secrets_obj, uint32_t rev)
{
    if (!cJSON_IsObject(secrets_obj)) {
        return ESP_ERR_INVALID_ARG;
    }

    const cJSON *item = NULL;
    cJSON_ArrayForEach(item, secrets_obj)
    {
        if (item->string == NULL || !valid_secret_key(item->string) || !cJSON_IsString(item) ||
            item->valuestring == NULL) {
            ESP_LOGE(TAG, "invalid secret entry in device-secrets payload; refusing sync");
            return ESP_ERR_INVALID_ARG;
        }
    }

    nvs_handle_t handle;
    esp_err_t err = nvs_open(FF_SEC_NAMESPACE, NVS_READWRITE, &handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "cannot open NVS '%s' for writing: %s", FF_SEC_NAMESPACE,
                 esp_err_to_name(err));
        return err;
    }

    /* Write all validated incoming keys in-place BEFORE removing stale keys,
     * so a power loss or write error never wipes existing secrets. */
    cJSON_ArrayForEach(item, secrets_obj)
    {
        err = nvs_set_str(handle, item->string, item->valuestring);
        if (err != ESP_OK) {
            break;
        }
    }

    if (err == ESP_OK) {
        char stale_keys[SECRETS_MAX_STALE_KEYS][16];
        size_t stale_count = 0;
        nvs_iterator_t it = NULL;
        if (nvs_entry_find_in_handle(handle, NVS_TYPE_STR, &it) == ESP_OK) {
            while (it != NULL && stale_count < SECRETS_MAX_STALE_KEYS) {
                nvs_entry_info_t info;
                nvs_entry_info(it, &info);
                if (valid_secret_key(info.key) &&
                    !cJSON_HasObjectItem(secrets_obj, info.key)) {
                    strlcpy(stale_keys[stale_count], info.key, sizeof(stale_keys[0]));
                    stale_count++;
                }
                if (nvs_entry_next(&it) != ESP_OK) {
                    break;
                }
            }
            nvs_release_iterator(it);
        }
        for (size_t i = 0; i < stale_count; i++) {
            (void)nvs_erase_key(handle, stale_keys[i]);
        }
    }

    if (err == ESP_OK) {
        err = nvs_set_u32(handle, FF_SEC_KEY_REV, rev);
    }
    if (err == ESP_OK) {
        err = nvs_commit(handle);
    }
    nvs_close(handle);
    return err;
}

typedef struct {
    char url[FF_CFG_MAX_URI + sizeof(SECRETS_PATH)];
    char raw_cred[FF_CRED_MAX_USER + 1 + FF_CRED_MAX_PASS];
    unsigned char b64[260];
    char auth_hdr[276];
} secrets_scratch_t;

static void free_scratch(secrets_scratch_t *scratch)
{
    if (scratch != NULL) {
        mbedtls_platform_zeroize(scratch, sizeof(*scratch));
        free(scratch);
    }
}

static void clear_sync_in_flight(bool failed)
{
    portENTER_CRITICAL(&s_sec_lock);
    if (failed) {
        s_failed_rev = s_target_rev;
    }
    s_sync_in_flight = false;
    portEXIT_CRITICAL(&s_sec_lock);
}

static void run_secrets_sync(void)
{
    portENTER_CRITICAL(&s_sec_lock);
    const uint32_t target_at_start = s_target_rev;
    portEXIT_CRITICAL(&s_sec_lock);

    if (s_cfg == NULL || s_cred == NULL || s_cfg->api_base[0] == '\0' ||
        s_cred->device_id[0] == '\0' || s_cred->mqtt_pass[0] == '\0') {
        clear_sync_in_flight(true);
        return;
    }

    secrets_scratch_t *scratch = calloc(1, sizeof(*scratch));
    if (scratch == NULL) {
        clear_sync_in_flight(true);
        schedule_periodic_retry();
        return;
    }

    int written =
        snprintf(scratch->url, sizeof(scratch->url), "%s" SECRETS_PATH, s_cfg->api_base);
    if (written < 0 || (size_t)written >= sizeof(scratch->url)) {
        ESP_LOGE(TAG, "api_base too long for device-secrets URL");
        free_scratch(scratch);
        clear_sync_in_flight(true);
        return;
    }

    int cred_len = snprintf(scratch->raw_cred, sizeof(scratch->raw_cred), "%s:%s",
                            s_cred->device_id, s_cred->mqtt_pass);
    size_t b64_len = 0;
    if (cred_len <= 0 || (size_t)cred_len >= sizeof(scratch->raw_cred) ||
        mbedtls_base64_encode(scratch->b64, sizeof(scratch->b64) - 1, &b64_len,
                              (const unsigned char *)scratch->raw_cred, (size_t)cred_len) != 0) {
        free_scratch(scratch);
        clear_sync_in_flight(true);
        return;
    }
    memset(scratch->raw_cred, 0, sizeof(scratch->raw_cred));
    scratch->b64[b64_len] = '\0';

    snprintf(scratch->auth_hdr, sizeof(scratch->auth_hdr), "Basic %s",
             (const char *)scratch->b64);
    memset(scratch->b64, 0, sizeof(scratch->b64));

    const char *ca_pem = ff_cfg_ca_pem();
    const char *client_cert = NULL;
    const char *client_key = NULL;
    if (ff_cfg_same_origin(s_cfg->api_base, scratch->url)) {
        (void)ff_store_load_mtls(&client_cert, &client_key);
    }
    esp_http_client_config_t config = {
        .url = scratch->url,
        .method = HTTP_METHOD_GET,
        .timeout_ms = SECRETS_TIMEOUT_MS,
        .cert_pem = ca_pem,
        .client_cert_pem = client_cert,
        .client_key_pem = client_key,
        .crt_bundle_attach = ca_pem != NULL ? NULL : esp_crt_bundle_attach,
        .disable_auto_redirect = true,
    };
    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (client == NULL) {
        free_scratch(scratch);
        clear_sync_in_flight(true);
        schedule_periodic_retry();
        return;
    }
    esp_http_client_set_header(client, "authorization", scratch->auth_hdr);
    memset(scratch->auth_hdr, 0, sizeof(scratch->auth_hdr));

    char *response = calloc(1, SECRETS_MAX_RESPONSE + 1);
    if (response == NULL) {
        portENTER_CRITICAL(&s_sec_lock);
        s_failed_rev = target_at_start;
        portEXIT_CRITICAL(&s_sec_lock);
        goto done;
    }

    bool fetched = false;
    for (int attempt = 0; attempt < SECRETS_MAX_RETRIES; attempt++) {
        if (attempt > 0) {
            uint32_t delay_ms = (uint32_t)SECRETS_RETRY_BASE_MS << (attempt - 1);
            vTaskDelay(pdMS_TO_TICKS(delay_ms));
            (void)esp_http_client_close(client);
        }
        esp_err_t err = esp_http_client_open(client, 0);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "cannot reach %s (attempt %d/%d): %s", scratch->url, attempt + 1,
                     SECRETS_MAX_RETRIES, esp_err_to_name(err));
            continue;
        }
        int64_t content_length = esp_http_client_fetch_headers(client);
        int status = esp_http_client_get_status_code(client);
        if (content_length > SECRETS_MAX_RESPONSE) {
            ESP_LOGW(TAG, "device-secrets %d: response too large", status);
            break;
        }
        int read_len = esp_http_client_read_response(client, response, SECRETS_MAX_RESPONSE);
        if (read_len >= 0 && status == 200) {
            response[read_len] = '\0';
            fetched = true;
            break;
        }
        ESP_LOGW(TAG, "device-secrets HTTP %d (attempt %d/%d)", status, attempt + 1,
                 SECRETS_MAX_RETRIES);
        if (status >= 400 && status < 500 && status != 429) {
            break;
        }
    }

    if (!fetched) {
        portENTER_CRITICAL(&s_sec_lock);
        s_failed_rev = target_at_start;
        portEXIT_CRITICAL(&s_sec_lock);
        goto done;
    }

    cJSON *root = cJSON_Parse(response);
    if (root != NULL) {
        const cJSON *rev_item = cJSON_GetObjectItemCaseSensitive(root, "secrets_rev");
        const cJSON *secrets_obj = cJSON_GetObjectItemCaseSensitive(root, "secrets");
        if (cJSON_IsNumber(rev_item) && rev_item->valuedouble >= 0.0) {
            uint32_t rev = rev_item->valuedouble >= (double)UINT32_MAX
                               ? UINT32_MAX
                               : (uint32_t)rev_item->valuedouble;
            if (store_secrets_json(secrets_obj, rev) == ESP_OK) {
                portENTER_CRITICAL(&s_sec_lock);
                s_local_rev = rev;
                s_failed_rev = (rev < target_at_start) ? target_at_start : 0;
                s_retry_rounds = 0;
                if (s_target_rev < rev) {
                    s_target_rev = rev;
                }
                portEXIT_CRITICAL(&s_sec_lock);
                if (s_retry_timer != NULL) {
                    (void)esp_timer_stop(s_retry_timer);
                }
                ESP_LOGI(TAG, "synced secrets_rev %" PRIu32 " to NVS", rev);
                if (s_client != NULL && s_topic_announce[0] != '\0') {
                    char *announce = ff_identity_announce_json(s_cfg);
                    if (announce != NULL) {
                        (void)esp_mqtt_client_enqueue(s_client, s_topic_announce, announce, 0, 1,
                                                      1, true);
                        free(announce);
                    }
                }
            } else {
                portENTER_CRITICAL(&s_sec_lock);
                s_failed_rev = target_at_start;
                portEXIT_CRITICAL(&s_sec_lock);
            }
        } else {
            portENTER_CRITICAL(&s_sec_lock);
            s_failed_rev = target_at_start;
            portEXIT_CRITICAL(&s_sec_lock);
        }
        cJSON_Delete(root);
    } else {
        portENTER_CRITICAL(&s_sec_lock);
        s_failed_rev = target_at_start;
        portEXIT_CRITICAL(&s_sec_lock);
    }

done:
    if (response != NULL) {
        memset(response, 0, SECRETS_MAX_RESPONSE + 1);
        free(response);
    }
    esp_http_client_close(client);
    esp_http_client_cleanup(client);
    free_scratch(scratch);

    bool resync_now = false;
    bool need_periodic_retry = false;
    portENTER_CRITICAL(&s_sec_lock);
    if (s_local_rev < s_target_rev && s_failed_rev < s_target_rev && s_sec_task != NULL) {
        resync_now = true;
    } else {
        s_sync_in_flight = false;
        need_periodic_retry = (s_local_rev < s_target_rev);
    }
    portEXIT_CRITICAL(&s_sec_lock);
    if (resync_now) {
        xTaskNotifyGive(s_sec_task);
    } else if (need_periodic_retry) {
        schedule_periodic_retry();
    }
}

static void secrets_sync_task(void *arg)
{
    (void)arg;
    for (;;) {
        (void)ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        run_secrets_sync();
    }
}

static void start_sync_task(void)
{
    bool claimed = false;
    portENTER_CRITICAL(&s_sec_lock);
    if (!s_sync_in_flight) {
        s_sync_in_flight = true;
        claimed = true;
    }
    portEXIT_CRITICAL(&s_sec_lock);
    if (!claimed) {
        return;
    }
    if (s_sec_task == NULL) {
        if (s_sec_stack == NULL) {
            s_sec_stack = heap_caps_malloc(SECRETS_TASK_STACK * sizeof(StackType_t),
                                           MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        }
        if (s_sec_stack != NULL) {
            s_sec_task = xTaskCreateStatic(secrets_sync_task, "ff_sec", SECRETS_TASK_STACK, NULL,
                                           SECRETS_TASK_PRIO, s_sec_stack, &s_sec_tcb);
        }
        if (s_sec_task == NULL) {
            ESP_LOGE(TAG, "cannot start secrets sync task");
            clear_sync_in_flight(true);
            schedule_periodic_retry();
            return;
        }
    }
    xTaskNotifyGive(s_sec_task);
}

void ff_sec_on_cfg(uint32_t target_rev, esp_mqtt_client_handle_t client,
                   const char *topic_announce)
{
    bool should_sync = false;
    portENTER_CRITICAL(&s_sec_lock);
    s_client = client;
    if (topic_announce != NULL) {
        strlcpy(s_topic_announce, topic_announce, sizeof(s_topic_announce));
    }
    if (target_rev > s_local_rev) {
        if (target_rev > s_target_rev) {
            s_retry_rounds = 0;
        }
        s_target_rev = target_rev;
        should_sync = true;
    }
    portEXIT_CRITICAL(&s_sec_lock);
    if (should_sync) {
        start_sync_task();
    }
}
