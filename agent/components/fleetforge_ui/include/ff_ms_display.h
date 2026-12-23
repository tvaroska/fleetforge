/* LVGL 9 MicroSurface v1 e-ink (I1 + rotary lv_group) and LCD (lv_chart) adapters (UI-5, UI-6). */
#ifndef FF_MS_DISPLAY_H
#define FF_MS_DISPLAY_H

#include "ff_micro_surface.h"

#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#endif

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* LVGL v9 LV_COLOR_FORMAT_I1 prepends two 32-bit ARGB8888 palette entries ahead of pixels. */
#define MS_I1_PALETTE_BYTES 8u

static inline const uint8_t *ms_lvgl_i1_bitmap_ptr(const uint8_t *px_map)
{
    return px_map != NULL ? px_map + MS_I1_PALETTE_BYTES : NULL;
}

#if defined(CONFIG_MS_ENABLE_LVGL) || defined(FF_MS_HOST_LVGL_STUB)
#include "lvgl.h"

typedef struct {
    uint16_t width;
    uint16_t height;
    const lv_font_t *title_font;
    const lv_font_t *body_font;
    const lv_font_t *meta_font;
} ms_display_cfg_t;

typedef struct {
    lv_obj_t *root;
    lv_obj_t *stale_badge;
    lv_obj_t *ro_badge;
    lv_group_t *group;
    uint8_t actionable_count;
    uint8_t actionable_indices[MS_MAX_BLOCKS];
    lv_obj_t *actionable_objs[MS_MAX_BLOCKS];
    uint8_t chart_count;
} ms_lvgl_ui_t;

void ms_lvgl_set_body_font(const lv_font_t *font);
const lv_font_t *ms_lvgl_default_body_font(void);

bool ms_lvgl_render_surface(lv_obj_t *parent,
                            const ms_surface_t *surface,
                            bool stale,
                            const ms_display_cfg_t *cfg,
                            ms_lvgl_ui_t *out_ui);

/* Deletes the rotary lv_group and zeroes `ui`; caller owns `ui->root` (e.g. lv_obj_clean). */
void ms_lvgl_ui_destroy(ms_lvgl_ui_t *ui);

#ifndef CONFIG_MS_TARGET_LCD
bool ms_lvgl_bind_rotary_indev(ms_lvgl_ui_t *ui, lv_indev_t *indev);
void ms_lvgl_rotary_step(ms_lvgl_ui_t *ui, int32_t delta);
bool ms_lvgl_rotary_activate(const ms_lvgl_ui_t *ui,
                             const ms_surface_t *surface,
                             const char *idem_key,
                             ms_action_req_t *out_req);
#endif

#endif /* CONFIG_MS_ENABLE_LVGL || FF_MS_HOST_LVGL_STUB */

#ifdef __cplusplus
}
#endif

#endif /* FF_MS_DISPLAY_H */
