/* Waveshare ESP32-S3-ePaper-3.97 SSD1677 + AXP2101 + ext1 deep-sleep adapter (UI-6, UI-9). */
#include "panel_waveshare_397.h"

#include "sdkconfig.h"

#if defined(CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397) && CONFIG_SURFACE_NODE_BOARD_WAVESHARE_397

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/rtc_io.h"
#include "driver/spi_master.h"
#include "esp_attr.h"
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_sleep.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "ff_log.h"
#include "ff_ms_display.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lvgl.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define WS_PIN_I2C_SDA 41
#define WS_PIN_I2C_SCL 42
#define WS_PMIC_ADDR 0x34u
#define WS_I2C_TIMEOUT_MS 100

#define WS_REG_STATUS1 0x00u
#define WS_REG_STATUS2 0x01u
#define WS_REG_INPUT_VOL_LIMIT 0x15u
#define WS_REG_INPUT_CUR_LIMIT 0x16u
#define WS_REG_CHARGE_GAUGE_CTRL 0x18u
#define WS_REG_LOW_BAT_WARN_SET 0x1Au
#define WS_REG_VOFF_SET 0x24u
#define WS_REG_IRQ_OFF_ON_LEVEL 0x27u
#define WS_REG_ADC_CHANNEL_CTRL 0x30u
#define WS_REG_IPRECHG_SET 0x61u
#define WS_REG_ICC_CHG_SET 0x62u
#define WS_REG_ITERM_CHG_SET 0x63u
#define WS_REG_CV_CHG_VOL_SET 0x64u
#define WS_REG_BAT_DET_CTRL 0x68u
#define WS_REG_CHGLED_SET_CTRL 0x69u
#define WS_REG_LDO_ONOFF_CTRL0 0x90u
#define WS_REG_ALDO3_VOLTAGE 0x94u
#define WS_REG_BAT_PERCENT_DATA 0xA4u

#define WS_ALDO3_3V3 ((3300u - 500u) / 100u)
#define WS_ALDO3_BIT (1u << 2)
#define WS_LOW_BAT_WARN10_SHUT5 0x55u

#define WS_PIN_SCLK 11
#define WS_PIN_MOSI 12
#define WS_PIN_CS 10
#define WS_PIN_DC 9
#define WS_PIN_RST 46
#define WS_PIN_BUSY 3

#define WS_BTN_UP 4
#define WS_BTN_MID 5
#define WS_BTN_DOWN 6

#define WS_EPD_WIDTH (CONFIG_MS_DISPLAY_WIDTH)
#define WS_EPD_HEIGHT (CONFIG_MS_DISPLAY_HEIGHT)
#define WS_EPD_ROW_BYTES (((WS_EPD_WIDTH) + 7u) / 8u)
#define WS_EPD_FB_BYTES (WS_EPD_ROW_BYTES * (WS_EPD_HEIGHT))
#define WS_EPD_BUF_BYTES (WS_EPD_FB_BYTES + MS_I1_PALETTE_BYTES)
#define WS_BUSY_TIMEOUT_MS 30000
#define WS_BTN_RELEASE_WAIT_MS 2000

static const char *TAG = "ws-397";

static i2c_master_bus_handle_t s_bus;
static i2c_master_dev_handle_t s_pmic;
static SemaphoreHandle_t s_pmic_lock;
static bool s_pmic_inited;

static spi_device_handle_t s_spi;
static bool s_spi_ready;
static bool s_panel_powered;
static esp_err_t s_flush_err = ESP_OK;
static int s_last_refresh_ms = -1;

typedef struct {
    bool inject_render_fault;
    bool lv_inited;
    lv_display_t *disp;
} ws_panel_ctx_t;

static ws_panel_ctx_t s_ctx;
/* Allocated lazily inside ws_init() after HTTPS closes and freed in ws_power_down()
 * so 304 wakes allocate 0 B of DRAM. */
