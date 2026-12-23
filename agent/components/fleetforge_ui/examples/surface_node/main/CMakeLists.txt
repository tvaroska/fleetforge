idf_component_register(SRCS "main.c"
                            "panel_stub.c"
                            "panel_waveshare_397.c"
                            "../../../../fleetforge/examples/basic_idf/main/fleetforge_start.c"
                       INCLUDE_DIRS "."
                                    "../../../../fleetforge/examples/basic_idf/main"
                       REQUIRES fleetforge
                                fleetforge_ui
                                esp_driver_gpio
                                esp_driver_i2c
                                esp_driver_spi
                                esp_event
                                esp_hw_support
                                esp_netif
                                esp_system
                                esp_timer
                                esp_wifi
                                nvs_flash
                                app_update)

idf_component_optional_requires(PRIVATE lvgl lvgl__lvgl)

target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra)
set_source_files_properties(main.c panel_stub.c panel_waveshare_397.c PROPERTIES COMPILE_OPTIONS "-Werror")
