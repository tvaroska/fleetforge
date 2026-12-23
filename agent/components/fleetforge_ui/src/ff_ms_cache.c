#if !defined(ESP_PLATFORM) && (defined(__unix__) || defined(__APPLE__))
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#endif

#include "ff_ms_cache.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#if !defined(ESP_PLATFORM) && (defined(__unix__) || defined(__APPLE__))
#include <unistd.h>
#endif

#if defined(ESP_PLATFORM) && defined(CONFIG_MS_OFFLINE_CACHE_LITTLEFS) && CONFIG_MS_OFFLINE_CACHE_LITTLEFS
#include "esp_littlefs.h"
#endif

static uint32_t read_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void write_le32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

static uint32_t crc32_step(uint32_t crc, const uint8_t *data, size_t len)
{
    for (size_t i = 0u; i < len; i++) {
        crc ^= (uint32_t)data[i];
        for (unsigned bit = 0u; bit < 8u; bit++) {
            uint32_t mask = (crc & 1u) != 0u ? 0xEDB88320u : 0u;
            crc = (crc >> 1) ^ mask;
        }
    }
    return crc;
}

uint32_t ms_crc32(const uint8_t *data, size_t len)
{
    if (data == NULL && len > 0u) return 0u;
    uint32_t crc = 0xFFFFFFFFu;
    if (len > 0u) {
        crc = crc32_step(crc, data, len);
    }
    return ~crc;
}

static uint32_t compute_blob_crc(const uint8_t *blob, size_t payload_len)
{
    uint32_t crc = 0xFFFFFFFFu;
    crc = crc32_step(crc, blob + 4u, 8u);
    crc = crc32_step(crc, blob + 16u, (size_t)MS_ETAG_MAX + payload_len);
    return ~crc;
}

ms_cache_status_t ms_cache_encode(const char *etag, const char *json, size_t json_len,
                                  uint8_t *blob_out, size_t blob_cap, size_t *out_blob_len)
{
    if (out_blob_len != NULL) *out_blob_len = 0u;
    if (etag == NULL || json == NULL || blob_out == NULL) return MS_CACHE_ERR_ARG;
    if (json_len == 0u || json_len > (size_t)MS_CACHE_MAX_BYTES) return MS_CACHE_ERR_LENGTH;

    const void *nul = memchr(etag, '\0', (size_t)MS_ETAG_MAX);
    if (nul == NULL) return MS_CACHE_ERR_ARG;
    size_t etag_len = (size_t)((const char *)nul - etag);
    if (etag_len == 0u) return MS_CACHE_ERR_ARG;

    size_t total_len = MS_CACHE_HEADER_SIZE + json_len;
    if (total_len > blob_cap) return MS_CACHE_ERR_LENGTH;

    memset(blob_out, 0, MS_CACHE_HEADER_SIZE);
    blob_out[0] = (uint8_t)MS_CACHE_MAGIC_0;
    blob_out[1] = (uint8_t)MS_CACHE_MAGIC_1;
    blob_out[2] = (uint8_t)MS_CACHE_MAGIC_2;
    blob_out[3] = (uint8_t)MS_CACHE_MAGIC_3;
    write_le32(blob_out + 4u, MS_CACHE_VERSION);
    write_le32(blob_out + 8u, (uint32_t)json_len);
    memcpy(blob_out + 16u, etag, etag_len);
    memcpy(blob_out + MS_CACHE_HEADER_SIZE, json, json_len);

    uint32_t crc = compute_blob_crc(blob_out, json_len);
    write_le32(blob_out + 12u, crc);

    if (out_blob_len != NULL) *out_blob_len = total_len;
    return MS_CACHE_OK;
}

