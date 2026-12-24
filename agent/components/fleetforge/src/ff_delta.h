/*
 * ff_delta.h — private `ffdelta-v1` binary delta OTA patch decoder & verifier (`V3-2`).
 *
 * Reconstructs the inactive OTA slot by copying unchanged spans from the active base slot
 * (`OP_COPY 0x01`) and splicing new literal spans (`OP_INSERT 0x02`), with strict bounds
 * checks so a corrupt or malicious patch can never read past `base_len`, write past
 * `out_cap`, or leave a truncated image. Caller verifies SHA-256 (`from_sha256` before
 * apply and `to_sha256` + ECDSA P-256 signature on the inactive slot BEFORE switching
 * `otadata`).
 */

#ifndef FF_DELTA_H
#define FF_DELTA_H

#include <stddef.h>
#include <stdint.h>

#define FF_DELTA_HEADER_BYTES 76U
#define FF_DELTA_SHA256_BYTES 32U
#define FF_DELTA_MAX_TARGET_BYTES (16U * 1024U * 1024U)

typedef enum {
    FF_DELTA_OK = 0,
    FF_DELTA_ERR_ARGS = -1,
    FF_DELTA_ERR_HEADER = -2,
    FF_DELTA_ERR_BASE_HASH = -3,
    FF_DELTA_ERR_BOUNDS = -4,
    FF_DELTA_ERR_OPCODE = -5,
    FF_DELTA_ERR_TRUNCATED = -6,
    FF_DELTA_ERR_SIZE_MISMATCH = -7,
    FF_DELTA_ERR_TO_HASH = -8,
    FF_DELTA_ERR_IO = -9,
} ff_delta_err_t;

typedef struct {
    uint8_t from_sha256[FF_DELTA_SHA256_BYTES];
    uint8_t to_sha256[FF_DELTA_SHA256_BYTES];
    uint32_t target_size;
} ff_delta_header_t;

typedef int (*ff_delta_read_base_fn_t)(size_t offset, uint8_t *dst, size_t len, void *ctx);
typedef int (*ff_delta_write_out_fn_t)(size_t offset, const uint8_t *src, size_t len, void *ctx);

typedef enum {
    FF_DELTA_STATE_HEADER = 0,
    FF_DELTA_STATE_OP,
    FF_DELTA_STATE_COPY_ARGS,
    FF_DELTA_STATE_INSERT_LEN,
    FF_DELTA_STATE_INSERT_DATA,
    FF_DELTA_STATE_END,
    FF_DELTA_STATE_ERROR,
} ff_delta_state_t;

typedef struct {
    ff_delta_state_t state;
    ff_delta_err_t err;
    ff_delta_header_t hdr;
    uint8_t expected_base_sha256[FF_DELTA_SHA256_BYTES];
    uint8_t expected_to_sha256[FF_DELTA_SHA256_BYTES];
    int check_to_sha256;
    size_t base_len;
    size_t written;
    ff_delta_read_base_fn_t read_base;
    ff_delta_write_out_fn_t write_out;
    uint8_t *scratch;
    size_t scratch_len;
    void *ctx;
    uint8_t hdr_buf[FF_DELTA_HEADER_BYTES];
    size_t hdr_pos;
    uint8_t arg_buf[8];
    size_t arg_pos;
    size_t insert_rem;
} ff_delta_stream_t;

ff_delta_err_t ff_delta_parse_header(const uint8_t *patch,
                                     size_t patch_len,
                                     ff_delta_header_t *out_hdr);

ff_delta_err_t ff_delta_apply_in_memory(const uint8_t *base,
                                        size_t base_len,
                                        const uint8_t base_sha256[FF_DELTA_SHA256_BYTES],
                                        const uint8_t *patch,
                                        size_t patch_len,
                                        uint8_t *out_buf,
                                        size_t out_cap,
                                        size_t *out_written);

ff_delta_err_t ff_delta_stream_init(ff_delta_stream_t *st,
                                    size_t base_len,
                                    const uint8_t base_sha256[FF_DELTA_SHA256_BYTES],
                                    const uint8_t *expected_to_sha256,
                                    ff_delta_read_base_fn_t read_base,
                                    ff_delta_write_out_fn_t write_out,
                                    uint8_t *scratch,
                                    size_t scratch_len,
                                    void *ctx);

ff_delta_err_t ff_delta_stream_feed(ff_delta_stream_t *st,
                                    const uint8_t *chunk,
                                    size_t chunk_len);

ff_delta_err_t ff_delta_stream_finish(ff_delta_stream_t *st, size_t *out_written);

#endif /* FF_DELTA_H */
