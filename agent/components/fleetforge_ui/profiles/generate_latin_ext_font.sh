#!/usr/bin/env bash
# Generate a Latin-1 + Latin Extended-A/B Montserrat LVGL 9 font C source file.
# Usage: ./generate_latin_ext_font.sh /path/to/Montserrat-Medium.ttf [size_px] [out_c_path]
set -euo pipefail

FONT_TTF="${1:?Usage: $0 <Montserrat.ttf> [size_px] [out.c]}"
SIZE_PX="${2:-20}"
OUT_C="${3:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../src" && pwd)/ms_font_montserrat_latin_ext_20.c}"

npx --yes lv_font_conv \
  --font "${FONT_TTF}" \
  --size "${SIZE_PX}" \
  --bpp 4 \
  --format lvgl \
  -r 0x20-0x7F \
  -r 0xA0-0x24F \
  --lv-include "lvgl.h" \
  -o "${OUT_C}"

echo "Generated ${OUT_C} (size=${SIZE_PX}px, ranges=0x20-0x7F,0xA0-0x24F)"
