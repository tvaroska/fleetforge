/*
 * ff_identity_hb — zero-heap steady-state `up/hb` formatter (`F-2` / `F-3`).
 *
 * Split from `ff_identity.c` so the identity module stays compact while keeping heartbeat
 * formatting self-contained with zero `cJSON` / heap churn.
 */

#include "ff_identity_internal.h"

#include <inttypes.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "ff_net_internal.h"

/* Reported in up/hb as `boot_ok`: true unless otadata says ESP_OTA_IMG_PENDING_VERIFY.
 * Read fresh on EVERY heartbeat, never cached at boot. */
static bool boot_ok(void)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    if (running == NULL || esp_ota_get_state_partition(running, &state) != ESP_OK) {
        return true;
    }
    return state != ESP_OTA_IMG_PENDING_VERIFY;
}

static bool append_raw(char *out, size_t cap, size_t *pos, const char *text)
{
    const size_t len = strlen(text);
    if (len >= cap - *pos) {
        return false;
    }
    memcpy(out + *pos, text, len + 1);
    *pos += len;
    return true;
}

static bool append_key(char *out, size_t cap, size_t *pos, bool first, const char *key)
{
    int n = snprintf(out + *pos, cap - *pos, "%s\"%s\":", first ? "{" : ",", key);
    if (n < 0 || (size_t)n >= cap - *pos) {
        return false;
    }
    *pos += (size_t)n;
    return true;
}

static bool append_str_field(char *out, size_t cap, size_t *pos, bool first, const char *key,
                             const char *val)
{
    if (!append_key(out, cap, pos, first, key) || !append_raw(out, cap, pos, "\"")) {
        return false;
    }
    for (const unsigned char *p = (const unsigned char *)(val != NULL ? val : ""); *p != '\0';
         p++) {
        char esc[8];
        const char *rep = NULL;
        switch (*p) {
        case '"':
            rep = "\\\"";
            break;
        case '\\':
            rep = "\\\\";
            break;
        case '\b':
            rep = "\\b";
            break;
        case '\f':
            rep = "\\f";
            break;
        case '\n':
            rep = "\\n";
            break;
        case '\r':
            rep = "\\r";
            break;
        case '\t':
            rep = "\\t";
            break;
        default:
            if (*p < 0x20U) {
                snprintf(esc, sizeof(esc), "\\u%04x", (unsigned)*p);
                rep = esc;
            } else {
                esc[0] = (char)*p;
                esc[1] = '\0';
                rep = esc;
            }
            break;
        }
        if (!append_raw(out, cap, pos, rep)) {
            return false;
        }
    }
    return append_raw(out, cap, pos, "\"");
}

static bool append_u32_field(char *out, size_t cap, size_t *pos, const char *key, uint32_t val)
{
    if (!append_key(out, cap, pos, false, key)) {
        return false;
    }
    int n = snprintf(out + *pos, cap - *pos, "%" PRIu32, val);
    if (n < 0 || (size_t)n >= cap - *pos) {
        return false;
    }
    *pos += (size_t)n;
    return true;
}

static bool append_rssi_field(char *out, size_t cap, size_t *pos, const char *key)
{
    if (!append_key(out, cap, pos, false, key)) {
        return false;
    }
    int rssi = 0;
    int n = ff_net_rssi(&rssi) ? snprintf(out + *pos, cap - *pos, "%d", rssi)
                               : snprintf(out + *pos, cap - *pos, "null");
    if (n < 0 || (size_t)n >= cap - *pos) {
        return false;
    }
    *pos += (size_t)n;
    return true;
}

static bool append_bool_field(char *out, size_t cap, size_t *pos, const char *key, bool val)
{
    if (!append_key(out, cap, pos, false, key)) {
        return false;
    }
    return append_raw(out, cap, pos, val ? "true" : "false");
}

/* M2 F-2 & F-3: format `up/hb` directly into caller storage with zero cJSON/heap churn,
 * reporting `largest_free_block` (`MALLOC_CAP_INTERNAL`) beside `min_free_heap`. */
int ff_identity_heartbeat_json(uint32_t uptime_s, char *out, size_t cap)
{
    if (out == NULL || cap == 0) {
        return -1;
    }
    size_t pos = 0;
    out[0] = '\0';
    if (!append_str_field(out, cap, &pos, true, "fw_version", ff_identity_fw_version()) ||
        !append_u32_field(out, cap, &pos, "uptime_s", uptime_s) ||
        !append_rssi_field(out, cap, &pos, "rssi") ||
        !append_u32_field(out, cap, &pos, "free_heap", esp_get_free_heap_size()) ||
        !append_u32_field(out, cap, &pos, "min_free_heap", esp_get_minimum_free_heap_size()) ||
        !append_u32_field(out, cap, &pos, "largest_free_block", (uint32_t)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)) ||
        !append_bool_field(out, cap, &pos, "boot_ok", boot_ok()) ||
        !append_raw(out, cap, &pos, "}")) {
        out[0] = '\0';
        return -1;
    }
    return (int)pos;
}
