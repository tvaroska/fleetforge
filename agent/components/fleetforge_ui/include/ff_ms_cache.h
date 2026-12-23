/* Pure C11 zero-allocation offline snapshot cache for MicroSurface v1 (UI-6). */
#ifndef FF_MS_CACHE_H
#define FF_MS_CACHE_H

#include "ff_micro_surface.h"

#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#endif

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define MS_CACHE_MAGIC_0 'M'
#define MS_CACHE_MAGIC_1 'S'
#define MS_CACHE_MAGIC_2 'S'
#define MS_CACHE_MAGIC_3 'C'
#define MS_CACHE_VERSION 1u
#define MS_CACHE_MAX_BYTES 16384u
#define MS_CACHE_HEADER_SIZE (16u + (size_t)MS_ETAG_MAX)
#define MS_CACHE_SCRATCH_BYTES (MS_CACHE_HEADER_SIZE + MS_CACHE_MAX_BYTES)
#define MS_CACHE_DEFAULT_PATH "/littlefs/surface.snap"

typedef enum {
    MS_CACHE_OK = 0,
    MS_CACHE_ERR_ARG = 1,
    MS_CACHE_ERR_IO = 2,
    MS_CACHE_ERR_MAGIC = 3,
    MS_CACHE_ERR_VERSION = 4,
    MS_CACHE_ERR_LENGTH = 5,
    MS_CACHE_ERR_CRC = 6,
} ms_cache_status_t;

/* Filesystem Port for atomic temp+rename persistence without heap allocation. */
typedef struct {
    int (*write_atomic)(void *ctx, const char *path, const uint8_t *data, size_t len);
    int (*read_all)(void *ctx, const char *path, uint8_t *out, size_t cap, size_t *out_len);
    int (*remove_file)(void *ctx, const char *path);
    void *ctx;
} ms_cache_fs_port_t;

/* High-level cache Port consumed by ms_wake_cycle(). */
typedef struct {
    bool (*load)(void *ctx, char *etag_out, size_t etag_cap,
                 char *json_out, size_t json_cap, size_t *json_len);
    bool (*save)(void *ctx, const char *etag, const char *json, size_t json_len);
    void *ctx;
} ms_cache_port_t;

typedef struct {
    const ms_cache_fs_port_t *fs;
    const char *path;
    uint8_t *scratch;
    size_t scratch_cap;
} ms_cache_fs_ctx_t;

uint32_t ms_crc32(const uint8_t *data, size_t len);

ms_cache_status_t ms_cache_encode(const char *etag, const char *json, size_t json_len,
                                  uint8_t *blob_out, size_t blob_cap, size_t *out_blob_len);

ms_cache_status_t ms_cache_decode(const uint8_t *blob, size_t blob_len,
                                  char *etag_out, size_t etag_cap,
                                  char *json_out, size_t json_cap, size_t *out_json_len);

ms_cache_status_t ms_cache_save_port(const ms_cache_fs_port_t *fs, const char *path,
                                     const char *etag, const char *json, size_t json_len,
                                     uint8_t *scratch_buf, size_t scratch_cap);

ms_cache_status_t ms_cache_load_port(const ms_cache_fs_port_t *fs, const char *path,
                                     char *etag_out, size_t etag_cap,
                                     char *json_out, size_t json_cap, size_t *out_json_len,
                                     uint8_t *scratch_buf, size_t scratch_cap);

void ms_cache_posix_fs_port(ms_cache_fs_port_t *out);

bool ms_cache_port_init(ms_cache_fs_ctx_t *ctx, const ms_cache_fs_port_t *fs,
                        const char *path, uint8_t *scratch, size_t scratch_cap,
                        ms_cache_port_t *out_port);

#if defined(ESP_PLATFORM) && defined(CONFIG_MS_OFFLINE_CACHE_LITTLEFS) && CONFIG_MS_OFFLINE_CACHE_LITTLEFS
#include "esp_err.h"
esp_err_t ms_cache_littlefs_mount(const char *base_path, const char *partition_label);
esp_err_t ms_cache_littlefs_unmount(const char *partition_label);
#endif

#ifdef __cplusplus
}
#endif

#endif /* FF_MS_CACHE_H */
