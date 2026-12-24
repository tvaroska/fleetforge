/*
 * ff_net_thread — OpenThread 802.15.4 IPv6 mesh link adapter behind `ff_net_adapter.h` (`V3-2`).
 *
 * Enables 100+ sleepy/mesh ESP32-C6 and ESP32-H2 nodes to join a Thread Border Router over
 * native IPv6 + NAT64/DNS64 and speak standard Fleetforge MQTTS + HTTPS `ffdelta-v1` OTA
 * with zero changes to the enroll, MQTT, or OTA layers above `ff_net.h`.
 *
 * Compiled in only when BOTH `CONFIG_FF_NET_THREAD_ENABLED=y` and `CONFIG_OPENTHREAD_ENABLED=y`;
 * otherwise collapses to tiny `ESP_ERR_NOT_SUPPORTED` stubs so default Wi-Fi builds pay 0 bytes.
 */

#include "ff_net_adapter.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "esp_log.h"
#include "sdkconfig.h"

static const char *TAG = "ff-thread";

#if defined(CONFIG_FF_NET_THREAD_ENABLED) && CONFIG_FF_NET_THREAD_ENABLED && \
    defined(CONFIG_OPENTHREAD_ENABLED) && CONFIG_OPENTHREAD_ENABLED

#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_netif.h"
#include "esp_openthread.h"
#include "esp_openthread_lock.h"
#include "esp_openthread_netif_glue.h"
#include "esp_openthread_types.h"
#include "esp_vfs_eventfd.h"
#include "ff_cfg_internal.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "openthread/dataset.h"
#include "openthread/instance.h"
#include "openthread/ip6.h"
#include "openthread/link.h"
#include "openthread/thread.h"

#define OT_TASK_STACK 6144
#define OT_TASK_PRIO 5
#define OT_SED_POLL_MS 3000U

static esp_netif_t *s_ot_netif;
static StaticTask_t s_ot_tcb;
static StackType_t *s_ot_stack;
static bool s_ot_started;
static volatile bool s_ot_attached;

static bool decode_dataset_hex(const char *hex, otOperationalDatasetTlvs *out)
{
    if (hex == NULL || out == NULL) {
        return false;
    }
    size_t hex_len = strlen(hex);
    if (hex_len == 0U || (hex_len % 2U) != 0U || (hex_len / 2U) > sizeof(out->mTlvs)) {
        return false;
    }
    size_t n = hex_len / 2U;
    for (size_t i = 0; i < n; i++) {
        unsigned int hi = 0;
        unsigned int lo = 0;
        char c0 = hex[i * 2U];
        char c1 = hex[i * 2U + 1U];
        if (c0 >= '0' && c0 <= '9') {
            hi = (unsigned int)(c0 - '0');
        } else if (c0 >= 'a' && c0 <= 'f') {
            hi = (unsigned int)(c0 - 'a' + 10);
        } else if (c0 >= 'A' && c0 <= 'F') {
            hi = (unsigned int)(c0 - 'A' + 10);
        } else {
            return false;
        }
        if (c1 >= '0' && c1 <= '9') {
            lo = (unsigned int)(c1 - '0');
        } else if (c1 >= 'a' && c1 <= 'f') {
            lo = (unsigned int)(c1 - 'a' + 10);
        } else if (c1 >= 'A' && c1 <= 'F') {
            lo = (unsigned int)(c1 - 'A' + 10);
        } else {
            return false;
        }
        out->mTlvs[i] = (uint8_t)((hi << 4) | lo);
    }
    out->mLength = (uint8_t)n;
    return true;
}

static void on_ot_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    (void)base;
    (void)data;
    if (id == OPENTHREAD_EVENT_ATTACHED) {
        s_ot_attached = true;
        ESP_LOGI(TAG, "attached to Thread 802.15.4 mesh; awaiting IPv6 address");
    } else if (id == OPENTHREAD_EVENT_DETACHED) {
        s_ot_attached = false;
        ESP_LOGW(TAG, "detached from Thread mesh");
    }
}

