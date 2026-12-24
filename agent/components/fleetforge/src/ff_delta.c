/*
 * ff_delta.c — deterministic, overflow-safe `ffdelta-v1` patch decoder (`V3-2`).
 */

#include "ff_delta.h"

#include <string.h>

#define FF_DELTA_OP_END 0x00U
#define FF_DELTA_OP_COPY 0x01U
#define FF_DELTA_OP_INSERT 0x02U

static const uint8_t k_delta_magic[8] = {'F', 'F', 'D', 'L', 'T', 'A', '0', '1'};

static uint32_t read_be_u32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static int ct_memeq32(const uint8_t a[FF_DELTA_SHA256_BYTES],
                      const uint8_t b[FF_DELTA_SHA256_BYTES])
{
    uint8_t diff = 0U;
    for (size_t i = 0; i < FF_DELTA_SHA256_BYTES; ++i) {
        diff |= (uint8_t)(a[i] ^ b[i]);
    }
    return diff == 0U;
}

ff_delta_err_t ff_delta_parse_header(const uint8_t *patch,
                                     size_t patch_len,
                                     ff_delta_header_t *out_hdr)
{
    if (patch == NULL || out_hdr == NULL) {
        return FF_DELTA_ERR_ARGS;
    }
    if (patch_len < FF_DELTA_HEADER_BYTES + 1U) {
        return FF_DELTA_ERR_HEADER;
    }
    if (memcmp(patch, k_delta_magic, sizeof(k_delta_magic)) != 0) {
        return FF_DELTA_ERR_HEADER;
    }
    memcpy(out_hdr->from_sha256, patch + 8U, FF_DELTA_SHA256_BYTES);
    memcpy(out_hdr->to_sha256, patch + 40U, FF_DELTA_SHA256_BYTES);
    out_hdr->target_size = read_be_u32(patch + 72U);
    if (out_hdr->target_size == 0U || out_hdr->target_size > FF_DELTA_MAX_TARGET_BYTES) {
        return FF_DELTA_ERR_HEADER;
    }
    return FF_DELTA_OK;
}

ff_delta_err_t ff_delta_apply_in_memory(const uint8_t *base,
                                        size_t base_len,
                                        const uint8_t base_sha256[FF_DELTA_SHA256_BYTES],
                                        const uint8_t *patch,
                                        size_t patch_len,
                                        uint8_t *out_buf,
                                        size_t out_cap,
                                        size_t *out_written)
{
    if (base == NULL || base_sha256 == NULL || patch == NULL || out_buf == NULL ||
        out_written == NULL) {
        return FF_DELTA_ERR_ARGS;
    }
    *out_written = 0U;

    ff_delta_header_t hdr;
    ff_delta_err_t err = ff_delta_parse_header(patch, patch_len, &hdr);
    if (err != FF_DELTA_OK) {
        return err;
    }
    if (!ct_memeq32(base_sha256, hdr.from_sha256)) {
        return FF_DELTA_ERR_BASE_HASH;
    }
    if ((size_t)hdr.target_size > out_cap) {
        return FF_DELTA_ERR_BOUNDS;
    }

    size_t pos = FF_DELTA_HEADER_BYTES;
    size_t written = 0U;
    int saw_end = 0;

    while (pos < patch_len) {
        uint8_t op = patch[pos++];
        if (op == FF_DELTA_OP_END) {
            saw_end = 1;
            break;
        }
        if (op == FF_DELTA_OP_COPY) {
            if (patch_len - pos < 8U) {
                return FF_DELTA_ERR_TRUNCATED;
            }
            uint32_t src_off = read_be_u32(patch + pos);
            uint32_t len = read_be_u32(patch + pos + 4U);
            pos += 8U;
            if (len == 0U || (size_t)src_off > base_len || (size_t)len > base_len - (size_t)src_off) {
                return FF_DELTA_ERR_BOUNDS;
            }
            if ((size_t)len > (size_t)hdr.target_size - written) {
                return FF_DELTA_ERR_BOUNDS;
            }
            memcpy(out_buf + written, base + src_off, (size_t)len);
            written += (size_t)len;
        } else if (op == FF_DELTA_OP_INSERT) {
            if (patch_len - pos < 4U) {
                return FF_DELTA_ERR_TRUNCATED;
            }
            uint32_t len = read_be_u32(patch + pos);
            pos += 4U;
            if (len == 0U || (size_t)len > patch_len - pos) {
                return FF_DELTA_ERR_TRUNCATED;
            }
            if ((size_t)len > (size_t)hdr.target_size - written) {
                return FF_DELTA_ERR_BOUNDS;
            }
            memcpy(out_buf + written, patch + pos, (size_t)len);
            pos += (size_t)len;
            written += (size_t)len;
        } else {
            return FF_DELTA_ERR_OPCODE;
        }
    }

    if (!saw_end || pos != patch_len) {
        return FF_DELTA_ERR_TRUNCATED;
    }
    if (written != (size_t)hdr.target_size) {
        return FF_DELTA_ERR_SIZE_MISMATCH;
    }
    *out_written = written;
    return FF_DELTA_OK;
}