ms_cache_status_t ms_cache_decode(const uint8_t *blob, size_t blob_len,
                                  char *etag_out, size_t etag_cap,
                                  char *json_out, size_t json_cap, size_t *out_json_len)
{
    if (out_json_len != NULL) *out_json_len = 0u;
    if (blob == NULL || etag_out == NULL || json_out == NULL || etag_cap == 0u || json_cap == 0u) {
        return MS_CACHE_ERR_ARG;
    }
    if (blob_len < MS_CACHE_HEADER_SIZE) return MS_CACHE_ERR_LENGTH;

    if (blob[0] != (uint8_t)MS_CACHE_MAGIC_0 || blob[1] != (uint8_t)MS_CACHE_MAGIC_1 ||
        blob[2] != (uint8_t)MS_CACHE_MAGIC_2 || blob[3] != (uint8_t)MS_CACHE_MAGIC_3) {
        return MS_CACHE_ERR_MAGIC;
    }
    if (read_le32(blob + 4u) != MS_CACHE_VERSION) {
        return MS_CACHE_ERR_VERSION;
    }

    uint32_t payload_len = read_le32(blob + 8u);
    if (payload_len == 0u || payload_len > MS_CACHE_MAX_BYTES ||
        (size_t)payload_len != blob_len - MS_CACHE_HEADER_SIZE) {
        return MS_CACHE_ERR_LENGTH;
    }

    uint32_t expected_crc = read_le32(blob + 12u);
    uint32_t actual_crc = compute_blob_crc(blob, (size_t)payload_len);
    if (expected_crc != actual_crc) {
        return MS_CACHE_ERR_CRC;
    }

    const char *etag_src = (const char *)(blob + 16u);
    const void *nul = memchr(etag_src, '\0', (size_t)MS_ETAG_MAX);
    if (nul == NULL) return MS_CACHE_ERR_ARG;
    size_t etag_len = (size_t)((const char *)nul - etag_src);
    if (etag_len == 0u || etag_len >= etag_cap) return MS_CACHE_ERR_LENGTH;
    if ((size_t)payload_len > json_cap) return MS_CACHE_ERR_LENGTH;

    memcpy(etag_out, etag_src, etag_len);
    etag_out[etag_len] = '\0';
    memcpy(json_out, blob + MS_CACHE_HEADER_SIZE, (size_t)payload_len);
    if ((size_t)payload_len < json_cap) {
        json_out[payload_len] = '\0';
    }
    if (out_json_len != NULL) *out_json_len = (size_t)payload_len;
    return MS_CACHE_OK;
}

ms_cache_status_t ms_cache_save_port(const ms_cache_fs_port_t *fs, const char *path,
                                     const char *etag, const char *json, size_t json_len,
                                     uint8_t *scratch_buf, size_t scratch_cap)
{
    if (fs == NULL || fs->write_atomic == NULL || path == NULL || scratch_buf == NULL) {
        return MS_CACHE_ERR_ARG;
    }
    size_t blob_len = 0u;
    ms_cache_status_t st = ms_cache_encode(etag, json, json_len, scratch_buf, scratch_cap, &blob_len);
    if (st != MS_CACHE_OK) return st;
    if (fs->write_atomic(fs->ctx, path, scratch_buf, blob_len) != 0) {
        return MS_CACHE_ERR_IO;
    }
    return MS_CACHE_OK;
}

ms_cache_status_t ms_cache_load_port(const ms_cache_fs_port_t *fs, const char *path,
                                     char *etag_out, size_t etag_cap,
                                     char *json_out, size_t json_cap, size_t *out_json_len,
                                     uint8_t *scratch_buf, size_t scratch_cap)
{
    if (out_json_len != NULL) *out_json_len = 0u;
    if (fs == NULL || fs->read_all == NULL || path == NULL || scratch_buf == NULL) {
        return MS_CACHE_ERR_ARG;
    }
    size_t blob_len = 0u;
    if (fs->read_all(fs->ctx, path, scratch_buf, scratch_cap, &blob_len) != 0) {
        return MS_CACHE_ERR_IO;
    }
    return ms_cache_decode(scratch_buf, blob_len, etag_out, etag_cap, json_out, json_cap, out_json_len);
}

static int posix_write_atomic(void *ctx, const char *path, const uint8_t *data, size_t len)
{
    (void)ctx;
    if (path == NULL || data == NULL) return -1;
    char tmp_path[256];
    int n = snprintf(tmp_path, sizeof(tmp_path), "%s.tmp", path);
    if (n <= 0 || (size_t)n >= sizeof(tmp_path)) return -1;

    FILE *f = fopen(tmp_path, "wb");
    if (f == NULL) return -1;

    size_t written = fwrite(data, 1u, len, f);
    bool io_ok = (written == len) && (fflush(f) == 0) && (ferror(f) == 0);
#if !defined(ESP_PLATFORM) && (defined(__unix__) || defined(__APPLE__))
    if (io_ok) {
        int fd = fileno(f);
        if (fd < 0 || fsync(fd) != 0) io_ok = false;
    }
#endif
    if (fclose(f) != 0) io_ok = false;

    if (!io_ok) {
        (void)remove(tmp_path);
        return -1;
    }
    if (rename(tmp_path, path) != 0) {
        (void)remove(tmp_path);
        return -1;
    }
    return 0;
}

