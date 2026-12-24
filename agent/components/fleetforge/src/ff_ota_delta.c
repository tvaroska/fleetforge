/*
 * ff_ota_delta — streaming on-device `ffdelta-v1` OTA apply (`V3-1`, closing `D-21`).
 *
 * Reads unchanged spans from the active running partition via `esp_partition_read()` and
 * splices new literals directly into the inactive OTA slot via `esp_ota_write()` using
 * O(1) DRAM (`ff_delta_stream_t` + 4 KB buffers). Read-back SHA-256 and ECDSA P-256
 * verification run strictly BEFORE `esp_ota_end()` and `esp_ota_set_boot_partition()`.
 *
 * Failure fallback rule (`spec/device-protocol.md` -> `artifact.delta`): on any delta
 * download, `from_sha256`, `patch_sha256`, decode, read-back digest, or signature fault,
 * the inactive write is aborted without touching `otadata` and `FF_DELTA_STAGE_FALLBACK`
 * tells `ota_task` to fall back cleanly to the full `artifact.url`.
 */

#define FF_OTA_INTERNAL_IMPL
#include "ff_ota_internal.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_image_format.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "ff_cfg_internal.h"
#include "ff_delta.h"
#include "ff_mqtt_internal.h"
#include "ff_store_internal.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mbedtls/sha256.h"
#include "sdkconfig.h"

static const char *TAG = "ff-ota-delta";

#ifndef FF_OTA_DELTA_ENABLED
#if defined(CONFIG_FF_OTA_DELTA_ENABLED)
#define FF_OTA_DELTA_ENABLED CONFIG_FF_OTA_DELTA_ENABLED
#else
#define FF_OTA_DELTA_ENABLED 1
#endif
#endif

bool ff_ota_supports_delta(void)
{
    return FF_OTA_DELTA_ENABLED != 0;
}

static bool hex_decode_sha256(const char *hex, uint8_t out[32])
{
    if (hex == NULL) {
        return false;
    }
    for (size_t i = 0; i < 32U; i++) {
        unsigned int hi = 0;
        unsigned int lo = 0;
        char c0 = hex[i * 2U];
        char c1 = hex[i * 2U + 1U];
        if (c0 >= '0' && c0 <= '9') {
            hi = (unsigned int)(c0 - '0');
        } else if (c0 >= 'a' && c0 <= 'f') {
            hi = (unsigned int)(c0 - 'a' + 10);
        } else {
            return false;
        }
        if (c1 >= '0' && c1 <= '9') {
            lo = (unsigned int)(c1 - '0');
        } else if (c1 >= 'a' && c1 <= 'f') {
            lo = (unsigned int)(c1 - 'a' + 10);
        } else {
            return false;
        }
        out[i] = (uint8_t)((hi << 4) | lo);
    }
    return hex[64] == '\0';
}

typedef struct {
    const esp_partition_t *running;
    esp_ota_handle_t ota_handle;
    size_t expected_offset;
} delta_io_ctx_t;

static int delta_read_base(size_t offset, uint8_t *dst, size_t len, void *ctx)
{
    delta_io_ctx_t *io = (delta_io_ctx_t *)ctx;
    return esp_partition_read(io->running, offset, dst, len) == ESP_OK ? 0 : -1;
}

static int delta_write_out(size_t offset, const uint8_t *src, size_t len, void *ctx)
{
    delta_io_ctx_t *io = (delta_io_ctx_t *)ctx;
    if (offset != io->expected_offset) {
        return -1;
    }
    if (esp_ota_write(io->ota_handle, src, len) != ESP_OK) {
        return -1;
    }
    io->expected_offset += len;
    return 0;
}

static bool running_image_length(const esp_partition_t *running, size_t *out_len)
{
    const esp_partition_pos_t pos = {
        .offset = running->address,
        .size = running->size,
    };
    esp_image_metadata_t meta;
    memset(&meta, 0, sizeof(meta));
    if (esp_image_verify(ESP_IMAGE_VERIFY_SILENT, &pos, &meta) != ESP_OK ||
        meta.image_len == 0U || meta.image_len > running->size) {
        return false;
    }
    *out_len = (size_t)meta.image_len;
    return true;
}