static ff_delta_err_t stream_fail(ff_delta_stream_t *st, ff_delta_err_t err)
{
    st->state = FF_DELTA_STATE_ERROR;
    st->err = err;
    return err;
}

static ff_delta_err_t parse_header_exact(const uint8_t hdr_bytes[FF_DELTA_HEADER_BYTES],
                                         ff_delta_header_t *out_hdr)
{
    if (memcmp(hdr_bytes, k_delta_magic, sizeof(k_delta_magic)) != 0) {
        return FF_DELTA_ERR_HEADER;
    }
    memcpy(out_hdr->from_sha256, hdr_bytes + 8U, FF_DELTA_SHA256_BYTES);
    memcpy(out_hdr->to_sha256, hdr_bytes + 40U, FF_DELTA_SHA256_BYTES);
    out_hdr->target_size = read_be_u32(hdr_bytes + 72U);
    if (out_hdr->target_size == 0U || out_hdr->target_size > FF_DELTA_MAX_TARGET_BYTES) {
        return FF_DELTA_ERR_HEADER;
    }
    return FF_DELTA_OK;
}

ff_delta_err_t ff_delta_stream_init(ff_delta_stream_t *st,
                                    size_t base_len,
                                    const uint8_t base_sha256[FF_DELTA_SHA256_BYTES],
                                    const uint8_t *expected_to_sha256,
                                    ff_delta_read_base_fn_t read_base,
                                    ff_delta_write_out_fn_t write_out,
                                    uint8_t *scratch,
                                    size_t scratch_len,
                                    void *ctx)
{
    if (st == NULL || base_sha256 == NULL || read_base == NULL || write_out == NULL ||
        scratch == NULL || scratch_len == 0U) {
        return FF_DELTA_ERR_ARGS;
    }
    memset(st, 0, sizeof(*st));
    st->state = FF_DELTA_STATE_HEADER;
    st->err = FF_DELTA_OK;
    memcpy(st->expected_base_sha256, base_sha256, FF_DELTA_SHA256_BYTES);
    if (expected_to_sha256 != NULL) {
        memcpy(st->expected_to_sha256, expected_to_sha256, FF_DELTA_SHA256_BYTES);
        st->check_to_sha256 = 1;
    }
    st->base_len = base_len;
    st->read_base = read_base;
    st->write_out = write_out;
    st->scratch = scratch;
    st->scratch_len = scratch_len;
    st->ctx = ctx;
    return FF_DELTA_OK;
}

static ff_delta_err_t stream_exec_copy(ff_delta_stream_t *st, uint32_t src_off, uint32_t len)
{
    if (len == 0U || (size_t)src_off > st->base_len ||
        (size_t)len > st->base_len - (size_t)src_off) {
        return stream_fail(st, FF_DELTA_ERR_BOUNDS);
    }
    if ((size_t)len > (size_t)st->hdr.target_size - st->written) {
        return stream_fail(st, FF_DELTA_ERR_BOUNDS);
    }
    size_t rem = (size_t)len;
    size_t cur_off = (size_t)src_off;
    while (rem > 0U) {
        size_t step = rem < st->scratch_len ? rem : st->scratch_len;
        if (st->read_base(cur_off, st->scratch, step, st->ctx) != 0) {
            return stream_fail(st, FF_DELTA_ERR_IO);
        }
        if (st->write_out(st->written, st->scratch, step, st->ctx) != 0) {
            return stream_fail(st, FF_DELTA_ERR_IO);
        }
        cur_off += step;
        st->written += step;
        rem -= step;
    }
    return FF_DELTA_OK;
}

