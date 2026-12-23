#include "ff_ms_esp_http.h"

#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#endif

#if defined(ESP_PLATFORM) && defined(CONFIG_MS_ENABLE_ESP_HTTP) && CONFIG_MS_ENABLE_ESP_HTTP

#include "esp_crt_bundle.h"
#include "esp_err.h"
#include "esp_http_client.h"

#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

static bool eq_ascii_ci(const char *a, const char *b)
{
    if (a == NULL || b == NULL) return false;
    while (*a != '\0' && *b != '\0') {
        char ca = (*a >= 'A' && *a <= 'Z') ? (char)(*a + ('a' - 'A')) : *a;
        char cb = (*b >= 'A' && *b <= 'Z') ? (char)(*b + ('a' - 'A')) : *b;
        if (ca != cb) return false;
        a++;
        b++;
    }
    return *a == '\0' && *b == '\0';
}

static esp_err_t on_http_event(esp_http_client_event_t *evt)
{
    ms_http_response_t *resp = (ms_http_response_t *)evt->user_data;
    if (resp == NULL || evt->event_id != HTTP_EVENT_ON_HEADER) {
        return ESP_OK;
    }
    if (eq_ascii_ci(evt->header_key, "ETag") && evt->header_value != NULL) {
        size_t len = strlen(evt->header_value);
        if (len >= sizeof(resp->etag)) {
            resp->etag_truncated = true;
            resp->etag[0] = '\0';
        } else {
            memcpy(resp->etag, evt->header_value, len + 1u);
            resp->etag_truncated = false;
        }
    }
    return ESP_OK;
}

int ms_esp_http_transport(void *ctx, const ms_http_request_t *req, ms_http_response_t *resp)
{
    if (req == NULL || resp == NULL || req->url == NULL || req->method == NULL ||
        resp->body_buf == NULL || resp->body_cap == 0u) {
        return -1;
    }
    resp->status_code = 0;
    resp->body_len = 0u;
    resp->body_truncated = false;
    resp->etag[0] = '\0';
    resp->etag_truncated = false;

    esp_http_client_method_t method;
    if (strcmp(req->method, "GET") == 0) {
        method = HTTP_METHOD_GET;
    } else if (strcmp(req->method, "POST") == 0) {
        method = HTTP_METHOD_POST;
    } else {
        return -1;
    }
    if (req->body != NULL && req->body_len > (size_t)INT_MAX) {
        return -1;
    }

    const ms_esp_http_cfg_t *cfg = (const ms_esp_http_cfg_t *)ctx;
    int timeout_ms = (cfg != NULL && cfg->timeout_ms > 0) ? cfg->timeout_ms : 15000;

    esp_http_client_config_t hc_cfg = {
        .url = req->url,
        .method = method,
        .timeout_ms = timeout_ms,
        .event_handler = on_http_event,
        .user_data = resp,
        .disable_auto_redirect = true,
    };
    if (cfg != NULL && cfg->cert_pem != NULL) {
        hc_cfg.cert_pem = cfg->cert_pem;
    } else {
        hc_cfg.crt_bundle_attach = esp_crt_bundle_attach;
    }

    esp_http_client_handle_t client = esp_http_client_init(&hc_cfg);
    if (client == NULL) {
        return -1;
    }

    if (req->auth_header != NULL &&
        esp_http_client_set_header(client, "Authorization", req->auth_header) != ESP_OK) {
        esp_http_client_cleanup(client);
        return -1;
    }
    if (req->if_none_match != NULL && req->if_none_match[0] != '\0' &&
        esp_http_client_set_header(client, "If-None-Match", req->if_none_match) != ESP_OK) {
        esp_http_client_cleanup(client);
        return -1;
    }
    if (req->content_type != NULL &&
        esp_http_client_set_header(client, "Content-Type", req->content_type) != ESP_OK) {
        esp_http_client_cleanup(client);
        return -1;
    }

    int write_len = (req->body != NULL && req->body_len > 0u) ? (int)req->body_len : 0;
    esp_err_t err = esp_http_client_open(client, write_len);
    if (err != ESP_OK) {
        esp_http_client_cleanup(client);
        return -1;
    }
    if (write_len > 0 && esp_http_client_write(client, req->body, write_len) != write_len) {
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return -1;
    }

    int64_t content_len = esp_http_client_fetch_headers(client);
    if (content_len < 0 && !esp_http_client_is_chunked_response(client)) {
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return -1;
    }

    resp->status_code = esp_http_client_get_status_code(client);
    resp->body_len = 0u;
    resp->body_truncated = false;

    while (resp->body_len < resp->body_cap) {
        size_t rem = resp->body_cap - resp->body_len;
        int want = rem > (size_t)INT_MAX ? INT_MAX : (int)rem;
        int r = esp_http_client_read(client, resp->body_buf + resp->body_len, want);
        if (r < 0) {
            esp_http_client_close(client);
            esp_http_client_cleanup(client);
            return -1;
        }
        if (r == 0) {
            break;
        }
        resp->body_len += (size_t)r;
    }
    if (resp->body_len == resp->body_cap) {
        char probe = 0;
        if (esp_http_client_read(client, &probe, 1) > 0) {
            resp->body_truncated = true;
        }
    }

    esp_http_client_close(client);
    esp_http_client_cleanup(client);
    return 0;
}

#else
typedef int ff_ms_esp_http_disabled_tu_t;
#endif /* ESP_PLATFORM && CONFIG_MS_ENABLE_ESP_HTTP */
