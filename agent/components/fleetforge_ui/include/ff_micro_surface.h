/* Pure C11 zero-allocation MicroSurface v1 parser, visual comparator, and action encoder (UI-4).
 * Uses only standard C11 headers so host gcc ASan/UBSan tests compile directly without ESP-IDF. */
#ifndef FF_MICRO_SURFACE_H
#define FF_MICRO_SURFACE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define MS_SCHEMA_VERSION 1
#define MS_MAX_BLOCKS 24
#define MS_MAX_SPARK 24
#define MS_TITLE_MAX 48
#define MS_SUBTITLE_MAX 48
#define MS_ID_MAX 37
#define MS_LABEL_MAX 96
#define MS_VALUE_MAX 128
#define MS_META_MAX 32
#define MS_ETAG_MAX 80
#define MS_IDEM_MAX 65
#define MS_MIN_REFRESH_S 10
#define MS_MAX_REFRESH_S 86400
#define MS_DEFAULT_REFRESH_S 900

#define MS_VERB_REFRESH ((uint8_t)(1u << 0))
#define MS_VERB_DONE    ((uint8_t)(1u << 1))
#define MS_VERB_SNOOZE  ((uint8_t)(1u << 2))
#define MS_VERB_ACK     ((uint8_t)(1u << 3))
#define MS_VERB_VIEW    ((uint8_t)(1u << 4))

typedef enum {
    MS_BLOCK_NONE = 0,
    MS_BLOCK_ROW = 1,
    MS_BLOCK_METRIC = 2,
    MS_BLOCK_CARD = 3,
} ms_block_kind_t;

typedef enum {
    MS_PARSE_OK = 0,
    MS_PARSE_ERR_ARG = 1,
    MS_PARSE_ERR_SYNTAX = 2,
    MS_PARSE_ERR_DEPTH = 3,
    MS_PARSE_ERR_CONTROL_ESCAPE = 4,
    MS_PARSE_ERR_TRUNCATED_ID = 5,
    MS_PARSE_ERR_NUMBER_RANGE = 6,
    MS_PARSE_ERR_SCHEMA = 7,
} ms_parse_status_t;

typedef struct {
    ms_block_kind_t kind;
    char id[MS_ID_MAX];
    char label[MS_LABEL_MAX];
    char value[MS_VALUE_MAX];
    char meta[MS_META_MAX];
    bool checked;
    uint8_t verbs_mask;
    uint8_t spark_len;
    int32_t spark[MS_MAX_SPARK];
} ms_block_t;

typedef struct {
    int v;
    int64_t gen;
    char etag[MS_ETAG_MAX];
    char title[MS_TITLE_MAX];
    char subtitle[MS_SUBTITLE_MAX];
    int refresh_s;
    bool ui_readonly;
    size_t block_count;
    ms_block_t blocks[MS_MAX_BLOCKS];
} ms_surface_t;

typedef struct {
    char idem_key[MS_IDEM_MAX];
    int64_t gen;
    uint8_t verb;
    char target[MS_ID_MAX];
    bool has_param_bool;
    bool param_bool;
    bool has_param_int;
    int32_t param_int;
    const char *param_key;
} ms_action_req_t;

ms_parse_status_t ms_parse_surface_json(const char *json, size_t json_len, ms_surface_t *out);
bool ms_surface_visual_equal(const ms_surface_t *a, const ms_surface_t *b);
bool ms_build_action_json(const ms_action_req_t *req, char *out, size_t out_cap, size_t *out_len);
const char *ms_verb_name(uint8_t verb_bit);
uint8_t ms_verb_from_name(const char *name);

#ifdef __cplusplus
}
#endif

#endif /* FF_MICRO_SURFACE_H */