ff_delta_err_t ff_delta_stream_feed(ff_delta_stream_t *st,
                                    const uint8_t *chunk,
                                    size_t chunk_len)
{
    if (st == NULL || (chunk == NULL && chunk_len > 0U)) {
        return FF_DELTA_ERR_ARGS;
    }
    if (st->state == FF_DELTA_STATE_ERROR) {
        return st->err;
    }

    size_t pos = 0U;
    while (pos < chunk_len) {
        switch (st->state) {
        case FF_DELTA_STATE_HEADER: {
            size_t need = FF_DELTA_HEADER_BYTES - st->hdr_pos;
            size_t avail = chunk_len - pos;
            size_t take = avail < need ? avail : need;
            memcpy(st->hdr_buf + st->hdr_pos, chunk + pos, take);
            st->hdr_pos += take;
            pos += take;
            if (st->hdr_pos == FF_DELTA_HEADER_BYTES) {
                ff_delta_err_t err = parse_header_exact(st->hdr_buf, &st->hdr);
                if (err != FF_DELTA_OK) {
                    return stream_fail(st, err);
                }
                if (!ct_memeq32(st->expected_base_sha256, st->hdr.from_sha256)) {
                    return stream_fail(st, FF_DELTA_ERR_BASE_HASH);
                }
                if (st->check_to_sha256 &&
                    !ct_memeq32(st->expected_to_sha256, st->hdr.to_sha256)) {
                    return stream_fail(st, FF_DELTA_ERR_TO_HASH);
                }
                st->state = FF_DELTA_STATE_OP;
            }
            break;
        }
        case FF_DELTA_STATE_OP: {
            uint8_t op = chunk[pos++];
            if (op == FF_DELTA_OP_END) {
                st->state = FF_DELTA_STATE_END;
            } else if (op == FF_DELTA_OP_COPY) {
                st->arg_pos = 0U;
                st->state = FF_DELTA_STATE_COPY_ARGS;
            } else if (op == FF_DELTA_OP_INSERT) {
                st->arg_pos = 0U;
                st->state = FF_DELTA_STATE_INSERT_LEN;
            } else {
                return stream_fail(st, FF_DELTA_ERR_OPCODE);
            }
            break;
        }
        case FF_DELTA_STATE_COPY_ARGS: {
            size_t need = 8U - st->arg_pos;
            size_t avail = chunk_len - pos;
            size_t take = avail < need ? avail : need;
            memcpy(st->arg_buf + st->arg_pos, chunk + pos, take);
            st->arg_pos += take;
            pos += take;
            if (st->arg_pos == 8U) {
                uint32_t src_off = read_be_u32(st->arg_buf);
                uint32_t len = read_be_u32(st->arg_buf + 4U);
                ff_delta_err_t err = stream_exec_copy(st, src_off, len);
                if (err != FF_DELTA_OK) {
                    return err;
                }
                st->state = FF_DELTA_STATE_OP;
            }
            break;
        }
        case FF_DELTA_STATE_INSERT_LEN: {
            size_t need = 4U - st->arg_pos;
            size_t avail = chunk_len - pos;
            size_t take = avail < need ? avail : need;
            memcpy(st->arg_buf + st->arg_pos, chunk + pos, take);
            st->arg_pos += take;
            pos += take;
            if (st->arg_pos == 4U) {
                uint32_t len = read_be_u32(st->arg_buf);
                if (len == 0U) {
                    return stream_fail(st, FF_DELTA_ERR_TRUNCATED);
                }
                if ((size_t)len > (size_t)st->hdr.target_size - st->written) {
                    return stream_fail(st, FF_DELTA_ERR_BOUNDS);
                }
                st->insert_rem = (size_t)len;
                st->state = FF_DELTA_STATE_INSERT_DATA;
            }
            break;
        }
        case FF_DELTA_STATE_INSERT_DATA: {
            size_t avail = chunk_len - pos;
            size_t take = avail < st->insert_rem ? avail : st->insert_rem;
            if (st->write_out(st->written, chunk + pos, take, st->ctx) != 0) {
                return stream_fail(st, FF_DELTA_ERR_IO);
            }
            st->written += take;
            pos += take;
            st->insert_rem -= take;
            if (st->insert_rem == 0U) {
                st->state = FF_DELTA_STATE_OP;
            }
            break;
        }
        case FF_DELTA_STATE_END:
            return stream_fail(st, FF_DELTA_ERR_TRUNCATED);
        case FF_DELTA_STATE_ERROR:
        default:
            return st->err;
        }
    }
    return FF_DELTA_OK;
}

ff_delta_err_t ff_delta_stream_finish(ff_delta_stream_t *st, size_t *out_written)
{
    if (st == NULL || out_written == NULL) {
        return FF_DELTA_ERR_ARGS;
    }
    *out_written = 0U;
    if (st->state == FF_DELTA_STATE_ERROR) {
        return st->err;
    }
    if (st->state == FF_DELTA_STATE_HEADER) {
        return stream_fail(st, FF_DELTA_ERR_HEADER);
    }
    if (st->state != FF_DELTA_STATE_END) {
        return stream_fail(st, FF_DELTA_ERR_TRUNCATED);
    }
    if (st->written != (size_t)st->hdr.target_size) {
        return stream_fail(st, FF_DELTA_ERR_SIZE_MISMATCH);
    }
    *out_written = st->written;
    return FF_DELTA_OK;
}
