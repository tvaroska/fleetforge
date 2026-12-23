#include "panel_stub.h"

#include "sdkconfig.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "ff_ms_display.h"
#if defined(CONFIG_MS_ENABLE_LVGL)
#include "lvgl.h"
#endif

#include <stdbool.h>
#include <stdint.h>

static const char *TAG = "surface-panel";

#if defined(CONFIG_MS_ENABLE_LVGL)
typedef struct {
    bool inject_render_fault;
    bool lv_inited;
    lv_display_t *disp;
} panel_stub_ctx_t;

static panel_stub_ctx_t s_ctx;

#ifndef CONFIG_MS_TARGET_LCD
#define EPD_ROW_BYTES (((CONFIG_MS_DISPLAY_WIDTH) + 7u) / 8u)
#define EPD_FB_BYTES (EPD_ROW_BYTES * (CONFIG_MS_DISPLAY_HEIGHT))
#define EPD_BUF_BYTES (EPD_FB_BYTES + MS_I1_PALETTE_BYTES)
/* Allocated lazily inside stub_init() (after HTTPS fetch finishes) and freed in stub_power_down()
 * so 304 wakes allocate 0 B and classic ESP32 dram0_0_seg does not overflow with a 48 KB .bss. */
static uint8_t *s_lvgl_buf;

static void stub_flush_cb(lv_display_t *disp, const lv_area_t *area, uint8_t *px_map)
{
    (void)area;
    const uint8_t *fb_1bpp = ms_lvgl_i1_bitmap_ptr(px_map);
    ESP_LOGI(TAG, "epd_flush I1 first_byte=0x%02x bytes=%u",
             fb_1bpp != NULL ? fb_1bpp[0] : 0u, (unsigned)EPD_FB_BYTES);
    lv_display_flush_ready(disp);
}
#else
_Alignas(8) static uint16_t s_lcd_buf[(CONFIG_MS_DISPLAY_WIDTH) * 16u];

static void stub_flush_cb(lv_display_t *disp, const lv_area_t *area, uint8_t *px_map)
{
    (void)px_map;
    ESP_LOGI(TAG, "lcd_flush area=(%d,%d)-(%d,%d)",
             (int)area->x1, (int)area->y1, (int)area->x2, (int)area->y2);
    lv_display_flush_ready(disp);
}
#endif

static int stub_init(void *ctx)
{
    panel_stub_ctx_t *p = (panel_stub_ctx_t *)ctx;
    if (!p->lv_inited) {
        lv_init();
        p->lv_inited = true;
    }
    if (p->disp == NULL) {
#ifndef CONFIG_MS_TARGET_LCD
        if (s_lvgl_buf == NULL) {
            s_lvgl_buf = (uint8_t *)heap_caps_aligned_calloc(
                8u, 1u, EPD_BUF_BYTES, MALLOC_CAP_8BIT);
            if (s_lvgl_buf == NULL) {
                ESP_LOGE(TAG, "epd_init OOM need=%u free=%u largest=%u",
                         (unsigned)EPD_BUF_BYTES,
                         (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT),
                         (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_8BIT));
                return -1;
            }
        }
#endif
        p->disp = lv_display_create(CONFIG_MS_DISPLAY_WIDTH, CONFIG_MS_DISPLAY_HEIGHT);
        if (p->disp == NULL) {
#ifndef CONFIG_MS_TARGET_LCD
            heap_caps_free(s_lvgl_buf);
            s_lvgl_buf = NULL;
#endif
            ESP_LOGE(TAG, "lv_display_create failed");
            return -1;
        }
#ifndef CONFIG_MS_TARGET_LCD
        lv_display_set_color_format(p->disp, LV_COLOR_FORMAT_I1);
        lv_display_set_buffers(p->disp, s_lvgl_buf, NULL, EPD_BUF_BYTES,
                               LV_DISPLAY_RENDER_MODE_FULL);
#else
        lv_display_set_color_format(p->disp, LV_COLOR_FORMAT_RGB565);
        lv_display_set_buffers(p->disp, s_lcd_buf, NULL, sizeof(s_lcd_buf),
                               LV_DISPLAY_RENDER_MODE_PARTIAL);
#endif
        lv_display_set_flush_cb(p->disp, stub_flush_cb);
    }
#ifndef CONFIG_MS_TARGET_LCD
    ESP_LOGI(TAG, "ALDO3=ON epd_init");
#else
    ESP_LOGI(TAG, "lcd_init");
#endif
    return 0;
}

static int stub_render(void *ctx, const ms_surface_t *surface, bool stale)
{
    panel_stub_ctx_t *p = (panel_stub_ctx_t *)ctx;
    if (p->inject_render_fault) {
        ESP_LOGE(TAG, "fault injected: ui_render_fault");
        return -1;
    }
    lv_obj_t *scr = lv_screen_active();
    lv_obj_clean(scr);
    ms_display_cfg_t dcfg = {
        .width = CONFIG_MS_DISPLAY_WIDTH,
        .height = CONFIG_MS_DISPLAY_HEIGHT,
        .title_font = NULL,
        .body_font = ms_lvgl_default_body_font(),
        .meta_font = NULL,
    };
    ms_lvgl_ui_t ui;
    if (!ms_lvgl_render_surface(scr, surface, stale, &dcfg, &ui)) {
        return -1;
    }
    lv_refr_now(p->disp);
    ms_lvgl_ui_destroy(&ui);
    return 0;
}

static void stub_power_down(void *ctx)
{
    panel_stub_ctx_t *p = (panel_stub_ctx_t *)ctx;
#ifndef CONFIG_MS_TARGET_LCD
    if (p != NULL && p->disp != NULL) {
        lv_display_delete(p->disp);
        p->disp = NULL;
    }
    if (s_lvgl_buf != NULL) {
        heap_caps_free(s_lvgl_buf);
        s_lvgl_buf = NULL;
    }
    ESP_LOGI(TAG, "ALDO3=OFF epd_power_down");
#else
    (void)p;
    ESP_LOGI(TAG, "lcd_power_down");
#endif
}

void surface_panel_stub_port(ms_panel_port_t *out_port, bool inject_render_fault)
{
    s_ctx.inject_render_fault = inject_render_fault;
    out_port->init = stub_init;
    out_port->render = stub_render;
    out_port->power_down = stub_power_down;
    out_port->ctx = &s_ctx;
}
#else
static bool s_inject_render_fault;
static int stub_init_noop(void *ctx) { (void)ctx; return 0; }
static int stub_render_noop(void *ctx, const ms_surface_t *s, bool stale)
{
    (void)ctx; (void)s; (void)stale;
    if (s_inject_render_fault) {
        ESP_LOGE(TAG, "fault injected: ui_render_fault");
        return -1;
    }
    return 0;
}
static void stub_power_down_noop(void *ctx) { (void)ctx; }
void surface_panel_stub_port(ms_panel_port_t *out_port, bool inject_render_fault)
{
    s_inject_render_fault = inject_render_fault;
    out_port->init = stub_init_noop;
    out_port->render = stub_render_noop;
    out_port->power_down = stub_power_down_noop;
    out_port->ctx = NULL;
}
#endif
