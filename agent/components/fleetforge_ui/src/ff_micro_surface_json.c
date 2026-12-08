#include "ff_micro_surface_internal.h"

#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

typedef struct {
    char *dst;
    size_t cap;
    size_t len;
    bool truncated;
} ms_str_out_t;

typedef struct {
    bool neg;
    uint64_t mantissa;
    int exp10;
    bool has_frac_or_exp;
    bool sticky_nonzero;
} ms_num_parts_t;

bool ms_cur_eof(const ms_cur_t *c)
{
    return c->p >= c->end;
}

char ms_cur_peek(const ms_cur_t *c)
{
    return ms_cur_eof(c) ? '\0' : *c->p;
}

static bool is_digit_char(char ch)
{
    return ch >= '0' && ch <= '9';
}

void ms_skip_ws(ms_cur_t *c)
{
    while (!ms_cur_eof(c)) {
        char ch = *c->p;
        if (ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r') {
            c->p++;
        } else {
            break;
        }
    }
}

static int hex_nibble(char ch)
{
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return 10 + (ch - 'a');
    if (ch >= 'A' && ch <= 'F') return 10 + (ch - 'A');
    return -1;
}

static bool parse_hex4(ms_cur_t *c, uint32_t *out)
{
    if ((size_t)(c->end - c->p) < 4u) {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    uint32_t val = 0u;
    for (size_t i = 0u; i < 4u; i++) {
        int nib = hex_nibble(c->p[i]);
        if (nib < 0) {
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
        val = (val << 4) | (uint32_t)nib;
    }
    c->p += 4;
    *out = val;
    return true;
}

/* Stop appending on the first codepoint that does not fit so UTF-8 sequences never split. */
static void emit_bytes(ms_str_out_t *o, const uint8_t *bytes, size_t n)
{
    if (o->dst == NULL || o->cap == 0u || o->truncated) return;
    if (o->len + n >= o->cap) {
        o->truncated = true;
        return;
    }
    for (size_t i = 0u; i < n; i++) {
        o->dst[o->len++] = (char)bytes[i];
    }
}

static bool decode_utf8_seq(ms_cur_t *c, size_t *out_len)
{
    uint8_t b0 = (uint8_t)*c->p;
    if (b0 < 0x80u) {
        *out_len = 1u;
        return true;
    }
    size_t seq = 0u;
    uint32_t cp = 0u;
    uint32_t min_cp = 0u;
    if ((b0 & 0xE0u) == 0xC0u) {
        seq = 2u;
        cp = (uint32_t)(b0 & 0x1Fu);
        min_cp = 0x80u;
    } else if ((b0 & 0xF0u) == 0xE0u) {
        seq = 3u;
        cp = (uint32_t)(b0 & 0x0Fu);
        min_cp = 0x800u;
    } else if ((b0 & 0xF8u) == 0xF0u && b0 <= 0xF4u) {
        seq = 4u;
        cp = (uint32_t)(b0 & 0x07u);
        min_cp = 0x10000u;
    } else {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    if ((size_t)(c->end - c->p) < seq) {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    for (size_t i = 1u; i < seq; i++) {
        uint8_t bx = (uint8_t)c->p[i];
        if ((bx & 0xC0u) != 0x80u) {
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
        cp = (cp << 6) | (uint32_t)(bx & 0x3Fu);
    }
    if (cp < min_cp || cp > 0x10FFFFu || (cp >= 0xD800u && cp <= 0xDFFFu)) {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    *out_len = seq;
    return true;
}

bool ms_parse_string(ms_cur_t *c, char *dst, size_t dst_cap, bool *was_truncated)
{
    if (ms_cur_peek(c) != '"') {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    c->p++;

    ms_str_out_t o = {.dst = dst, .cap = dst_cap, .len = 0u, .truncated = false};
    if (dst != NULL && dst_cap > 0u) dst[0] = '\0';

    while (!ms_cur_eof(c) && *c->p != '"') {
        uint8_t ch = (uint8_t)*c->p;
        if (ch < 0x20u || ch == 0x7Fu) {
            c->err = MS_PARSE_ERR_CONTROL_ESCAPE;
            return false;
        }

        if (ch != (uint8_t)'\\') {
            size_t seq = 1u;
            if (!decode_utf8_seq(c, &seq)) return false;
            emit_bytes(&o, (const uint8_t *)c->p, seq);
            c->p += seq;
            continue;
        }

        c->p++;
        if (ms_cur_eof(c)) {
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
        char esc = *c->p++;

        if (esc == 'u') {
            uint32_t cp = 0u;
            if (!parse_hex4(c, &cp)) return false;

            if (cp <= 0x1Fu || cp == 0x7Fu) {
                c->err = MS_PARSE_ERR_CONTROL_ESCAPE;
                return false;
            }
            if (cp >= 0xD800u && cp <= 0xDBFFu) {
                if ((size_t)(c->end - c->p) < 2u || c->p[0] != '\\' || c->p[1] != 'u') {
                    c->err = MS_PARSE_ERR_SYNTAX;
                    return false;
                }
                c->p += 2;
                uint32_t low = 0u;
                if (!parse_hex4(c, &low) || low < 0xDC00u || low > 0xDFFFu) {
                    c->err = MS_PARSE_ERR_SYNTAX;
                    return false;
                }
                cp = 0x10000u + (((cp - 0xD800u) << 10) | (low - 0xDC00u));
            } else if (cp >= 0xDC00u && cp <= 0xDFFFu) {
                c->err = MS_PARSE_ERR_SYNTAX;
                return false;
            }

            uint8_t u8[4];
            size_t n = 0u;
            if (cp <= 0x7Fu) {
                u8[0] = (uint8_t)cp;
                n = 1u;
            } else if (cp <= 0x7FFu) {
                u8[0] = (uint8_t)(0xC0u | (cp >> 6));
                u8[1] = (uint8_t)(0x80u | (cp & 0x3Fu));
                n = 2u;
            } else if (cp <= 0xFFFFu) {
                u8[0] = (uint8_t)(0xE0u | (cp >> 12));
                u8[1] = (uint8_t)(0x80u | ((cp >> 6) & 0x3Fu));
                u8[2] = (uint8_t)(0x80u | (cp & 0x3Fu));
                n = 3u;
            } else {
                u8[0] = (uint8_t)(0xF0u | (cp >> 18));
                u8[1] = (uint8_t)(0x80u | ((cp >> 12) & 0x3Fu));
                u8[2] = (uint8_t)(0x80u | ((cp >> 6) & 0x3Fu));
                u8[3] = (uint8_t)(0x80u | (cp & 0x3Fu));
                n = 4u;
            }
            emit_bytes(&o, u8, n);
            continue;
        }

        uint8_t out_ch = 0u;
        switch (esc) {
        case '"':  out_ch = (uint8_t)'"'; break;
        case '\\': out_ch = (uint8_t)'\\'; break;
        case '/':  out_ch = (uint8_t)'/'; break;
        case 'b':  out_ch = (uint8_t)'\b'; break;
        case 'f':  out_ch = (uint8_t)'\f'; break;
        case 'n':  out_ch = (uint8_t)'\n'; break;
        case 'r':  out_ch = (uint8_t)'\r'; break;
        case 't':  out_ch = (uint8_t)'\t'; break;
        default:
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
        emit_bytes(&o, &out_ch, 1u);
    }

    if (ms_cur_eof(c) || *c->p != '"') {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    c->p++;
    if (dst != NULL && dst_cap > 0u) dst[o.len] = '\0';
    if (was_truncated != NULL) *was_truncated = o.truncated;
    return true;
}

static bool parse_json_number_parts(ms_cur_t *c, ms_num_parts_t *out)
{
    memset(out, 0, sizeof(*out));
    if (ms_cur_peek(c) == '-') {
        out->neg = true;
        c->p++;
    }
    if (!is_digit_char(ms_cur_peek(c))) {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }

    uint64_t mant = 0u;
    int sig_digits = 0;
    int exp10 = 0;

    if (*c->p == '0') {
        c->p++;
        if (is_digit_char(ms_cur_peek(c))) {
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
    } else {
        while (is_digit_char(ms_cur_peek(c))) {
            unsigned d = (unsigned)(*c->p - '0');
            if (sig_digits < 19 && mant <= (UINT64_MAX - (uint64_t)d) / 10u) {
                mant = mant * 10u + d;
                if (mant > 0u) sig_digits++;
            } else {
                if (exp10 < 100000) exp10++;
                if (d != 0u) out->sticky_nonzero = true;
            }
            c->p++;
        }
    }

    if (ms_cur_peek(c) == '.') {
        out->has_frac_or_exp = true;
        c->p++;
        if (!is_digit_char(ms_cur_peek(c))) {
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
        while (is_digit_char(ms_cur_peek(c))) {
            unsigned d = (unsigned)(*c->p - '0');
            if (exp10 <= -100000) {
                if (d != 0u) out->sticky_nonzero = true;
            } else if (sig_digits < 19 && mant <= (UINT64_MAX - (uint64_t)d) / 10u) {
                mant = mant * 10u + d;
                if (mant > 0u) sig_digits++;
                exp10--;
            } else if (d != 0u) {
                out->sticky_nonzero = true;
            }
            c->p++;
        }
    }

    if (ms_cur_peek(c) == 'e' || ms_cur_peek(c) == 'E') {
        out->has_frac_or_exp = true;
        c->p++;
        bool exp_neg = false;
        if (ms_cur_peek(c) == '+' || ms_cur_peek(c) == '-') {
            exp_neg = (*c->p == '-');
            c->p++;
        }
        if (!is_digit_char(ms_cur_peek(c))) {
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
        int e_mag = 0;
        while (is_digit_char(ms_cur_peek(c))) {
            if (e_mag < 100000) e_mag = e_mag * 10 + (*c->p - '0');
            c->p++;
        }
        exp10 += exp_neg ? -e_mag : e_mag;
    }

    out->mantissa = mant;
    out->exp10 = exp10;
    return true;
}

bool ms_parse_spark_i32(ms_cur_t *c, int32_t *out)
{
    ms_num_parts_t num;
    if (!parse_json_number_parts(c, &num)) return false;

    if (num.mantissa == 0u) {
        *out = 0;
        return true;
    }

    uint64_t limit = num.neg ? 2147483648ULL : 2147483647ULL;
    uint64_t mag = num.mantissa;
    int exp10 = num.exp10;

    if (exp10 >= 0) {
        while (exp10 > 0) {
            if (mag > limit / 10u) {
                c->err = MS_PARSE_ERR_NUMBER_RANGE;
                return false;
            }
            mag *= 10u;
            exp10--;
        }
        if (mag > limit) {
            c->err = MS_PARSE_ERR_NUMBER_RANGE;
            return false;
        }
    } else {
        int shift = -exp10;
        uint64_t last_rem = 0u;
        bool lower_nonzero = num.sticky_nonzero;
        while (shift > 0 && mag > 0u) {
            if (shift > 1 && (mag % 10u) != 0u) lower_nonzero = true;
            last_rem = mag % 10u;
            mag /= 10u;
            shift--;
        }
        if (shift > 0) {
            if (last_rem != 0u) lower_nonzero = true;
            last_rem = 0u;
        }
        /* Round half to even so C11 sparkline samples match Python `round()`. */
        if (last_rem > 5u || (last_rem == 5u && (lower_nonzero || (mag & 1u) != 0u))) {
            if (mag == limit) {
                c->err = MS_PARSE_ERR_NUMBER_RANGE;
                return false;
            }
            mag += 1u;
        }
        if (mag > limit) {
            c->err = MS_PARSE_ERR_NUMBER_RANGE;
            return false;
        }
    }

    if (num.neg) {
        if (mag == 0u) {
            *out = 0;
        } else if (mag == 2147483648ULL) {
            *out = INT32_MIN;
        } else {
            *out = -(int32_t)mag;
        }
    } else {
        *out = (int32_t)mag;
    }
    return true;
}

bool ms_parse_strict_i64(ms_cur_t *c, int64_t *out)
{
    ms_num_parts_t num;
    if (!parse_json_number_parts(c, &num)) return false;
    if (num.has_frac_or_exp) {
        c->err = MS_PARSE_ERR_SCHEMA;
        return false;
    }
    if (num.exp10 != 0 || num.sticky_nonzero) {
        c->err = MS_PARSE_ERR_NUMBER_RANGE;
        return false;
    }
    if (num.neg) {
        if (num.mantissa > (uint64_t)INT64_MAX + 1u) {
            c->err = MS_PARSE_ERR_NUMBER_RANGE;
            return false;
        }
        *out = (num.mantissa == (uint64_t)INT64_MAX + 1u) ? INT64_MIN : -(int64_t)num.mantissa;
    } else {
        if (num.mantissa > (uint64_t)INT64_MAX) {
            c->err = MS_PARSE_ERR_NUMBER_RANGE;
            return false;
        }
        *out = (int64_t)num.mantissa;
    }
    return true;
}

bool ms_match_literal(ms_cur_t *c, const char *lit, size_t n)
{
    if ((size_t)(c->end - c->p) < n || memcmp(c->p, lit, n) != 0) {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    c->p += n;
    return true;
}

bool ms_parse_bool(ms_cur_t *c, bool *out)
{
    if (ms_cur_peek(c) == 't') {
        if (!ms_match_literal(c, "true", 4u)) return false;
        *out = true;
        return true;
    }
    if (ms_cur_peek(c) == 'f') {
        if (!ms_match_literal(c, "false", 5u)) return false;
        *out = false;
        return true;
    }
    c->err = MS_PARSE_ERR_SCHEMA;
    return false;
}

bool ms_skip_value(ms_cur_t *c, int depth)
{
    if (depth > MS_JSON_MAX_DEPTH) {
        c->err = MS_PARSE_ERR_DEPTH;
        return false;
    }
    ms_skip_ws(c);
    if (ms_cur_eof(c)) {
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
    switch (*c->p) {
    case '"':
        return ms_parse_string(c, NULL, 0u, NULL);
    case '{':
        c->p++;
        ms_skip_ws(c);
        if (ms_cur_peek(c) == '}') {
            c->p++;
            return true;
        }
        for (;;) {
            ms_skip_ws(c);
            if (!ms_parse_string(c, NULL, 0u, NULL)) return false;
            ms_skip_ws(c);
            if (ms_cur_peek(c) != ':') {
                c->err = MS_PARSE_ERR_SYNTAX;
                return false;
            }
            c->p++;
            if (!ms_skip_value(c, depth + 1)) return false;
            ms_skip_ws(c);
            if (ms_cur_peek(c) == ',') {
                c->p++;
                continue;
            }
            if (ms_cur_peek(c) == '}') {
                c->p++;
                return true;
            }
            c->err = MS_PARSE_ERR_SYNTAX;
            return false;
        }
    case '[':
        c->p++;
        ms_skip_ws(c);
        if (ms_cur_peek(c) == ']') {
            c->p++;
            return true;
        }
        for (;;) {
            if (!ms_skip_value(c, depth + 1)) return false;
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
    case 't':
        return ms_match_literal(c, "true", 4u);
    case 'f':
        return ms_match_literal(c, "false", 5u);
    case 'n':
        return ms_match_literal(c, "null", 4u);
    default:
        if (*c->p == '-' || is_digit_char(*c->p)) {
            ms_num_parts_t ignored;
            return parse_json_number_parts(c, &ignored);
        }
        c->err = MS_PARSE_ERR_SYNTAX;
        return false;
    }
}
