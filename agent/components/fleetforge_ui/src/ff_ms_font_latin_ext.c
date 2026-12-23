#include "ff_ms_display.h"

#include <stddef.h>

#if defined(CONFIG_MS_ENABLE_LVGL) || defined(FF_MS_HOST_LVGL_STUB)

static const lv_font_t *s_body_font_override;

#if defined(CONFIG_MS_FONT_LATIN_EXT) && CONFIG_MS_FONT_LATIN_EXT && \
    defined(CONFIG_MS_FONT_LATIN_EXT_CUSTOM) && CONFIG_MS_FONT_LATIN_EXT_CUSTOM
extern const lv_font_t ms_font_montserrat_latin_ext_20;
#endif

void ms_lvgl_set_body_font(const lv_font_t *font)
{
    s_body_font_override = font;
}

const lv_font_t *ms_lvgl_default_body_font(void)
{
    if (s_body_font_override != NULL) {
        return s_body_font_override;
    }
#if defined(CONFIG_MS_FONT_LATIN_EXT) && CONFIG_MS_FONT_LATIN_EXT && \
    defined(CONFIG_MS_FONT_LATIN_EXT_CUSTOM) && CONFIG_MS_FONT_LATIN_EXT_CUSTOM
    return &ms_font_montserrat_latin_ext_20;
#elif defined(CONFIG_LV_FONT_MONTSERRAT_20) && CONFIG_LV_FONT_MONTSERRAT_20
    return &lv_font_montserrat_20;
#else
    return LV_FONT_DEFAULT;
#endif
}

#else
typedef int ff_ms_font_latin_ext_disabled_tu_t;
#endif /* CONFIG_MS_ENABLE_LVGL || FF_MS_HOST_LVGL_STUB */
