# Opt-in MicroSurface v1 C11 parser and HTTPS ETag/idempotent action client (`UI-4`).
# Excluded from stock `agent/` builds via `EXCLUDE_COMPONENTS` in `agent/CMakeLists.txt`
# so stock OTA/drone images incur zero flash or RAM overhead.

idf_component_register(SRCS "src/ff_micro_surface_json.c"
                            "src/ff_micro_surface.c"
                            "src/ff_micro_surface_http.c"
                       INCLUDE_DIRS "include"
                       PRIV_INCLUDE_DIRS "src")

target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Werror -Wframe-larger-than=1024)