static int posix_read_all(void *ctx, const char *path, uint8_t *out, size_t cap, size_t *out_len)
{
    (void)ctx;
    if (path == NULL || out == NULL || out_len == NULL || cap == 0u) return -1;
    *out_len = 0u;
    FILE *f = fopen(path, "rb");
    if (f == NULL) return -1;

    size_t total = 0u;
    while (total < cap) {
        size_t chunk = fread(out + total, 1u, cap - total, f);
        total += chunk;
        if (chunk == 0u) break;
    }
    uint8_t extra = 0u;
    bool overflow = (total == cap) && (fread(&extra, 1u, 1u, f) == 1u);
    bool err = ferror(f) != 0;
    if (fclose(f) != 0 || err || overflow) return -1;
    *out_len = total;
    return 0;
}

static int posix_remove_file(void *ctx, const char *path)
{
    (void)ctx;
    if (path == NULL) return -1;
    return remove(path) == 0 ? 0 : -1;
}

void ms_cache_posix_fs_port(ms_cache_fs_port_t *out)
{
    if (out == NULL) return;
    out->write_atomic = posix_write_atomic;
    out->read_all = posix_read_all;
    out->remove_file = posix_remove_file;
    out->ctx = NULL;
}

static bool fs_port_load(void *ctx, char *etag_out, size_t etag_cap,
                         char *json_out, size_t json_cap, size_t *json_len)
{
    ms_cache_fs_ctx_t *c = (ms_cache_fs_ctx_t *)ctx;
    if (c == NULL) return false;
    return ms_cache_load_port(c->fs, c->path, etag_out, etag_cap, json_out, json_cap, json_len,
                              c->scratch, c->scratch_cap) == MS_CACHE_OK;
}

static bool fs_port_save(void *ctx, const char *etag, const char *json, size_t json_len)
{
    ms_cache_fs_ctx_t *c = (ms_cache_fs_ctx_t *)ctx;
    if (c == NULL) return false;
    return ms_cache_save_port(c->fs, c->path, etag, json, json_len,
                              c->scratch, c->scratch_cap) == MS_CACHE_OK;
}

bool ms_cache_port_init(ms_cache_fs_ctx_t *ctx, const ms_cache_fs_port_t *fs,
                        const char *path, uint8_t *scratch, size_t scratch_cap,
                        ms_cache_port_t *out_port)
{
    if (ctx == NULL || fs == NULL || path == NULL || scratch == NULL || out_port == NULL) {
        return false;
    }
    if (scratch_cap < MS_CACHE_SCRATCH_BYTES) return false;
    ctx->fs = fs;
    ctx->path = path;
    ctx->scratch = scratch;
    ctx->scratch_cap = scratch_cap;
    out_port->load = fs_port_load;
    out_port->save = fs_port_save;
    out_port->ctx = ctx;
    return true;
}

#if defined(ESP_PLATFORM) && defined(CONFIG_MS_OFFLINE_CACHE_LITTLEFS) && CONFIG_MS_OFFLINE_CACHE_LITTLEFS
esp_err_t ms_cache_littlefs_mount(const char *base_path, const char *partition_label)
{
    if (base_path == NULL || partition_label == NULL) return ESP_ERR_INVALID_ARG;
    esp_vfs_littlefs_conf_t conf = {
        .base_path = base_path,
        .partition_label = partition_label,
        .format_if_mount_failed = true,
        .dont_mount = false,
    };
    return esp_vfs_littlefs_register(&conf);
}

esp_err_t ms_cache_littlefs_unmount(const char *partition_label)
{
    if (partition_label == NULL) return ESP_ERR_INVALID_ARG;
    return esp_vfs_littlefs_unregister(partition_label);
}
#endif
