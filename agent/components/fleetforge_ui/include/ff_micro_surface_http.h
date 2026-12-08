/* Transport-agnostic HTTPS ETag (`304`) and idempotent action retry client (UI-4). */
#ifndef FF_MICRO_SURFACE_HTTP_H
#define FF_MICRO_SURFACE_HTTP_H

#include "ff_micro_surface.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define MS_HTTP_MAX_ATTEMPTS 5
#define MS_HTTP_DEFAULT_ATTEMPTS 3
#define MS_HTTP_URL_MAX 192
#define MS_HTTP_AUTH_MAX 160
#define MS_HTTP_ACTION_JSON_MAX 320

typedef enum {
    MS_HTTP_OK = 0,
    MS_HTTP_NOT_MODIFIED = 1,
    MS_HTTP_ERR_ARG = 2,
    MS_HTTP_ERR_TRANSPORT = 3,
    MS_HTTP_ERR_TOO_LARGE = 4,
    MS_HTTP_ERR_PARSE = 5,
    MS_HTTP_ERR_UNAUTHORIZED = 6,
    MS_HTTP_ERR_FORBIDDEN_READONLY = 7,
    MS_HTTP_ERR_NOT_FOUND = 8,
    MS_HTTP_ERR_CONFLICT_STALE_GEN = 9,
    MS_HTTP_ERR_BAD_REQUEST = 10,
    MS_HTTP_ERR_SERVER = 11,
} ms_http_status_t;

typedef struct {
    const char *method;
    const char *url;
    const char *auth_header;
    const char *if_none_match;
    const char *content_type;
    const char *body;
    size_t body_len;
} ms_http_request_t;

typedef struct {
    int status_code;
    char *body_buf;
    size_t body_cap;
    size_t body_len;
    bool body_truncated;
    char etag[MS_ETAG_MAX];
    bool etag_truncated;
} ms_http_response_t;

/* Transport Port returning 0 when an HTTP status was received, or < 0 on network/TLS failure. */
typedef int (*ms_http_transport_fn)(void *ctx, const ms_http_request_t *req,
                                    ms_http_response_t *resp);

typedef struct {
    const char *base_url;
    const char *device_id;
    const char *mqtt_password;
    ms_http_transport_fn transport;
    void *transport_ctx;
    uint8_t max_attempts;
} ms_http_client_t;

bool ms_encode_basic_auth(const char *device_id, const char *password,
                          char *out, size_t out_cap);

ms_http_status_t ms_client_fetch(const ms_http_client_t *client,
                                 char *cached_etag, size_t cached_etag_cap,
                                 char *rx_buf, size_t rx_cap,
                                 const ms_surface_t *prev_surface,
                                 ms_surface_t *out_surface,
                                 bool *out_visual_changed,
                                 ms_parse_status_t *out_parse_status);

ms_http_status_t ms_client_post_action(const ms_http_client_t *client,
                                       const ms_action_req_t *req,
                                       char *rx_buf, size_t rx_cap,
                                       uint8_t *out_attempts,
                                       int *out_http_status);

#ifdef __cplusplus
}
#endif

#endif /* FF_MICRO_SURFACE_HTTP_H */