static uint8_t *s_lvgl_buf;
/* Internal DMA bounce buffer so SPI3 polling transfers work cleanly when s_lvgl_buf is in PSRAM. */
static DMA_ATTR uint8_t s_spi_dma_buf[4096];

static esp_err_t pmic_read_reg_locked(uint8_t reg, uint8_t *out)
{
    return i2c_master_transmit_receive(s_pmic, &reg, 1, out, 1, WS_I2C_TIMEOUT_MS);
}

static esp_err_t pmic_write_reg_locked(uint8_t reg, uint8_t val)
{
    uint8_t out[2] = {reg, val};
    return i2c_master_transmit(s_pmic, out, sizeof(out), WS_I2C_TIMEOUT_MS);
}

static esp_err_t pmic_update_locked(uint8_t reg, uint8_t mask, uint8_t value)
{
    uint8_t cur = 0;
    ESP_RETURN_ON_ERROR(pmic_read_reg_locked(reg, &cur), TAG, "read 0x%02x", reg);
    uint8_t next = (uint8_t)((cur & (uint8_t)~mask) | (value & mask));
    return pmic_write_reg_locked(reg, next);
}

static esp_err_t pmic_set_aldo3(bool enable)
{
    if (!s_pmic_inited || s_pmic == NULL) return ESP_ERR_INVALID_STATE;
    xSemaphoreTake(s_pmic_lock, portMAX_DELAY);
    esp_err_t err = ESP_OK;
    if (enable) {
        err = pmic_write_reg_locked(WS_REG_ALDO3_VOLTAGE, WS_ALDO3_3V3);
    }
    if (err == ESP_OK) {
        err = pmic_update_locked(WS_REG_LDO_ONOFF_CTRL0, WS_ALDO3_BIT, enable ? WS_ALDO3_BIT : 0u);
    }
    xSemaphoreGive(s_pmic_lock);
    return err;
}

static esp_err_t drive_panel_pins_low(void)
{
    gpio_config_t out = {
        .pin_bit_mask = (1ULL << WS_PIN_RST) | (1ULL << WS_PIN_DC) | (1ULL << WS_PIN_CS) |
                        (1ULL << WS_PIN_MOSI) | (1ULL << WS_PIN_SCLK),
        .mode = GPIO_MODE_OUTPUT,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&out), TAG, "gpio out");
    gpio_set_level(WS_PIN_RST, 0);
    gpio_set_level(WS_PIN_DC, 0);
    gpio_set_level(WS_PIN_CS, 0);
    gpio_set_level(WS_PIN_MOSI, 0);
    gpio_set_level(WS_PIN_SCLK, 0);
    return ESP_OK;
}

static void disable_busy_pullup(void)
{
    gpio_config_t busy_off = {
        .pin_bit_mask = 1ULL << WS_PIN_BUSY,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
    };
    (void)gpio_config(&busy_off);
}

