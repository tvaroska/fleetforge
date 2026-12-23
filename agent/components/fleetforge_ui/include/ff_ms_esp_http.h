/* ESP-IDF esp_http_client transport Port adapter for MicroSurface v1 (UI-5). */
#ifndef FF_MS_ESP_HTTP_H
#define FF_MS_ESP_HTTP_H

#include "ff_micro_surface_http.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    int timeout_ms;
    const char *cert_pem;
} ms_esp_http_cfg_t;

int ms_esp_http_transport(void *ctx, const ms_http_request_t *req, ms_http_response_t *resp);

#ifdef __cplusplus
}
#endif

#endif /* FF_MS_ESP_HTTP_H */
