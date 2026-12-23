/* Waveshare ESP32-S3-ePaper-3.97 hardware panel, AXP2101 PMIC, and deep-sleep Port adapter. */
#pragma once

#include "esp_err.h"
#include "ff_ms_wake.h"

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

esp_err_t waveshare_397_pmic_init(void);
bool waveshare_397_vbus_in(void);
int waveshare_397_battery_pct(void);
void waveshare_397_panel_port(ms_panel_port_t *out_port, bool inject_render_fault);
int waveshare_397_last_refresh_ms(void);
void waveshare_397_reclaim_wake_gpios(void);
bool waveshare_397_any_rotary_pressed(void);
void waveshare_397_enter_deep_sleep(uint32_t wake_s);

#ifdef __cplusplus
}
#endif
