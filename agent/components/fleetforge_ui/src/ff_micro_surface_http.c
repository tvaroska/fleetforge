#include "ff_micro_surface_http.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

static bool is_valid_device_id(const char *device_id)
{
    if (device_id == NULL) return false;
    size_t n = 0u;
    for (; device_id[n] != '\0'; n++) {
        char ch = device_id[n];
        bool ok = (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f');
        if (!ok || n >= 12u) return false;
    }
    return n == 12u;
}

bool ms_encode_basic_auth(const char *device_id, const char *password,
                          char *out, size_t out_cap)
{
    static const char k_b64[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    if (device_id == NULL || password == NULL || out == NULL || out_cap == 0u) return false;
    if (!is_valid_device_id(device_id) || password[0] == '\0') return false;

    size_t pw_len = strlen(password);
    size_t raw_len = 12u + 1u + pw_len;
    if (raw_len > 128u) return false;

    uint8_t raw[128];
    memcpy(raw, device_id, 12u);
    raw[12] = (uint8_t)':';
    memcpy(raw + 13u, password, pw_len);

    size_t encoded_len = ((raw_len + 2u) / 3u) * 4u;
    if (6u + encoded_len + 1u > out_cap) return false;

    memcpy(out, "Basic ", 6u);
    size_t pos = 6u;
    for (size_t i = 0u; i < raw_len; i += 3u) {
        uint32_t octet_a = raw[i];
        uint32_t octet_b = (i + 1u < raw_len) ? raw[i + 1u] : 0u;
        uint32_t octet_c = (i + 2u < raw_len) ? raw[i + 2u] : 0u;
        uint32_t triple = (octet_a << 16) | (octet_b << 8) | octet_c;
        out[pos++] = k_b64[(triple >> 18) & 0x3Fu];
        out[pos++] = k_b64[(triple >> 12) & 0x3Fu];
        out[pos++] = (i + 1u < raw_len) ? k_b64[(triple >> 6) & 0x3Fu] : '=';
        out[pos++] = (i + 2u < raw_len) ? k_b64[triple & 0x3Fu] : '=';
    }
    out[pos] = '\0';
    return true;
}

static bool is_valid_etag_bytes(const char *s, size_t len)
{
    if (s == NULL || len == 0u || len >= MS_ETAG_MAX) return false;
    for (size_t i = 0u; i < len; i++) {
        uint8_t ch = (uint8_t)s[i];
        /* RFC 9110 etagc: %x21 / %x23-7E (rejects controls, SP, DQUOTE, DEL, non-ASCII). */
        if (!(ch == 0x21u || (ch >= 0x23u && ch <= 0x7Eu))) return false;
    }
    return true;
}

static bool build_surface_url(const char *base_url, const char *device_id, const char *suffix,
                              char *out, size_t out_cap)
{
    if (base_url == NULL || suffix == NULL || out == NULL || out_cap == 0u) return false;
    if (!is_valid_device_id(device_id)) return false;

    size_t scheme_len = 0u;
    if (strncmp(base_url, "https://", 8u) == 0) {
        scheme_len = 8u;
    } else if (strncmp(base_url, "http://", 7u) == 0) {
        scheme_len = 7u;
    } else {
        return false;
    }

    size_t base_len = strlen(base_url);
    while (base_len > scheme_len && base_url[base_len - 1u] == '/') base_len--;
    if (base_len <= scheme_len) return false;

    for (size_t i = 0u; i < base_len; i++) {
        uint8_t ch = (uint8_t)base_url[i];
        if (ch <= 0x20u || ch >= 0x7Fu || ch == (uint8_t)'?' || ch == (uint8_t)'#') {
            return false;
        }
    }

    int n = snprintf(out, out_cap, "%.*s/v1/devices/%s%s", (int)base_len, base_url,
                     device_id, suffix);
    return n > 0 && (size_t)n < out_cap;
}

static bool format_if_none_match(const char *cached_etag, size_t cached_etag_cap,
                                 char *out, size_t out_cap)
{
    if (cached_etag == NULL || cached_etag_cap == 0u) {
        out[0] = '\0';
        return true;
    }
    const void *nul = memchr(cached_etag, '\0', cached_etag_cap);
    if (nul == NULL) return false;
    size_t len = (size_t)((const char *)nul - cached_etag);
    if (len == 0u) {
        out[0] = '\0';
        return true;
    }
    const char *inner = cached_etag;
    size_t inner_len = len;
    if (cached_etag[0] == '"') {
        if (len < 3u || cached_etag[len - 1u] != '"') return false;
        inner = cached_etag + 1;
        inner_len = len - 2u;
    }
    if (!is_valid_etag_bytes(inner, inner_len)) return false;
    int n = snprintf(out, out_cap, "\"%.*s\"", (int)inner_len, inner);
    return n > 0 && (size_t)n < out_cap;
}

static bool copy_etag_unquoted(const char *src, char *dst, size_t dst_cap)
{
    if (src == NULL || dst == NULL || dst_cap == 0u) return false;
    if (src[0] == 'W' && src[1] == '/') src += 2;
    size_t len = strlen(src);
    if (len > 0u && src[0] == '"') {
        if (len < 3u || src[len - 1u] != '"') return false;
        src++;
        len -= 2u;
    }
    if (!is_valid_etag_bytes(src, len) || len >= dst_cap) return false;
    memcpy(dst, src, len);
    dst[len] = '\0';
    return true;
}

static ms_http_status_t map_http_error(int code)
{
    if (code == 401) return MS_HTTP_ERR_UNAUTHORIZED;
    if (code == 403) return MS_HTTP_ERR_FORBIDDEN_READONLY;
    if (code == 404) return MS_HTTP_ERR_NOT_FOUND;
    if (code == 409) return MS_HTTP_ERR_CONFLICT_STALE_GEN;
    if (code == 413) return MS_HTTP_ERR_TOO_LARGE;
    if (code >= 400 && code < 500) return MS_HTTP_ERR_BAD_REQUEST;
    return MS_HTTP_ERR_SERVER;
}

ms_http_status_t ms_client_fetch(const ms_http_client_t *client,
                                 char *cached_etag, size_t cached_etag_cap,
                                 char *rx_buf, size_t rx_cap,
                                 const ms_surface_t *prev_surface,
                                 ms_surface_t *out_surface,
                                 bool *out_visual_changed,
                                 ms_parse_status_t *out_parse_status)
{
    if (out_visual_changed != NULL) *out_visual_changed = false;
    if (out_parse_status != NULL) *out_parse_status = MS_PARSE_OK;
    if (client == NULL || client->transport == NULL || rx_buf == NULL || rx_cap == 0u ||
        out_surface == NULL) {
        return MS_HTTP_ERR_ARG;
    }

    char url[MS_HTTP_URL_MAX];
    char auth[MS_HTTP_AUTH_MAX];
    char inm[MS_ETAG_MAX + 4];
    if (!build_surface_url(client->base_url, client->device_id, "/surface", url, sizeof(url))) {
        return MS_HTTP_ERR_ARG;
    }
    if (!ms_encode_basic_auth(client->device_id, client->mqtt_password, auth, sizeof(auth))) {
        return MS_HTTP_ERR_ARG;
    }
    if (!format_if_none_match(cached_etag, cached_etag_cap, inm, sizeof(inm))) {
        return MS_HTTP_ERR_ARG;
    }

    ms_http_request_t req;
    memset(&req, 0, sizeof(req));
    req.method = "GET";
    req.url = url;
    req.auth_header = auth;
    req.if_none_match = inm[0] != '\0' ? inm : NULL;

    ms_http_response_t resp;
    memset(&resp, 0, sizeof(resp));
    resp.body_buf = rx_buf;
    resp.body_cap = rx_cap;

    if (client->transport(client->transport_ctx, &req, &resp) != 0) {
        return MS_HTTP_ERR_TRANSPORT;
    }
    if (resp.status_code == 304) {
        return MS_HTTP_NOT_MODIFIED;
    }
    if (resp.status_code != 200) {
        return map_http_error(resp.status_code);
    }
    if (resp.body_truncated || resp.body_len > rx_cap) {
        return MS_HTTP_ERR_TOO_LARGE;
    }
    if (resp.etag_truncated) {
        if (out_parse_status != NULL) *out_parse_status = MS_PARSE_ERR_TRUNCATED_ID;
        return MS_HTTP_ERR_PARSE;
    }

    ms_parse_status_t pst = ms_parse_surface_json(resp.body_buf, resp.body_len, out_surface);
    if (out_parse_status != NULL) *out_parse_status = pst;
    if (pst != MS_PARSE_OK) {
        return MS_HTTP_ERR_PARSE;
    }

    if (cached_etag != NULL && cached_etag_cap > 0u) {
        const char *etag_src = out_surface->etag[0] != '\0' ? out_surface->etag : resp.etag;
        if (!copy_etag_unquoted(etag_src, cached_etag, cached_etag_cap)) {
            memset(out_surface, 0, sizeof(*out_surface));
            if (out_parse_status != NULL) *out_parse_status = MS_PARSE_ERR_TRUNCATED_ID;
            return MS_HTTP_ERR_PARSE;
        }
    }

    if (out_visual_changed != NULL) {
        *out_visual_changed =
            (prev_surface == NULL) || !ms_surface_visual_equal(prev_surface, out_surface);
    }
    return MS_HTTP_OK;
}

static int execute_post_attempt(const ms_http_client_t *client,
                                const ms_http_request_t *hreq,
                                char *rx_buf, size_t rx_cap,
                                int *out_status_code)
{
    ms_http_response_t resp;
    memset(&resp, 0, sizeof(resp));
    resp.body_buf = rx_buf;
    resp.body_cap = rx_cap;

    int rc = client->transport(client->transport_ctx, hreq, &resp);
    *out_status_code = (rc == 0) ? resp.status_code : 0;
    return rc;
}

ms_http_status_t ms_client_post_action(const ms_http_client_t *client,
                                       const ms_action_req_t *req,
                                       char *rx_buf, size_t rx_cap,
                                       uint8_t *out_attempts,
                                       int *out_http_status)
{
    if (out_attempts != NULL) *out_attempts = 0u;
    if (out_http_status != NULL) *out_http_status = 0;
    if (client == NULL || client->transport == NULL || req == NULL ||
        rx_buf == NULL || rx_cap == 0u) {
        return MS_HTTP_ERR_ARG;
    }

    char url[MS_HTTP_URL_MAX];
    char auth[MS_HTTP_AUTH_MAX];
    char body[MS_HTTP_ACTION_JSON_MAX];
    size_t body_len = 0u;

    if (!build_surface_url(client->base_url, client->device_id, "/surface/actions",
                           url, sizeof(url))) {
        return MS_HTTP_ERR_ARG;
    }
    if (!ms_encode_basic_auth(client->device_id, client->mqtt_password, auth, sizeof(auth))) {
        return MS_HTTP_ERR_ARG;
    }
    if (!ms_build_action_json(req, body, sizeof(body), &body_len)) {
        return MS_HTTP_ERR_ARG;
    }

    uint8_t attempts = client->max_attempts;
    if (attempts == 0u) attempts = MS_HTTP_DEFAULT_ATTEMPTS;
    if (attempts > MS_HTTP_MAX_ATTEMPTS) attempts = MS_HTTP_MAX_ATTEMPTS;

    ms_http_request_t hreq;
    memset(&hreq, 0, sizeof(hreq));
    hreq.method = "POST";
    hreq.url = url;
    hreq.auth_header = auth;
    hreq.content_type = "application/json";
    hreq.body = body;
    hreq.body_len = body_len;

    ms_http_status_t last_err = MS_HTTP_ERR_TRANSPORT;
    for (uint8_t attempt = 1u; attempt <= attempts; attempt++) {
        if (out_attempts != NULL) *out_attempts = attempt;
        if (out_http_status != NULL) *out_http_status = 0;
        int status_code = 0;
        int rc = execute_post_attempt(client, &hreq, rx_buf, rx_cap, &status_code);
        if (rc != 0) {
            last_err = MS_HTTP_ERR_TRANSPORT;
            continue;
        }
        if (out_http_status != NULL) *out_http_status = status_code;
        if (status_code == 200 || status_code == 201) {
            return MS_HTTP_OK;
        }
        /* Retry transient 429/5xx with the identical idem_key body; never retry 4xx conflicts. */
        if (status_code == 429 || status_code >= 500) {
            last_err = MS_HTTP_ERR_SERVER;
            continue;
        }
        return map_http_error(status_code);
    }
    return last_err;
}
