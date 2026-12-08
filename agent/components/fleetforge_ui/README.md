# `fleetforge_ui` — Opt-In MicroSurface v1 C11 Client (`UI-4`)

Standalone ESP-IDF sibling component providing a zero-allocation RFC 8259 `MicroSurface v1`
parser (`ff_micro_surface.h`) and an HTTPS `If-None-Match` (`304`) + idempotent action retry
client (`ff_micro_surface_http.h`).

Stock `agent/` and drone images exclude this component (`EXCLUDE_COMPONENTS` in
`agent/CMakeLists.txt`), adding zero flash or DRAM overhead unless a display firmware
explicitly pulls `agent/components/fleetforge_ui`.
