#include "ff_micro_surface.h"
#include "ff_micro_surface_internal.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

const char *ms_verb_name(uint8_t verb_bit)
{
    switch (verb_bit) {
    case MS_VERB_REFRESH: return "refresh";
    case MS_VERB_DONE:    return "done";
    case MS_VERB_SNOOZE:  return "snooze";
    case MS_VERB_ACK:     return "ack";
    case MS_VERB_VIEW:    return "view";
    default:              return NULL;
    }
}

uint8_t ms_verb_from_name(const char *name)
{
    if (name == NULL) return 0u;
    if (strcmp(name, "refresh") == 0) return MS_VERB_REFRESH;
    if (strcmp(name, "done") == 0) return MS_VERB_DONE;
    if (strcmp(name, "snooze") == 0) return MS_VERB_SNOOZE;
    if (strcmp(name, "ack") == 0) return MS_VERB_ACK;
    if (strcmp(name, "view") == 0) return MS_VERB_VIEW;
    return 0u;
}

static bool parse_verbs_array(ms_cur_t *c, uint8_t *out_mask)
{
    if (ms_cur_peek(c) != '[') {
        c->err = MS_PARSE_ERR_SCHEMA;
        return false;
    }
    c->p++;
    ms_skip_ws(c);
    *out_mask = 0u;
    if (ms_cur_peek(c) == ']') {
        c->p++;
        return true;
    }
    for (;;) {
        ms_skip_ws(c);
        char verb_buf[16];
        bool trunc = false;
        if (!ms_parse_string(c, verb_buf, sizeof(verb_buf), &trunc)) return false;
        if (trunc) {
            c->err = MS_PARSE_ERR_TRUNCATED_ID;
            return false;
        }
        uint8_t bit = ms_verb_from_name(verb_buf);
        if (bit == 0u) {
            c->err = MS_PARSE_ERR_SCHEMA;
            return false;
        }
        *out_mask = (uint8_t)(*out_mask | bit);
        ms_skip_ws(c);
        if (ms_cur_peek(c) == ',') {
            c->p++;
            continue;
        }
        if (ms_cur_peek(c) == ']') {
            c->p++;
            return true;
        }
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
}

static bool parse_spark_array(ms_cur_t *c, ms_block_t *blk)
{
    if (ms_cur_peek(c) != '[') {
        c->err = MS_PARSE_ERR_SCHEMA;
        return false;
    }
    c->p++;
    ms_skip_ws(c);
    blk->spark_len = 0u;
    if (ms_cur_peek(c) == ']') {
        c->p++;
        return true;
    }
    for (;;) {
        ms_skip_ws(c);
        int32_t sample = 0;
        if (!ms_parse_spark_i32(c, &sample)) return false;
        if (blk->spark_len < MS_MAX_SPARK) {
            blk->spark[blk->spark_len++] = sample;
        }
        ms_skip_ws(c);
        if (ms_cur_peek(c) == ',') {
            c->p++;
            continue;
        }
        if (ms_cur_peek(c) == ']') {
            c->p++;
            return true;
        }
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
}

static bool validate_token_str(const char *s, bool forbid_quote, ms_parse_status_t *err_out)
{
    if (s == NULL || s[0] == '\0') {
        *err_out = MS_PARSE_ERR_TRUNCATED_ID;
        return false;
    }
    for (size_t i = 0u; s[i] != '\0'; i++) {
        uint8_t ch = (uint8_t)s[i];
        if (ch < 0x20u || ch == 0x7Fu) {
            *err_out = MS_PARSE_ERR_CONTROL_ESCAPE;
            return false;
        }
        if (ch == 0x20u || ch > 0x7Eu || (forbid_quote && ch == (uint8_t)'"')) {
            *err_out = MS_PARSE_ERR_SCHEMA;
            return false;
        }
    }
    return true;
}

static bool mark_seen_key(uint16_t *mask, unsigned bit, ms_cur_t *c)
{
    uint16_t flag = (uint16_t)(1u << bit);
    if ((*mask & flag) != 0u) {
        c->err = MS_PARSE_ERR_SCHEMA;
        return false;
    }
    *mask |= flag;
    return true;
}

static bool parse_block_into(ms_cur_t *c, ms_surface_t *out)
{
    if (ms_cur_peek(c) != '{') {
        c->err = MS_PARSE_ERR_SCHEMA;
        return false;
    }
    if (out->block_count >= MS_MAX_BLOCKS) {
        return ms_skip_value(c, 2);
    }
    c->p++;
    ms_skip_ws(c);
    if (ms_cur_peek(c) == '}') {
        c->err = MS_PARSE_ERR_SCHEMA;
        return false;
    }

    ms_block_t *blk = &out->blocks[out->block_count];
    memset(blk, 0, sizeof(*blk));
    uint16_t seen_mask = 0u;

    for (;;) {
        ms_skip_ws(c);
        char key[20];
        bool key_trunc = false;
        if (!ms_parse_string(c, key, sizeof(key), &key_trunc)) return false;
        ms_skip_ws(c);
        if (ms_cur_peek(c) != ':') {
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
        c->p++;
        ms_skip_ws(c);

        if (!key_trunc && strcmp(key, "kind") == 0) {
            if (!mark_seen_key(&seen_mask, 0u, c)) return false;
            char kind_buf[16];
            bool trunc = false;
            if (!ms_parse_string(c, kind_buf, sizeof(kind_buf), &trunc)) return false;
            if (trunc) {
                c->err = MS_PARSE_ERR_TRUNCATED_ID;
                return false;
            }
            if (strcmp(kind_buf, "row") == 0) blk->kind = MS_BLOCK_ROW;
            else if (strcmp(kind_buf, "metric") == 0) blk->kind = MS_BLOCK_METRIC;
            else if (strcmp(kind_buf, "card") == 0) blk->kind = MS_BLOCK_CARD;
            else {
                c->err = MS_PARSE_ERR_SCHEMA;
                return false;
            }
        } else if (!key_trunc && strcmp(key, "id") == 0) {
            if (!mark_seen_key(&seen_mask, 1u, c)) return false;
            bool trunc = false;
            if (!ms_parse_string(c, blk->id, sizeof(blk->id), &trunc)) return false;
            if (trunc || blk->id[0] == '\0') {
                c->err = MS_PARSE_ERR_TRUNCATED_ID;
                return false;
            }
            if (!validate_token_str(blk->id, false, &c->err)) return false;
        } else if (!key_trunc && strcmp(key, "label") == 0) {
            if (!mark_seen_key(&seen_mask, 2u, c)) return false;
            if (!ms_parse_string(c, blk->label, sizeof(blk->label), NULL)) return false;
        } else if (!key_trunc && strcmp(key, "value") == 0) {
            if (!mark_seen_key(&seen_mask, 3u, c)) return false;
            if (ms_cur_peek(c) == 'n') {
                if (!ms_match_literal(c, "null", 4u)) return false;
                blk->value[0] = '\0';
            } else if (!ms_parse_string(c, blk->value, sizeof(blk->value), NULL)) {
                return false;
            }
        } else if (!key_trunc && strcmp(key, "meta") == 0) {
            if (!mark_seen_key(&seen_mask, 4u, c)) return false;
            if (ms_cur_peek(c) == 'n') {
                if (!ms_match_literal(c, "null", 4u)) return false;
                blk->meta[0] = '\0';
            } else if (!ms_parse_string(c, blk->meta, sizeof(blk->meta), NULL)) {
                return false;
            }
        } else if (!key_trunc && strcmp(key, "checked") == 0) {
            if (!mark_seen_key(&seen_mask, 5u, c)) return false;
            if (!ms_parse_bool(c, &blk->checked)) return false;
        } else if (!key_trunc && strcmp(key, "verbs") == 0) {
            if (!mark_seen_key(&seen_mask, 6u, c)) return false;
            if (!parse_verbs_array(c, &blk->verbs_mask)) return false;
        } else if (!key_trunc && strcmp(key, "spark") == 0) {
            if (!mark_seen_key(&seen_mask, 7u, c)) return false;
            if (!parse_spark_array(c, blk)) return false;
        } else {
            if (!ms_skip_value(c, 3)) return false;
        }

        ms_skip_ws(c);
        if (ms_cur_peek(c) == ',') {
            c->p++;
            continue;
        }
        if (ms_cur_peek(c) == '}') {
            c->p++;
            if (blk->kind == MS_BLOCK_NONE || blk->id[0] == '\0' || blk->label[0] == '\0') {
                c->err = MS_PARSE_ERR_SCHEMA;
                return false;
            }
            if (blk->spark_len > 0u && blk->kind != MS_BLOCK_METRIC) {
                c->err = MS_PARSE_ERR_SCHEMA;
                return false;
            }
            out->block_count++;
            return true;
        }
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
}

static bool parse_blocks_array(ms_cur_t *c, ms_surface_t *out)
{
    if (ms_cur_peek(c) != '[') {
        c->err = MS_PARSE_ERR_SCHEMA;
        return false;
    }
    c->p++;
    ms_skip_ws(c);
    if (ms_cur_peek(c) == ']') {
        c->p++;
        return true;
    }
    for (;;) {
        ms_skip_ws(c);
        if (!parse_block_into(c, out)) return false;
        ms_skip_ws(c);
        if (ms_cur_peek(c) == ',') {
            c->p++;
            continue;
        }
        if (ms_cur_peek(c) == ']') {
            c->p++;
            return true;
        }
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
}

ms_parse_status_t ms_parse_surface_json(const char *json, size_t json_len, ms_surface_t *out)
{
    if (json == NULL || out == NULL || json_len == 0u) return MS_PARSE_ERR_ARG;

    memset(out, 0, sizeof(*out));
    out->refresh_s = MS_DEFAULT_REFRESH_S;

    ms_cur_t cur = {.p = json, .end = json + json_len, .err = MS_PARSE_OK};
    uint16_t seen_mask = 0u;
    bool has_v = false;
    bool has_gen = false;
    bool has_etag = false;
    bool has_blocks = false;

    ms_skip_ws(&cur);
    if (ms_cur_peek(&cur) != '{') {
        cur.err = MS_PARSE_ERR_SYNTAX;
        goto fail;
    }
    cur.p++;
    ms_skip_ws(&cur);
    if (ms_cur_peek(&cur) == '}') {
        cur.err = MS_PARSE_ERR_SCHEMA;
        goto fail;
    }

    for (;;) {
        ms_skip_ws(&cur);
        char key[20];
        bool key_trunc = false;
        if (!ms_parse_string(&cur, key, sizeof(key), &key_trunc)) goto fail;
        ms_skip_ws(&cur);
        if (ms_cur_peek(&cur) != ':') {
            cur.err = MS_PARSE_ERR_SYNTAX;
            goto fail;
        }
        cur.p++;
        ms_skip_ws(&cur);

        if (!key_trunc && strcmp(key, "v") == 0) {
            if (!mark_seen_key(&seen_mask, 0u, &cur)) goto fail;
            int64_t v = 0;
            if (!ms_parse_strict_i64(&cur, &v)) goto fail;
            if (v != MS_SCHEMA_VERSION) {
                cur.err = MS_PARSE_ERR_SCHEMA;
                goto fail;
            }
            out->v = (int)v;
            has_v = true;
        } else if (!key_trunc && strcmp(key, "gen") == 0) {
            if (!mark_seen_key(&seen_mask, 1u, &cur)) goto fail;
            int64_t gen = 0;
            if (!ms_parse_strict_i64(&cur, &gen)) goto fail;
            if (gen < 1) {
                cur.err = MS_PARSE_ERR_SCHEMA;
                goto fail;
            }
            out->gen = gen;
            has_gen = true;
        } else if (!key_trunc && strcmp(key, "etag") == 0) {
            if (!mark_seen_key(&seen_mask, 2u, &cur)) goto fail;
            bool trunc = false;
            if (!ms_parse_string(&cur, out->etag, sizeof(out->etag), &trunc)) goto fail;
            if (trunc || out->etag[0] == '\0') {
                cur.err = MS_PARSE_ERR_TRUNCATED_ID;
                goto fail;
            }
            if (!validate_token_str(out->etag, true, &cur.err)) goto fail;
            has_etag = true;
        } else if (!key_trunc && strcmp(key, "title") == 0) {
            if (!mark_seen_key(&seen_mask, 3u, &cur)) goto fail;
            if (!ms_parse_string(&cur, out->title, sizeof(out->title), NULL)) goto fail;
        } else if (!key_trunc && strcmp(key, "subtitle") == 0) {
            if (!mark_seen_key(&seen_mask, 4u, &cur)) goto fail;
            if (ms_cur_peek(&cur) == 'n') {
                if (!ms_match_literal(&cur, "null", 4u)) goto fail;
                out->subtitle[0] = '\0';
            } else if (!ms_parse_string(&cur, out->subtitle, sizeof(out->subtitle), NULL)) {
                goto fail;
            }
        } else if (!key_trunc && strcmp(key, "refresh_s") == 0) {
            if (!mark_seen_key(&seen_mask, 5u, &cur)) goto fail;
            int64_t r = 0;
            if (!ms_parse_strict_i64(&cur, &r)) goto fail;
            if (r < MS_MIN_REFRESH_S) r = MS_MIN_REFRESH_S;
            if (r > MS_MAX_REFRESH_S) r = MS_MAX_REFRESH_S;
            out->refresh_s = (int)r;
        } else if (!key_trunc && strcmp(key, "ui_readonly") == 0) {
            if (!mark_seen_key(&seen_mask, 6u, &cur)) goto fail;
            if (!ms_parse_bool(&cur, &out->ui_readonly)) goto fail;
        } else if (!key_trunc && strcmp(key, "blocks") == 0) {
            if (!mark_seen_key(&seen_mask, 7u, &cur)) goto fail;
            if (!parse_blocks_array(&cur, out)) goto fail;
            has_blocks = true;
        } else {
            if (!ms_skip_value(&cur, 1)) goto fail;
        }

        ms_skip_ws(&cur);
        if (ms_cur_peek(&cur) == ',') {
            cur.p++;
            continue;
        }
        if (ms_cur_peek(&cur) == '}') {
            cur.p++;
            break;
        }
        cur.err = MS_PARSE_ERR_SYNTAX;
        goto fail;
    }

    ms_skip_ws(&cur);
    if (!ms_cur_eof(&cur)) {
        cur.err = MS_PARSE_ERR_SYNTAX;
        goto fail;
    }
    if (!has_v || !has_gen || !has_etag || !has_blocks || out->title[0] == '\0') {
        cur.err = MS_PARSE_ERR_SCHEMA;
        goto fail;
    }
    return MS_PARSE_OK;

fail:
    memset(out, 0, sizeof(*out));
    return cur.err == MS_PARSE_OK ? MS_PARSE_ERR_SYNTAX : cur.err;
}

bool ms_surface_visual_equal(const ms_surface_t *a, const ms_surface_t *b)
{
    if (a == NULL || b == NULL) return false;
    if (a->v != b->v) return false;
    if (a->ui_readonly != b->ui_readonly) return false;
    if (a->block_count != b->block_count || a->block_count > MS_MAX_BLOCKS) return false;
    if (strcmp(a->title, b->title) != 0) return false;
    if (strcmp(a->subtitle, b->subtitle) != 0) return false;

    for (size_t i = 0u; i < a->block_count; i++) {
        const ms_block_t *ba = &a->blocks[i];
        const ms_block_t *bb = &b->blocks[i];
        if (ba->kind != bb->kind) return false;
        if (ba->checked != bb->checked) return false;
        if (ba->verbs_mask != bb->verbs_mask) return false;
        if (ba->spark_len != bb->spark_len || ba->spark_len > MS_MAX_SPARK) return false;
        if (strcmp(ba->id, bb->id) != 0) return false;
        if (strcmp(ba->label, bb->label) != 0) return false;
        if (strcmp(ba->value, bb->value) != 0) return false;
        if (strcmp(ba->meta, bb->meta) != 0) return false;
        for (uint8_t s = 0u; s < ba->spark_len; s++) {
            if (ba->spark[s] != bb->spark[s]) return false;
        }
    }
    return true;
}

static bool append_lit(char *out, size_t out_cap, size_t *pos, const char *lit)
{
    size_t n = strlen(lit);
    if (*pos + n >= out_cap) return false;
    memcpy(out + *pos, lit, n);
    *pos += n;
    out[*pos] = '\0';
    return true;
}

static bool append_json_safe_str(char *out, size_t out_cap, size_t *pos,
                                 const char *src, size_t max_chars)
{
    size_t len = 0u;
    for (size_t i = 0u; src[i] != '\0'; i++) {
        unsigned char ch = (unsigned char)src[i];
        if (ch < 0x20u || ch >= 0x7Fu) return false;
        len++;
        if (len > max_chars) return false;
        if (ch == '"' || ch == '\\') {
            if (*pos + 2u >= out_cap) return false;
            out[(*pos)++] = '\\';
            out[(*pos)++] = (char)ch;
        } else {
            if (*pos + 1u >= out_cap) return false;
            out[(*pos)++] = (char)ch;
        }
    }
    out[*pos] = '\0';
    return true;
}

static bool is_single_valid_verb(uint8_t verb)
{
    return verb == MS_VERB_REFRESH || verb == MS_VERB_DONE || verb == MS_VERB_SNOOZE ||
           verb == MS_VERB_ACK || verb == MS_VERB_VIEW;
}

bool ms_build_action_json(const ms_action_req_t *req, char *out, size_t out_cap, size_t *out_len)
{
    if (req == NULL || out == NULL || out_cap == 0u) return false;
    if (req->idem_key[0] == '\0' || req->gen < 1 || !is_single_valid_verb(req->verb)) return false;
    if (req->has_param_bool && req->has_param_int) return false;

    const char *verb_str = ms_verb_name(req->verb);
    if (verb_str == NULL) return false;
    if ((req->verb == MS_VERB_DONE || req->verb == MS_VERB_SNOOZE || req->verb == MS_VERB_ACK) &&
        req->target[0] == '\0') {
        return false;
    }

    if (memchr(req->idem_key, '\0', sizeof(req->idem_key)) == NULL) return false;
    if (memchr(req->target, '\0', sizeof(req->target)) == NULL) return false;

    size_t pos = 0u;
    out[0] = '\0';
    if (!append_lit(out, out_cap, &pos, "{\"idem_key\":\"")) return false;
    if (!append_json_safe_str(out, out_cap, &pos, req->idem_key, MS_IDEM_MAX - 1u)) return false;

    char gen_buf[40];
    int gn = snprintf(gen_buf, sizeof(gen_buf), "\",\"gen\":%lld,\"verb\":\"", (long long)req->gen);
    if (gn < 0 || (size_t)gn >= sizeof(gen_buf)) return false;
    if (!append_lit(out, out_cap, &pos, gen_buf)) return false;
    if (!append_lit(out, out_cap, &pos, verb_str)) return false;
    if (!append_lit(out, out_cap, &pos, "\",\"target\":\"")) return false;
    if (!append_json_safe_str(out, out_cap, &pos, req->target, MS_ID_MAX - 1u)) return false;
    if (!append_lit(out, out_cap, &pos, "\"")) return false;

    if (req->has_param_bool || req->has_param_int) {
        if (req->param_key == NULL || req->param_key[0] == '\0') return false;
        if (!append_lit(out, out_cap, &pos, ",\"params\":{\"")) return false;
        if (!append_json_safe_str(out, out_cap, &pos, req->param_key, 32u)) return false;
        if (!append_lit(out, out_cap, &pos, "\":")) return false;
        if (req->has_param_bool) {
            if (!append_lit(out, out_cap, &pos, req->param_bool ? "true" : "false")) return false;
        } else {
            char int_buf[24];
            int in = snprintf(int_buf, sizeof(int_buf), "%ld", (long)req->param_int);
            if (in < 0 || (size_t)in >= sizeof(int_buf)) return false;
            if (!append_lit(out, out_cap, &pos, int_buf)) return false;
        }
        if (!append_lit(out, out_cap, &pos, "}")) return false;
    }

    if (!append_lit(out, out_cap, &pos, "}")) return false;
    if (out_len != NULL) *out_len = pos;
    return true;
}