esp_err_t waveshare_397_pmic_init(void)
{
    if (s_pmic_inited) return ESP_OK;

    if (s_pmic_lock == NULL) {
        s_pmic_lock = xSemaphoreCreateMutex();
        if (s_pmic_lock == NULL) return ESP_ERR_NO_MEM;
    }

    if (s_bus == NULL) {
        i2c_master_bus_config_t bus_cfg = {
            .i2c_port = I2C_NUM_0,
            .sda_io_num = WS_PIN_I2C_SDA,
            .scl_io_num = WS_PIN_I2C_SCL,
            .clk_source = I2C_CLK_SRC_DEFAULT,
            .glitch_ignore_cnt = 7,
            .flags.enable_internal_pullup = true,
        };
        ESP_RETURN_ON_ERROR(i2c_new_master_bus(&bus_cfg, &s_bus), TAG, "i2c bus");
    }

    if (s_pmic == NULL) {
        i2c_device_config_t dev_cfg = {
            .dev_addr_length = I2C_ADDR_BIT_LEN_7,
            .device_address = WS_PMIC_ADDR,
            .scl_speed_hz = 400000,
        };
        ESP_RETURN_ON_ERROR(i2c_master_bus_add_device(s_bus, &dev_cfg, &s_pmic), TAG, "pmic dev");
    }

    xSemaphoreTake(s_pmic_lock, portMAX_DELAY);
    esp_err_t err = ESP_OK;
    /* Never modify DC1 (ESP32-S3 core rail) or AXP2101 power-off register. */
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_INPUT_VOL_LIMIT, 0x0Fu, 6u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_INPUT_CUR_LIMIT, 0x07u, 4u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_VOFF_SET, 0x07u, 0u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_IRQ_OFF_ON_LEVEL, 0x0Fu, 0x02u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_ADC_CHANNEL_CTRL, 0x1Du, 0x1Du);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_CHARGE_GAUGE_CTRL, 0x08u, 0x08u);
    if (err == ESP_OK) err = pmic_write_reg_locked(WS_REG_LOW_BAT_WARN_SET, WS_LOW_BAT_WARN10_SHUT5);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_IPRECHG_SET, 0x03u, 2u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_ICC_CHG_SET, 0x1Fu, 8u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_ITERM_CHG_SET, 0x0Fu, 1u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_CV_CHG_VOL_SET, 0x07u, 3u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_BAT_DET_CTRL, 0x01u, 1u);
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_CHGLED_SET_CTRL, 0x37u, 0x05u);
    if (err == ESP_OK) err = pmic_write_reg_locked(WS_REG_ALDO3_VOLTAGE, WS_ALDO3_3V3);
    /* Keep ALDO3 off at boot so 304 Not Modified wakes never energize the panel rail. */
    if (err == ESP_OK) err = pmic_update_locked(WS_REG_LDO_ONOFF_CTRL0, WS_ALDO3_BIT, 0u);
    if (err == ESP_OK) s_pmic_inited = true;
    xSemaphoreGive(s_pmic_lock);

    if (err == ESP_OK) {
        (void)drive_panel_pins_low();
        disable_busy_pullup();
    }
    return err;
}

static esp_err_t pmic_read_status(bool *vbus_in, int *battery_pct)
{
    if (!s_pmic_inited || s_pmic == NULL) return ESP_ERR_INVALID_STATE;
    uint8_t s1 = 0, s2 = 0, pct = 0;
    xSemaphoreTake(s_pmic_lock, portMAX_DELAY);
    esp_err_t err = pmic_read_reg_locked(WS_REG_STATUS1, &s1);
    if (err == ESP_OK) err = pmic_read_reg_locked(WS_REG_STATUS2, &s2);
    if (err == ESP_OK) err = pmic_read_reg_locked(WS_REG_BAT_PERCENT_DATA, &pct);
    xSemaphoreGive(s_pmic_lock);
    if (err != ESP_OK) return err;

    if (vbus_in != NULL) {
        *vbus_in = ((s2 & 0x08u) == 0u) && ((s1 & 0x20u) != 0u);
    }
    if (battery_pct != NULL) {
        if ((s1 & 0x08u) == 0u) {
            *battery_pct = -1;
        } else {
            *battery_pct = pct > 100u ? 100 : (int)pct;
        }
    }
    return ESP_OK;
}

bool waveshare_397_vbus_in(void)
{
    bool vbus = true;
    if (pmic_read_status(&vbus, NULL) != ESP_OK) return true;
    return vbus;
}

int waveshare_397_battery_pct(void)
{
    int pct = -1;
    if (pmic_read_status(NULL, &pct) != ESP_OK) return -1;
    return pct;
}

static esp_err_t spi_write(const uint8_t *buf, size_t len)
{
    for (size_t i = 0; i < len;) {
        size_t rem = len - i;
        size_t n = rem < sizeof(s_spi_dma_buf) ? rem : sizeof(s_spi_dma_buf);
        memcpy(s_spi_dma_buf, buf + i, n);
        spi_transaction_t t = {.length = n * 8u, .tx_buffer = s_spi_dma_buf};
        ESP_RETURN_ON_ERROR(spi_device_polling_transmit(s_spi, &t), TAG, "spi tx");
        i += n;
    }
    return ESP_OK;
}

