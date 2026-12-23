/*
 * ff_net_softap_http — ESP-IDF APSTA bring-up and HTTP endpoints for `ff_net_softap.c` (`S-2`).
 *
 * Called exclusively from `softap_hw_task` in `ff_net_softap.c` so `s_httpd` and Wi-Fi mode
 * transitions have a single owning task and never run inside `esp_timer`, `sys_evt`, or `httpd`.
 */

#include "sdkconfig.h"

#if defined(CONFIG_FF_NET_SOFTAP_ENABLED) && !defined(FF_NET_SOFTAP_HOST_TEST)

#define FF_NET_WIFI_INTERNAL_IMPL
#include "ff_net_wifi_internal.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>

#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "mbedtls/platform_util.h"

static const char *TAG = "ff-softap";
static httpd_handle_t s_httpd;

static esp_err_t http_get_status(httpd_req_t *req)
{
    char resp[48];
    int n = snprintf(resp, sizeof(resp), "{\"state\":\"%s\"}", softap_state_name_current());
    if (n <= 0 || (size_t)n >= sizeof(resp)) {
        return httpd_resp_send_500(req);
    }
    (void)httpd_resp_set_type(req, "application/json");
    (void)httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, resp, n);
}

static bool has_json_content_type(httpd_req_t *req)
{
    char ct[64];
    if (httpd_req_get_hdr_value_str(req, "Content-Type", ct, sizeof(ct)) != ESP_OK) {
        return false;
    }
    return strncasecmp(ct, "application/json", 16) == 0 &&
           (ct[16] == '\0' || ct[16] == ';' || ct[16] == ' ');
}

static bool origin_is_allowed(httpd_req_t *req)
{
    char origin[64];
    esp_err_t err = httpd_req_get_hdr_value_str(req, "Origin", origin, sizeof(origin));
    if (err == ESP_ERR_NOT_FOUND) {
        return true;
    }
    if (err != ESP_OK) {
        return false;
    }
    return strcmp(origin, "http://192.168.4.1") == 0 || strcmp(origin, "http://192.168.4.1:80") == 0;
}

static esp_err_t http_post_provision(httpd_req_t *req)
{
    (void)httpd_resp_set_type(req, "application/json");
    (void)httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    if (!origin_is_allowed(req)) {
        (void)httpd_resp_set_status(req, "403 Forbidden");
        return httpd_resp_sendstr(req, "{\"error\":\"forbidden_origin\"}");
    }
    if (!has_json_content_type(req)) {
        (void)httpd_resp_set_status(req, "415 Unsupported Media Type");
        return httpd_resp_sendstr(req, "{\"error\":\"unsupported_media_type\"}");
    }
    if (req->content_len <= 0) {
        (void)httpd_resp_set_status(req, "400 Bad Request");
        return httpd_resp_sendstr(req, "{\"error\":\"empty_body\"}");
    }
    if (req->content_len > FF_SOFTAP_MAX_BODY_BYTES) {
        (void)httpd_resp_set_status(req, "413 Payload Too Large");
        return httpd_resp_sendstr(req, "{\"error\":\"payload_too_large\"}");
    }

    char body[FF_SOFTAP_MAX_BODY_BYTES + 1];
    size_t received = 0;
    int timeouts = 0;
    while (received < (size_t)req->content_len) {
        int r = httpd_req_recv(req, body + received, (size_t)req->content_len - received);
        if (r <= 0) {
            if (r == HTTPD_SOCK_ERR_TIMEOUT && ++timeouts <= 2) {
                continue;
            }
            mbedtls_platform_zeroize(body, sizeof(body));
            (void)httpd_resp_set_status(req, "400 Bad Request");
            return httpd_resp_sendstr(req, "{\"error\":\"read_failed\"}");
        }
        timeouts = 0;
        received += (size_t)r;
    }
    body[received] = '\0';

    esp_err_t err = ff_net_softap_handle_json(body, received);
    mbedtls_platform_zeroize(body, sizeof(body));
    if (err == ESP_OK) {
        return httpd_resp_sendstr(req, "{\"status\":\"provisioning\"}");
    }
    if (err == ESP_ERR_INVALID_STATE) {
        (void)httpd_resp_set_status(req, "403 Forbidden");
        return httpd_resp_sendstr(req, "{\"error\":\"not_authorized\"}");
    }
    if (err == ESP_ERR_INVALID_SIZE) {
        (void)httpd_resp_set_status(req, "413 Payload Too Large");
        return httpd_resp_sendstr(req, "{\"error\":\"payload_too_large\"}");
    }
    (void)httpd_resp_set_status(req, "400 Bad Request");
    return httpd_resp_sendstr(req, "{\"error\":\"invalid_request\"}");
}

void softap_hw_stop_impl(void)
{
    if (s_httpd != NULL) {
        (void)httpd_stop(s_httpd);
        s_httpd = NULL;
    }
    if (!s_venue_offline) {
        (void)esp_wifi_set_mode(WIFI_MODE_STA);
    }
}

esp_err_t softap_hw_start_impl(const char *ssid, const char *pass)
{
    wifi_config_t ap = {0};
    size_t ssid_len = strnlen(ssid, sizeof(ap.ap.ssid));
    memcpy(ap.ap.ssid, ssid, ssid_len);
    ap.ap.ssid_len = (uint8_t)ssid_len;
    memcpy(ap.ap.password, pass, FF_SOFTAP_PSK_LEN);
    ap.ap.channel = 1;
    ap.ap.max_connection = 1;
    ap.ap.authmode = WIFI_AUTH_WPA2_PSK;

    static esp_netif_t *s_ap_netif;
    if (s_ap_netif == NULL) {
        s_ap_netif = esp_netif_get_handle_from_ifkey("WIFI_AP_DEF");
        if (s_ap_netif == NULL) {
            s_ap_netif = esp_netif_create_default_wifi_ap();
        }
    }
    esp_err_t err = esp_wifi_set_mode(WIFI_MODE_APSTA);
    if (err == ESP_OK) {
        err = esp_wifi_set_config(WIFI_IF_AP, &ap);
    }
    mbedtls_platform_zeroize(&ap, sizeof(ap));
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "SoftAP Wi-Fi setup failed: %s", esp_err_to_name(err));
        softap_hw_stop_impl();
        return err;
    }

    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.max_uri_handlers = 4;
    cfg.stack_size = 6144;
    err = httpd_start(&s_httpd, &cfg);
    if (err != ESP_OK) {
        s_httpd = NULL;
        ESP_LOGW(TAG, "SoftAP HTTP server failed to start: %s", esp_err_to_name(err));
        softap_hw_stop_impl();
        return err;
    }
    static const httpd_uri_t status_uri = {
        .uri = "/status", .method = HTTP_GET, .handler = http_get_status, .user_ctx = NULL};
    static const httpd_uri_t prov_uri = {
        .uri = "/provision",
        .method = HTTP_POST,
        .handler = http_post_provision,
        .user_ctx = NULL,
    };
    if (httpd_register_uri_handler(s_httpd, &status_uri) != ESP_OK ||
        httpd_register_uri_handler(s_httpd, &prov_uri) != ESP_OK) {
        softap_hw_stop_impl();
        return ESP_FAIL;
    }
    return ESP_OK;
}

#else
typedef int ff_net_softap_http_disabled_t;
#endif
