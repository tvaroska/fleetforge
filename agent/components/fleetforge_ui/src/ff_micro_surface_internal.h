/* Private RFC 8259 cursor and primitive decoders shared across fleetforge_ui C11 files. */
#ifndef FF_MICRO_SURFACE_INTERNAL_H
#define FF_MICRO_SURFACE_INTERNAL_H

#include "ff_micro_surface.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define MS_JSON_MAX_DEPTH 16

typedef struct {
    const char *p;
    const char *end;
    ms_parse_status_t err;
} ms_cur_t;

bool ms_cur_eof(const ms_cur_t *c);
char ms_cur_peek(const ms_cur_t *c);
void ms_skip_ws(ms_cur_t *c);
bool ms_parse_string(ms_cur_t *c, char *dst, size_t dst_cap, bool *was_truncated);
bool ms_parse_spark_i32(ms_cur_t *c, int32_t *out);
bool ms_parse_strict_i64(ms_cur_t *c, int64_t *out);
bool ms_match_literal(ms_cur_t *c, const char *lit, size_t n);
bool ms_parse_bool(ms_cur_t *c, bool *out);
bool ms_skip_value(ms_cur_t *c, int depth);

#endif /* FF_MICRO_SURFACE_INTERNAL_H */