static void on_ot_got_ip6(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    (void)base;
    (void)id;
    const ip_event_got_ip6_t *evt = (const ip_event_got_ip6_t *)data;
    if (evt == NULL || evt->esp_netif != s_ot_netif || !s_ot_attached) {
        return;
    }
    esp_ip6_addr_t ip6 = evt->ip6_info.ip;
    if (esp_netif_ip6_get_addr_type(&ip6) == ESP_IP6_ADDR_IS_LINK_LOCAL) {
        return;
    }
    ff_net_report_got_ip6(evt->esp_netif);
}

static void ot_worker_task(void *arg)
{
    (void)arg;
    esp_openthread_launch_mainloop();
    esp_openthread_netif_glue_deinit();
    vTaskDelete(NULL);
}

esp_err_t ff_net_thread_start(const ff_cfg_t *cfg)
{
    if (cfg == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_ot_started) {
        return ESP_OK;
    }

    esp_vfs_eventfd_config_t eventfd_cfg = {
        .max_fds = 3,
    };
    esp_err_t err = esp_vfs_eventfd_register(&eventfd_cfg);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "esp_vfs_eventfd_register: %s", esp_err_to_name(err));
        return err;
    }

    bool lock_inited = false;
    bool ot_inited = false;
    bool glue_attached = false;
    bool ot_evt_reg = false;
    bool ip6_evt_reg = false;

    err = esp_openthread_lock_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "esp_openthread_lock_init: %s", esp_err_to_name(err));
        return err;
    }
    lock_inited = (err == ESP_OK);

    esp_openthread_platform_config_t ot_cfg = {
        .radio_config = {
            .radio_mode = RADIO_MODE_NATIVE,
        },
        .host_config = {
            .host_connection_mode = HOST_CONNECTION_MODE_NONE,
        },
        .port_config = {
            .storage_partition_name = "nvs",
            .netif_queue_size = 10,
            .task_queue_size = 10,
        },
    };
    err = esp_openthread_init(&ot_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_openthread_init: %s", esp_err_to_name(err));
        goto fail;
    }
    ot_inited = true;

    esp_netif_config_t netif_cfg = ESP_NETIF_DEFAULT_OPENTHREAD();
    s_ot_netif = esp_netif_new(&netif_cfg);
    if (s_ot_netif == NULL) {
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    void *glue = esp_openthread_netif_glue_init(&ot_cfg);
    if (glue == NULL) {
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    err = esp_netif_attach(s_ot_netif, glue);
    if (err != ESP_OK) {
        esp_openthread_netif_glue_deinit();
        goto fail;
    }
    glue_attached = true;

    err = esp_event_handler_register(OPENTHREAD_EVENT, ESP_EVENT_ANY_ID, &on_ot_event, NULL);
    if (err != ESP_OK) {
        goto fail;
    }
    ot_evt_reg = true;
    err = esp_event_handler_register(IP_EVENT, IP_EVENT_GOT_IP6, &on_ot_got_ip6, NULL);
    if (err != ESP_OK) {
        goto fail;
    }
    ip6_evt_reg = true;

    esp_openthread_lock_acquire(portMAX_DELAY);
    otInstance *inst = esp_openthread_get_instance();
    if (inst == NULL) {
        esp_openthread_lock_release();
        ESP_LOGE(TAG, "esp_openthread_get_instance returned NULL");
        err = ESP_ERR_INVALID_STATE;
        goto fail;
    }
    const char *ds_hex = cfg->thread_dataset != NULL ? cfg->thread_dataset : ff_cfg_thread_dataset();
    if (ds_hex != NULL && ds_hex[0] != '\0') {
        otOperationalDatasetTlvs tlvs;
        memset(&tlvs, 0, sizeof(tlvs));
        if (decode_dataset_hex(ds_hex, &tlvs)) {
            otError ot_err = otDatasetSetActiveTlvs(inst, &tlvs);
            if (ot_err != OT_ERROR_NONE) {
                ESP_LOGW(TAG, "otDatasetSetActiveTlvs failed (%d)", (int)ot_err);
            }
        } else {
            ESP_LOGW(TAG, "invalid thread_dataset hex in ff_cfg ignored");
        }
    }
    if (strcmp(cfg->power, "sleepy") == 0) {
        otLinkModeConfig mode = {
            .mRxOnWhenIdle = false,
            .mDeviceType = false,
            .mNetworkData = false,
        };
        (void)otThreadSetLinkMode(inst, mode);
        (void)otLinkSetPollPeriod(inst, OT_SED_POLL_MS);
    }
    (void)otIp6SetEnabled(inst, true);
    (void)otThreadSetEnabled(inst, true);
    esp_openthread_lock_release();

    if (s_ot_stack == NULL) {
        s_ot_stack = heap_caps_malloc(OT_TASK_STACK * sizeof(StackType_t),
                                      MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    if (s_ot_stack == NULL) {
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    if (xTaskCreateStatic(ot_worker_task, "ff_thread", OT_TASK_STACK, NULL, OT_TASK_PRIO,
                          s_ot_stack, &s_ot_tcb) == NULL) {
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    s_ot_started = true;
    ESP_LOGI(TAG, "OpenThread 802.15.4 IPv6 mesh adapter started (power=%s)", cfg->power);
    return ESP_OK;

fail:
    if (ip6_evt_reg) {
        (void)esp_event_handler_unregister(IP_EVENT, IP_EVENT_GOT_IP6, &on_ot_got_ip6);
    }
    if (ot_evt_reg) {
        (void)esp_event_handler_unregister(OPENTHREAD_EVENT, ESP_EVENT_ANY_ID, &on_ot_event);
    }
    if (glue_attached) {
        esp_openthread_netif_glue_deinit();
    }
    if (s_ot_netif != NULL) {
        esp_netif_destroy(s_ot_netif);
        s_ot_netif = NULL;
    }
    if (ot_inited) {
        (void)esp_openthread_deinit();
    }
    if (lock_inited) {
        esp_openthread_lock_deinit();
    }
    s_ot_attached = false;
    return err;
}

bool ff_net_thread_rssi(int *out_dbm)
{
    if (out_dbm == NULL || !s_ot_started || !s_ot_attached) {
        return false;
    }
    int8_t rssi = 0;
    bool ok = false;
    if (esp_openthread_lock_acquire(pdMS_TO_TICKS(100))) {
        otInstance *inst = esp_openthread_get_instance();
        if (inst != NULL && otThreadGetParentLastRssi(inst, &rssi) == OT_ERROR_NONE) {
            *out_dbm = (int)rssi;
            ok = true;
        }
        esp_openthread_lock_release();
    }
    return ok;
}

esp_err_t ff_net_thread_set_offline_mode(bool offline)
{
    if (!s_ot_started) {
        return ESP_OK;
    }
    if (!esp_openthread_lock_acquire(pdMS_TO_TICKS(500))) {
        return ESP_ERR_TIMEOUT;
    }
    otInstance *inst = esp_openthread_get_instance();
    if (inst != NULL) {
        (void)otThreadSetEnabled(inst, !offline);
    }
    esp_openthread_lock_release();
    if (offline) {
        s_ot_attached = false;
    }
    return ESP_OK;
}

#else

esp_err_t ff_net_thread_start(const ff_cfg_t *cfg)
{
    (void)cfg;
    ESP_LOGE(TAG, "this build has no OpenThread adapter (CONFIG_FF_NET_THREAD_ENABLED/"
                  "CONFIG_OPENTHREAD_ENABLED off for %s) but ff_cfg says link=thread",
             CONFIG_IDF_TARGET);
    return ESP_ERR_NOT_SUPPORTED;
}

bool ff_net_thread_rssi(int *out_dbm)
{
    (void)out_dbm;
    return false;
}

esp_err_t ff_net_thread_set_offline_mode(bool offline)
{
    (void)offline;
    return ESP_OK;
}

#endif
