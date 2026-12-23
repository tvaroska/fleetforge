# `fleetforge_ui` — Opt-In MicroSurface v1 C11 Client & Display Adapters (`UI-4`..`UI-6`, `UI-9`)

Standalone ESP-IDF sibling component providing:

- Zero-allocation RFC 8259 `MicroSurface v1` parser and visual comparator (`include/ff_micro_surface.h`)
- Transport-agnostic HTTPS `If-None-Match` (`304`) + idempotent action retry client (`include/ff_micro_surface_http.h`) and `esp_http_client` adapter (`include/ff_ms_esp_http.h`)
- Sleepy wake controller with `RTC_DATA_ATTR` ETag persistence, `ALDO3` pre-fetch gating, and `UI-9` self-test fault isolation (`include/ff_ms_wake.h`)
- Atomic LittleFS / POSIX offline snapshot cache (`include/ff_ms_cache.h`)
- Conditional LVGL 9 e-ink (`SSD1677` `I1` + `lv_group` rotary) and 8 MB PSRAM touch LCD (`lv_chart`) adapters (`include/ff_ms_display.h`)

Stock `agent/` and drone images exclude this component (`EXCLUDE_COMPONENTS` in `agent/CMakeLists.txt`), adding zero flash or DRAM overhead unless a display firmware explicitly pulls `agent/components/fleetforge_ui`. See [`examples/surface_node/`](examples/surface_node/CMakeLists.txt) and [`profiles/`](profiles/partitions-8m-ui.csv).