ff_ota_delta_rc_t try_delta_ota(const ff_ota_cmd_t *cmd, const esp_partition_t *target)
{
    if (!ff_ota_supports_delta() || cmd == NULL || cmd->delta == NULL || target == NULL) {
        return FF_DELTA_STAGE_FALLBACK;
    }
    const ff_ota_delta_t *delta = cmd->delta;
    if (delta->url[0] == '\0' || delta->from_sha256[0] == '\0' ||
        delta->patch_sha256[0] == '\0' || delta->size == 0U ||
        delta->size > FF_DELTA_MAX_TARGET_BYTES) {
        return FF_DELTA_STAGE_FALLBACK;
    }

    const esp_partition_t *running = esp_ota_get_running_partition();
    if (running == NULL) {
        return FF_DELTA_STAGE_FALLBACK;
    }

    size_t base_len = 0U;
    if (!running_image_length(running, &base_len)) {
        ESP_LOGW(TAG, "update %s: cannot size running slot for delta; falling back", cmd->cmd_id);
        return FF_DELTA_STAGE_FALLBACK;
    }

    char base_hex[65];
    uint8_t base_raw[32];
    if (partition_digest(running, base_len, base_hex, base_raw) != ESP_OK) {
        ESP_LOGW(TAG, "update %s: cannot hash running slot for delta; falling back", cmd->cmd_id);
        return FF_DELTA_STAGE_FALLBACK;
    }
    if (strcmp(base_hex, delta->from_sha256) != 0) {
        ESP_LOGW(TAG, "update %s: active slot sha256 disagrees with delta from_sha256; falling back",
                 cmd->cmd_id);
        return FF_DELTA_STAGE_FALLBACK;
    }

    uint8_t expected_to_raw[32];
    if (!hex_decode_sha256(cmd->sha256, expected_to_raw)) {
        return FF_DELTA_STAGE_FALLBACK;
    }

    ff_ota_delta_rc_t result = FF_DELTA_STAGE_FALLBACK;
    char *resolved = malloc(OTA_RESOLVED_URL_MAX);
    uint8_t *rx_buf = malloc(OTA_READBACK_CHUNK);
    uint8_t *copy_buf = malloc(OTA_READBACK_CHUNK);
    ff_delta_stream_t *stream = malloc(sizeof(ff_delta_stream_t));
    esp_http_client_handle_t client = NULL;
    esp_ota_handle_t ota_handle = 0;
    bool ota_open = false;
    mbedtls_sha256_context patch_sha;
    bool patch_sha_init = false;

    if (resolved == NULL || rx_buf == NULL || copy_buf == NULL || stream == NULL) {
        ESP_LOGW(TAG, "update %s: insufficient DRAM for delta buffers; falling back", cmd->cmd_id);
        goto cleanup;
    }
    if (cancel_requested()) {
        result = FF_DELTA_STAGE_CANCELLED;
        goto cleanup;
    }
    if (resolve_artifact_url(delta->url, resolved) != ESP_OK) {
        ESP_LOGW(TAG, "update %s: cannot resolve delta artifact URL; falling back", cmd->cmd_id);
        goto cleanup;
    }
    if (cancel_requested()) {
        result = FF_DELTA_STAGE_CANCELLED;
        goto cleanup;
    }

    const char *ca_pem = ff_cfg_ca_pem();
    const char *client_cert = NULL;
    const char *client_key = NULL;
    if (ff_cfg_same_origin(ff_cfg_api_base(), resolved)) {
        (void)ff_store_load_mtls(&client_cert, &client_key);
    }
    esp_http_client_config_t http = {
        .url = resolved,
        .method = HTTP_METHOD_GET,
        .cert_pem = ca_pem,
        .client_cert_pem = client_cert,
        .client_key_pem = client_key,
        .crt_bundle_attach = ca_pem != NULL ? NULL : esp_crt_bundle_attach,
        .timeout_ms = OTA_HTTP_TIMEOUT_MS,
        .keep_alive_enable = true,
        .buffer_size = OTA_HTTP_RX_BUFFER,
        .buffer_size_tx = OTA_HTTP_TX_BUFFER,
    };
    client = esp_http_client_init(&http);
    if (client == NULL || esp_http_client_open(client, 0) != ESP_OK ||
        esp_http_client_fetch_headers(client) < 0 ||
        esp_http_client_get_status_code(client) != 200) {
        ESP_LOGW(TAG, "update %s: delta HTTP fetch failed; falling back", cmd->cmd_id);
        goto cleanup;
    }

    size_t ota_alloc_size = cmd->size > 0U ? cmd->size : OTA_WITH_SEQUENTIAL_WRITES;
    if (esp_ota_begin(target, ota_alloc_size, &ota_handle) != ESP_OK) {
        ESP_LOGW(TAG, "update %s: esp_ota_begin failed for delta; falling back", cmd->cmd_id);
        goto cleanup;
    }
    ota_open = true;

    delta_io_ctx_t io = {
        .running = running,
        .ota_handle = ota_handle,
        .expected_offset = 0U,
    };
    if (ff_delta_stream_init(stream, base_len, base_raw, expected_to_raw, delta_read_base,
                             delta_write_out, copy_buf, OTA_READBACK_CHUNK, &io) != FF_DELTA_OK) {
        goto cleanup;
    }

    mbedtls_sha256_init(&patch_sha);
    patch_sha_init = true;
    if (mbedtls_sha256_starts(&patch_sha, 0) != 0) {
        goto cleanup;
    }

    ESP_LOGI(TAG, "update %s: streaming ffdelta-v1 patch (%u bytes) into %s", cmd->cmd_id,
             (unsigned)delta->size, target->label);
    ff_mqtt_publish_status(cmd->cmd_id, FF_STATUS_DOWNLOADING, 0, NULL);

    size_t patch_total = 0U;
    int retry_attempt = 0;
    int64_t last_progress_us = esp_timer_get_time();
    for (;;) {
        if (cancel_requested()) {
            result = FF_DELTA_STAGE_CANCELLED;
            goto cleanup;
        }
        if ((esp_timer_get_time() - last_progress_us) >= (int64_t)OTA_STALL_MS * 1000LL) {
            ESP_LOGW(TAG, "update %s: delta stream stalled; falling back", cmd->cmd_id);
            goto cleanup;
        }
        int r = esp_http_client_read(client, (char *)rx_buf, OTA_READBACK_CHUNK);
        if (r == 0 && esp_http_client_is_complete_data_received(client)) {
            break;
        }
        if (r <= 0) {
            if (retry_attempt >= OTA_MAX_RETRIES) {
                ESP_LOGW(TAG, "update %s: delta transfer retries exhausted; falling back",
                         cmd->cmd_id);
                goto cleanup;
            }
            uint32_t delay_ms = (uint32_t)OTA_RETRY_BASE_MS << retry_attempt;
            retry_attempt++;
            char range_hdr[48];
            snprintf(range_hdr, sizeof(range_hdr), "bytes=%u-", (unsigned)patch_total);
            esp_http_client_close(client);
            vTaskDelay(pdMS_TO_TICKS(delay_ms));
            if (cancel_requested()) {
                result = FF_DELTA_STAGE_CANCELLED;
                goto cleanup;
            }
            (void)esp_http_client_set_header(client, "Range", range_hdr);
            if (esp_http_client_open(client, 0) != ESP_OK ||
                esp_http_client_fetch_headers(client) < 0) {
                esp_http_client_close(client);
                continue;
            }
            int st = esp_http_client_get_status_code(client);
            if (st != 206 && !(patch_total == 0U && st == 200)) {
                esp_http_client_close(client);
                goto cleanup;
            }
            continue;
        }
        retry_attempt = 0;
        if ((size_t)r > delta->size - patch_total) {
            ESP_LOGW(TAG, "update %s: delta stream exceeded declared size; falling back",
                     cmd->cmd_id);
            goto cleanup;
        }
        if (mbedtls_sha256_update(&patch_sha, rx_buf, (size_t)r) != 0) {
            goto cleanup;
        }
        ff_delta_err_t derr = ff_delta_stream_feed(stream, rx_buf, (size_t)r);
        if (derr != FF_DELTA_OK) {
            ESP_LOGW(TAG, "update %s: ffdelta-v1 decode error (%d); falling back", cmd->cmd_id,
                     (int)derr);
            goto cleanup;
        }
        patch_total += (size_t)r;
        last_progress_us = esp_timer_get_time();
    }

    if (patch_total != delta->size) {
        ESP_LOGW(TAG, "update %s: delta patch size %u != %u; falling back", cmd->cmd_id,
                 (unsigned)patch_total, (unsigned)delta->size);
        goto cleanup;
    }

    uint8_t patch_raw[32];
    if (mbedtls_sha256_finish(&patch_sha, patch_raw) != 0) {
        goto cleanup;
    }
    char patch_hex[65];
    hex_encode(patch_raw, sizeof(patch_raw), patch_hex);
    if (strcmp(patch_hex, delta->patch_sha256) != 0) {
        ESP_LOGW(TAG, "update %s: delta patch_sha256 mismatch; falling back", cmd->cmd_id);
        goto cleanup;
    }

    size_t reconstructed_len = 0U;
    ff_delta_err_t fin_err = ff_delta_stream_finish(stream, &reconstructed_len);
    if (fin_err != FF_DELTA_OK || (cmd->size != 0U && reconstructed_len != cmd->size) ||
        reconstructed_len > target->size) {
        ESP_LOGW(TAG, "update %s: delta finish failed (%d, %u B); falling back", cmd->cmd_id,
                 (int)fin_err, (unsigned)reconstructed_len);
        goto cleanup;
    }

    ff_mqtt_publish_status(cmd->cmd_id, FF_STATUS_VERIFYING, FF_STATUS_PCT_NONE, NULL);
    char digest[65];
    uint8_t digest_raw[32];
    if (partition_digest(target, reconstructed_len, digest, digest_raw) != ESP_OK ||
        strcmp(digest, cmd->sha256) != 0) {
        ESP_LOGW(TAG, "update %s: reconstructed slot sha256 mismatch; falling back", cmd->cmd_id);
        goto cleanup;
    }
    const char *sig_detail = "signature invalid";
    if (!verify_artifact_signature(digest_raw, cmd->sig, &sig_detail)) {
        ESP_LOGW(TAG, "update %s: reconstructed slot %s; falling back", cmd->cmd_id, sig_detail);
        goto cleanup;
    }
    if (cancel_requested()) {
        result = FF_DELTA_STAGE_CANCELLED;
        goto cleanup;
    }

    esp_err_t end_err = esp_ota_end(ota_handle);
    ota_open = false;
    if (end_err != ESP_OK) {
        ESP_LOGW(TAG, "update %s: esp_ota_end rejected delta image (%s); falling back",
                 cmd->cmd_id, esp_err_to_name(end_err));
        goto cleanup;
    }
    if (esp_ota_set_boot_partition(target) != ESP_OK) {
        (void)restore_boot_partition(WHY_REJECTED);
        goto cleanup;
    }

    ESP_LOGI(TAG, "update %s: delta verified (%u B patch -> %u B slot %s); boot switched",
             cmd->cmd_id, (unsigned)patch_total, (unsigned)reconstructed_len, target->label);
    result = FF_DELTA_STAGE_OK;

cleanup:
    if (patch_sha_init) {
        mbedtls_sha256_free(&patch_sha);
    }
    if (client != NULL) {
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
    }
    if (ota_open) {
        (void)esp_ota_abort(ota_handle);
    }
    free(stream);
    free(copy_buf);
    free(rx_buf);
    free(resolved);
    return result;
}
