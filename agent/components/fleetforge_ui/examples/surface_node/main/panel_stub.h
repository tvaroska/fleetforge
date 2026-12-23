/* Panel & fault-injection stub Port for the surface_node ESP-IDF example. */
#pragma once

#include "ff_ms_wake.h"

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

void surface_panel_stub_port(ms_panel_port_t *out_port, bool inject_render_fault);

#ifdef __cplusplus
}
#endif