static esp_err_t cmd_bytes(uint8_t c, const uint8_t *d, size_t len)
{
    gpio_set_level(WS_PIN_DC, 0);
    ESP_RETURN_ON_ERROR(spi_write(&c, 1u), TAG, "cmd 0x%02x", c);
    if (len > 0u) {
        gpio_set_level(WS_PIN_DC, 1);
        ESP_RETURN_ON_ERROR(spi_write(d, len), TAG, "data 0x%02x", c);
    }
    return ESP_OK;
}

#define WS_CMD(c) ESP_RETURN_ON_ERROR(cmd_bytes((c), NULL, 0u), TAG, "cmd")
#define WS_CMD_DATA(c, ...)                                                     \
    ESP_RETURN_ON_ERROR(                                                        \
        cmd_bytes((c), (const uint8_t[]){__VA_ARGS__},                          \
                  sizeof((const uint8_t[]){__VA_ARGS__})),                      \
        TAG, "cmd_data")

static esp_err_t wait_idle(void)
{
    vTaskDelay(pdMS_TO_TICKS(20));
    for (int waited = 0; gpio_get_level(WS_PIN_BUSY); waited += 20) {
        if (waited >= WS_BUSY_TIMEOUT_MS) {
            ESP_LOGE(TAG, "panel busy timeout (%d ms)", waited);
            return ESP_ERR_TIMEOUT;
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    return ESP_OK;
}

static esp_err_t hw_reset(void)
{
    gpio_set_level(WS_PIN_RST, 1);
    vTaskDelay(pdMS_TO_TICKS(50));
    gpio_set_level(WS_PIN_RST, 0);
    /* 20 ms guarantees >= 1 full 10 ms FreeRTOS tick low so SSD1677 exits 0x10 0x01 sleep. */
    vTaskDelay(pdMS_TO_TICKS(20));
    gpio_set_level(WS_PIN_RST, 1);
    vTaskDelay(pdMS_TO_TICKS(50));
    return wait_idle();
}

static esp_err_t epd_show_full(const uint8_t *fb)
{
    ESP_RETURN_ON_ERROR(hw_reset(), TAG, "hw reset");
    WS_CMD(0x12);
    ESP_RETURN_ON_ERROR(wait_idle(), TAG, "swreset");

    WS_CMD_DATA(0x18, 0x80);
    WS_CMD_DATA(0x0C, 0xAE, 0xC7, 0xC3, 0xC0, 0x80);
    WS_CMD_DATA(0x01, (WS_EPD_HEIGHT - 1) % 256, (WS_EPD_HEIGHT - 1) / 256, 0x02);
    WS_CMD_DATA(0x11, 0x01);
    WS_CMD_DATA(0x3C, 0x01);
    WS_CMD_DATA(0x44, 0x00, 0x00, (WS_EPD_WIDTH - 1) % 256, (WS_EPD_WIDTH - 1) / 256);
    WS_CMD_DATA(0x45, (WS_EPD_HEIGHT - 1) % 256, (WS_EPD_HEIGHT - 1) / 256, 0x00, 0x00);
    WS_CMD_DATA(0x4E, 0x00, 0x00);
    WS_CMD_DATA(0x4F, 0x00, 0x00);
    ESP_RETURN_ON_ERROR(wait_idle(), TAG, "setup");

    ESP_RETURN_ON_ERROR(cmd_bytes(0x24, fb, WS_EPD_FB_BYTES), TAG, "ram 0x24");
    ESP_RETURN_ON_ERROR(cmd_bytes(0x26, fb, WS_EPD_FB_BYTES), TAG, "ram 0x26");

    WS_CMD_DATA(0x22, 0xF7);
    WS_CMD(0x20);
    ESP_RETURN_ON_ERROR(wait_idle(), TAG, "refresh");

    WS_CMD_DATA(0x10, 0x01);
    vTaskDelay(pdMS_TO_TICKS(20));
    return ESP_OK;
}

static void normalize_i1_polarity(const uint8_t *palette8, uint8_t *fb, size_t fb_size)
{
    if (palette8[1] > palette8[5]) {
        for (size_t i = 0; i < fb_size; i++) {
            fb[i] = (uint8_t)(fb[i] ^ 0xFFu);
        }
    }
}

static void ws_flush_cb(lv_display_t *disp, const lv_area_t *area, uint8_t *px_map)
{
    (void)area;
    uint8_t *fb = px_map + MS_I1_PALETTE_BYTES;
    normalize_i1_polarity(px_map, fb, WS_EPD_FB_BYTES);
    int64_t t0 = esp_timer_get_time();
    s_flush_err = epd_show_full(fb);
    s_last_refresh_ms = (int)((esp_timer_get_time() - t0) / 1000LL);
    ESP_LOGI(TAG, "epd_flush rc=%s refresh_ms=%d", esp_err_to_name(s_flush_err), s_last_refresh_ms);
    lv_display_flush_ready(disp);
}

static void ws_power_down(void *ctx);

static int ws_init(void *ctx)
{
    ws_panel_ctx_t *p = (ws_panel_ctx_t *)ctx;
    esp_err_t err = waveshare_397_pmic_init();
    if (err != ESP_OK) {
        (void)ff_logf('E', "ws_init fail pmic=%s", esp_err_to_name(err));
        return -1;
    }

    if (!p->lv_inited) {
        lv_init();
        p->lv_inited = true;
    }
    if (s_lvgl_buf == NULL) {
        s_lvgl_buf = (uint8_t *)heap_caps_aligned_calloc(
            8u, 1u, WS_EPD_BUF_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (s_lvgl_buf == NULL) {
            s_lvgl_buf = (uint8_t *)heap_caps_aligned_calloc(
                8u, 1u, WS_EPD_BUF_BYTES, MALLOC_CAP_8BIT);
        }
        if (s_lvgl_buf == NULL) {
            unsigned free_int =
                (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
            unsigned largest = (unsigned)heap_caps_get_largest_free_block(
                MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
            ESP_LOGE(TAG, "epd_init OOM need=%u free=%u largest=%u",
                     (unsigned)WS_EPD_BUF_BYTES, free_int, largest);
            (void)ff_logf('E', "ws_init fail oom need=%u ih=%u lb=%u",
                          (unsigned)WS_EPD_BUF_BYTES, free_int, largest);
            return -1;
        }
    }
    if (p->disp == NULL) {
        p->disp = lv_display_create(WS_EPD_WIDTH, WS_EPD_HEIGHT);
        if (p->disp == NULL) {
            (void)ff_logf('E', "ws_init fail lv_display_create");
            ws_power_down(p);
            return -1;
        }
        lv_display_set_color_format(p->disp, LV_COLOR_FORMAT_I1);
        lv_display_set_buffers(p->disp, s_lvgl_buf, NULL, WS_EPD_BUF_BYTES,
                               LV_DISPLAY_RENDER_MODE_FULL);
        lv_display_set_flush_cb(p->disp, ws_flush_cb);
    }

    if ((err = drive_panel_pins_low()) != ESP_OK) {
        (void)ff_logf('E', "ws_init fail pins=%s", esp_err_to_name(err));
        ws_power_down(p);
        return -1;
    }
    gpio_config_t in = {
        .pin_bit_mask = 1ULL << WS_PIN_BUSY,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    if ((err = gpio_config(&in)) != ESP_OK) {
        (void)ff_logf('E', "ws_init fail busy=%s", esp_err_to_name(err));
        ws_power_down(p);
        return -1;
    }
    if ((err = pmic_set_aldo3(false)) != ESP_OK) {
        (void)ff_logf('E', "ws_init fail aldo3_off=%s", esp_err_to_name(err));
        ws_power_down(p);
        return -1;
    }
    vTaskDelay(pdMS_TO_TICKS(200));
    if ((err = pmic_set_aldo3(true)) != ESP_OK) {
        (void)ff_logf('E', "ws_init fail aldo3_on=%s", esp_err_to_name(err));
        ws_power_down(p);
        return -1;
    }
    vTaskDelay(pdMS_TO_TICKS(100));
    s_panel_powered = true;

    gpio_set_level(WS_PIN_CS, 0);
    gpio_set_level(WS_PIN_RST, 1);

    if (!s_spi_ready) {
        spi_bus_config_t bus = {
            .mosi_io_num = WS_PIN_MOSI,
            .miso_io_num = -1,
            .sclk_io_num = WS_PIN_SCLK,
            .quadwp_io_num = -1,
            .quadhd_io_num = -1,
            .max_transfer_sz = 4096,
        };
        if ((err = spi_bus_initialize(SPI3_HOST, &bus, SPI_DMA_CH_AUTO)) != ESP_OK) {
            (void)ff_logf('E', "ws_init fail spi_init=%s", esp_err_to_name(err));
            ws_power_down(p);
            return -1;
        }
        spi_device_interface_config_t dev = {
            .clock_speed_hz = 20 * 1000 * 1000,
            .mode = 0,
            .spics_io_num = -1,
            .queue_size = 1,
        };
        if ((err = spi_bus_add_device(SPI3_HOST, &dev, &s_spi)) != ESP_OK) {
            (void)ff_logf('E', "ws_init fail spi_dev=%s", esp_err_to_name(err));
            (void)spi_bus_free(SPI3_HOST);
            ws_power_down(p);
            return -1;
        }
        s_spi_ready = true;
    }

    ESP_LOGI(TAG, "ALDO3=ON epd_init free_int=%u largest=%u",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    return 0;
}

static int ws_render(void *ctx, const ms_surface_t *surface, bool stale)
{
    ws_panel_ctx_t *p = (ws_panel_ctx_t *)ctx;
    if (p->inject_render_fault) {
        ESP_LOGE(TAG, "fault injected: ui_render_fault");
        return -1;
    }
    lv_obj_t *scr = lv_screen_active();
    lv_obj_clean(scr);
    ms_display_cfg_t dcfg = {
        .width = WS_EPD_WIDTH,
        .height = WS_EPD_HEIGHT,
        .title_font = &lv_font_montserrat_24,
        .body_font = ms_lvgl_default_body_font(),
        .meta_font = &lv_font_montserrat_20,
    };
    ms_lvgl_ui_t ui;
    if (!ms_lvgl_render_surface(scr, surface, stale, &dcfg, &ui)) {
        (void)ff_logf('E', "ws_render fail lvgl");
        return -1;
    }
    s_flush_err = ESP_OK;
    lv_refr_now(p->disp);
    ms_lvgl_ui_destroy(&ui);
    if (s_flush_err != ESP_OK) {
        (void)ff_logf('E', "ws_render fail flush=%s", esp_err_to_name(s_flush_err));
        return -1;
    }
    return 0;
}

static void ws_power_down(void *ctx)
{
    ws_panel_ctx_t *p = (ws_panel_ctx_t *)ctx;
    if (p != NULL && p->disp != NULL) {
        lv_display_delete(p->disp);
        p->disp = NULL;
    }
    if (s_lvgl_buf != NULL) {
        heap_caps_free(s_lvgl_buf);
        s_lvgl_buf = NULL;
    }
    if (s_spi_ready) {
        if (s_spi != NULL) {
            (void)spi_bus_remove_device(s_spi);
            s_spi = NULL;
        }
        (void)spi_bus_free(SPI3_HOST);
        s_spi_ready = false;
    }
    (void)drive_panel_pins_low();
    /* Disable GPIO 3 internal pull-up before cutting ALDO3 to prevent ~60 uA ESD leakage. */
    disable_busy_pullup();
    if (s_panel_powered) {
        (void)pmic_set_aldo3(false);
        s_panel_powered = false;
    }
    ESP_LOGI(TAG, "ALDO3=OFF epd_power_down");
}

void waveshare_397_panel_port(ms_panel_port_t *out_port, bool inject_render_fault)
{
    s_ctx.inject_render_fault = inject_render_fault;
    out_port->init = ws_init;
    out_port->render = ws_render;
    out_port->power_down = ws_power_down;
    out_port->ctx = &s_ctx;
}

int waveshare_397_last_refresh_ms(void)
{
    return s_last_refresh_ms;
}

void waveshare_397_reclaim_wake_gpios(void)
{
    const gpio_num_t pins[3] = {
        (gpio_num_t)WS_BTN_UP,
        (gpio_num_t)WS_BTN_MID,
        (gpio_num_t)WS_BTN_DOWN,
    };
    for (int i = 0; i < 3; i++) {
        (void)rtc_gpio_deinit(pins[i]);
    }
    gpio_config_t cfg = {
        .pin_bit_mask = (1ULL << WS_BTN_UP) | (1ULL << WS_BTN_MID) | (1ULL << WS_BTN_DOWN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    (void)gpio_config(&cfg);
}

bool waveshare_397_any_rotary_pressed(void)
{
    return gpio_get_level((gpio_num_t)WS_BTN_UP) == 0 ||
           gpio_get_level((gpio_num_t)WS_BTN_MID) == 0 ||
           gpio_get_level((gpio_num_t)WS_BTN_DOWN) == 0;
}

void waveshare_397_enter_deep_sleep(uint32_t wake_s)
{
    (void)drive_panel_pins_low();
    disable_busy_pullup();
    if (s_pmic_inited) {
        (void)pmic_set_aldo3(false);
        s_panel_powered = false;
    }

    for (int waited = 0; waited < WS_BTN_RELEASE_WAIT_MS; waited += 20) {
        if (!waveshare_397_any_rotary_pressed()) {
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }

    const gpio_num_t wake_pins[3] = {
        (gpio_num_t)WS_BTN_UP,
        (gpio_num_t)WS_BTN_MID,
        (gpio_num_t)WS_BTN_DOWN,
    };
    for (int i = 0; i < 3; i++) {
        (void)rtc_gpio_init(wake_pins[i]);
        (void)rtc_gpio_set_direction(wake_pins[i], RTC_GPIO_MODE_INPUT_ONLY);
        (void)rtc_gpio_pullup_en(wake_pins[i]);
        (void)rtc_gpio_pulldown_dis(wake_pins[i]);
    }

    const uint64_t wake_mask = (1ULL << WS_BTN_UP) | (1ULL << WS_BTN_MID) |
                               (1ULL << WS_BTN_DOWN);
    (void)esp_sleep_enable_ext1_wakeup_io(wake_mask, ESP_EXT1_WAKEUP_ANY_LOW);
    if (wake_s > 0u) {
        (void)esp_sleep_enable_timer_wakeup((uint64_t)wake_s * 1000000ULL);
    }
    ESP_LOGI(TAG, "entering deep sleep wake_s=%lu", (unsigned long)wake_s);
    (void)esp_wifi_stop();
    esp_deep_sleep_start();
}

#else

esp_err_t waveshare_397_pmic_init(void) { return ESP_ERR_NOT_SUPPORTED; }
bool waveshare_397_vbus_in(void) { return true; }
int waveshare_397_battery_pct(void) { return -1; }
void waveshare_397_panel_port(ms_panel_port_t *out_port, bool inject_render_fault)
{
    (void)out_port;
    (void)inject_render_fault;
}
int waveshare_397_last_refresh_ms(void) { return -1; }
void waveshare_397_reclaim_wake_gpios(void) {}
bool waveshare_397_any_rotary_pressed(void) { return false; }
void waveshare_397_enter_deep_sleep(uint32_t wake_s) { (void)wake_s; }

#endif
