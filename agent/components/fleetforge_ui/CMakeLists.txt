# Opt-in MicroSurface v1 C11 parser, HTTPS ETag/action client, sleepy wake controller,
# offline cache, and LVGL 9 e-ink/LCD adapters (UI-4, UI-5, UI-6, UI-9).
# Excluded from stock `agent/` builds via `EXCLUDE_COMPONENTS` in `agent/CMakeLists.txt`.

idf_component_register(SRCS "src/ff_micro_surface_json.c"
                            "src/ff_micro_surface.c"
                            "src/ff_micro_surface_http.c"
                            "src/ff_ms_cache.c"
                            "src/ff_ms_wake.c"
                            "src/ff_ms_lvgl.c"
                            "src/ff_ms_font_latin_ext.c"
                            "src/ff_ms_esp_http.c"
                       INCLUDE_DIRS "include"
                       PRIV_INCLUDE_DIRS "src"
                       PRIV_REQUIRES esp_http_client
                                     esp-tls
                                     mbedtls
                                     esp_timer)

idf_component_optional_requires(PRIVATE lvgl lvgl__lvgl esp_littlefs joltwallet__littlefs)

target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Werror -Wframe-larger-than=1024)
