# Runbook — Sleepy Surface Power, Flash Size & 8 MB Profile (`UI-5`, `UI-6`, `UI-9`)

Covers ESP-IDF container size verification, QEMU `UI-9` self-test fault injection, bench
coulomb profiling on `ESP32-S3` e-ink hardware, and adopting the Gen-2 `ab-8m-ui-v1`
(`>=8 MB` Flash) offline snapshot + Latin-Extended font profile.

Related build and QEMU recipes: [agent-build.md](agent-build.md) · [agent-qemu.md](agent-qemu.md).

## 1. Container Build & `idf.py size` Gate (`ab-4m-v1` vs `8 MB` Profiles)

Build [`examples/surface_node/`](../../agent/components/fleetforge_ui/examples/surface_node/CMakeLists.txt)
inside the pinned `espressif/idf:v5.5.5` toolchain container (`ota_0` limit on `ab-4m-v1`
is `1,966,080` B; require `>= 200 KB` headroom on 4 MB e-ink builds):

```bash
IDF_IMG="espressif/idf:v5.5.5"
SURF_DIR="agent/components/fleetforge_ui/examples/surface_node"

# 1. Gen-1 4 MB e-ink (ab-4m-v1, SSD1677 I1 + rotary)
docker run --rm -v "$PWD:/work" -w "/work/$SURF_DIR" "$IDF_IMG" \
  bash -lc 'rm -rf build sdkconfig && idf.py -DIDF_TARGET=esp32s3 -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.defaults.esp32s3;../../profiles/sdkconfig.eink-4m" build size'

# 2. Gen-2 8 MB e-ink offline (ab-8m-ui-v1 + LittleFS + Latin-Extended)
docker run --rm -v "$PWD:/work" -w "/work/$SURF_DIR" "$IDF_IMG" \
  bash -lc 'set -euo pipefail; trap "rm -f partitions-8m-ui.csv" EXIT; rm -rf build sdkconfig && cp ../../profiles/partitions-8m-ui.csv . && idf.py -DIDF_TARGET=esp32s3 -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.defaults.esp32s3;../../profiles/sdkconfig.eink-8m-offline" build size'

# 3. Gen-2 8 MB PSRAM touch LCD (ab-8m-ui-v1 + lv_chart)
docker run --rm -v "$PWD:/work" -w "/work/$SURF_DIR" "$IDF_IMG" \
  bash -lc 'set -euo pipefail; trap "rm -f partitions-8m-ui.csv" EXIT; rm -rf build sdkconfig && cp ../../profiles/partitions-8m-ui.csv . && idf.py -DIDF_TARGET=esp32s3 -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.defaults.esp32s3;../../profiles/sdkconfig.lcd-8m" build size'

# 4. QEMU esp32 fault-injection build (UI-9: mode 1=payload, 2=stale, 3=render)
docker run --rm -v "$PWD:/work" -w "/work/$SURF_DIR" "$IDF_IMG" \
  bash -lc 'rm -rf build sdkconfig && printf "CONFIG_MS_FAULT_INJECT_MODE=3\n" > /tmp/fi.cfg && idf.py -DIDF_TARGET=esp32 -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.defaults.esp32;/tmp/fi.cfg" build size'

# 5. Waveshare ESP32-S3-ePaper-3.97 reversible OTA bench build (UI-6-hw / UI-9-hw)
docker run --rm -v "$PWD:/work" -w "/work/$SURF_DIR" "$IDF_IMG" \
  bash -lc 'rm -rf build sdkconfig && idf.py -DIDF_TARGET=esp32s3 -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.defaults.esp32s3;../../profiles/sdkconfig.waveshare-397-bench" build size'
```

### Measured Size & `ota_0` Headroom

Measured 2026-12-23 in `espressif/idf:v5.5.5@sha256:a9231d0697ab8f7517cc072e93b7c83e04907bfbfba80b6440d7dbbf90665cf2`
with `lvgl/lvgl` `9.6.1` (`CONFIG_LV_MEM_SIZE=65536`) and `joltwallet/littlefs` `1.23.4`:

| Profile | Target | Layout | `app.bin` Size (B) | `ota_0` Slot (B) | Free Headroom (B) | Static Internal DRAM/DIRAM Free (B) | Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `sdkconfig.eink-4m` | `esp32s3` | `ab-4m-v1` | `1,346,848` | `1,966,080` | `619,232` (`31.5%`) | `138,169` / `341,760` (`DIRAM`) | `PASS` (`>= 204,800 B`) |
| `sdkconfig.waveshare-397-bench` | `esp32s3` | `ab-4m-v1` | `1,449,888` | `1,966,080` | `516,192` (`26.3%`) | `114,349` / `341,760` (`DIRAM` + `8 MB` Octal PSRAM) | `PASS` (`>= 204,800 B`) |
| `sdkconfig.eink-8m-offline` | `esp32s3` | `ab-8m-ui-v1` | `1,381,008` | `3,145,728` | `1,764,720` (`56.1%`) | `138,025` / `341,760` (`DIRAM`) | `PASS` |
| `sdkconfig.lcd-8m` | `esp32s3` | `ab-8m-ui-v1` | `1,392,016` | `3,145,728` | `1,753,712` (`55.7%`) | `107,269` / `341,760` (`DIRAM`) | `PASS` |
| `surface_node` QEMU (`esp32`, mode 3) | `esp32` | `ab-4m-v1` | `1,368,272` | `1,966,080` | `597,808` (`30.4%`) | `46,032` / `180,736` (`DRAM`) | `PASS` (modes 1/2: `1,368,208` / `1,368,128` B) |

Notes:
- On e-ink builds, `panel_stub.c` allocates the 8-byte-aligned `48,008 B` `800x480` `I1` buffer
  (`48,000 B` bitmap + `8 B` palette) lazily via `heap_caps_aligned_calloc(..., MALLOC_CAP_8BIT)`
  inside `stub_init()` (after `ms_client_fetch()` closes the HTTPS fetch) and frees it in
  `stub_power_down()`. `304 Not Modified` wakes allocate `0 B`, and classic `esp32` no longer
  overflows `dram0_0_seg` (previously overflowed by `1,976 B` with a static `.bss` buffer).
- `idf.py size` reports static `DRAM`/`DIRAM` remaining before runtime heap allocations
  (`rx_buf` `16,384 B`, `work_surface`, Wi-Fi, mbedTLS, and the lazy `48,008 B` `I1` buffer).
  Live target-silicon validation on a Waveshare `ESP32-S3-ePaper-3.97` (`ESP32-S3R8`) showed
  that without PSRAM (`1.0.0`, `125,281 B` static DIRAM free), concurrent Wi-Fi + MQTTS +
  `CONFIG_LV_MEM_SIZE=65536` leaves `< 48,008 B` contiguous internal DRAM for the full-frame
  `I1` buffer — triggering `ui_panel_init_fault` and proving `PENDING_VERIFY` bootloader
  auto-rollback in `13.7 s`. Enabling 8 MB Octal PSRAM in `sdkconfig.waveshare-397-bench`
  (`1.0.1`) and allocating `s_lvgl_buf` with `MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT` plus a
  `4,096 B` internal `DMA_ATTR` SPI bounce buffer left `103,743–109,107 B` free internal
  8-bit DRAM (`largest_free_block = 31,744 B`) across live `200` render and `304` polls.

## 2. Adopting `partitions-8m-ui.csv` (`ab-8m-ui-v1`) via `/v1/partition-profiles`

[`partitions-8m-ui.csv`](../../agent/components/fleetforge_ui/profiles/partitions-8m-ui.csv)
is operator-adoptable and intentionally excluded from server `BUILTIN_LAYOUTS`:

| Partition | Type | SubType | Offset | Size | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `nvs` | `data` | `nvs` | `0x9000` | `0x6000` (24 KB) | Wi-Fi calibration, NVS credentials, secrets |
| `otadata` | `data` | `ota` | `0xF000` | `0x2000` (8 KB) | Bootloader A/B slot state |
| `phy_init` | `data` | `phy` | `0x11000` | `0x1000` (4 KB) | PHY init data |
| `ff_cfg` | `data` | `0x40` | `0x12000` | `0x1000` (4 KB) | Per-board flash-time `ff_cfg` blob |
| `ota_0` | `app` | `ota_0` | `0x20000` | `0x300000` (3 MiB) | Primary app slot (`<= 4 MiB` `MAX_PROFILE_SLOT_SIZE`) |
| `ota_1` | `app` | `ota_1` | `0x320000` | `0x300000` (3 MiB) | Secondary app slot |
| `storage` | `data` | `littlefs` | `0x620000` | `0x1E0000` (1.875 MiB) | Offline `MicroSurface` snapshot (`/littlefs/surface.snap`) |

- **Geometry-only SHA-256 fingerprint:** `7f3af463ed71d59c2aa35cf0fc8d52befb100c1750d83681f5f8ed1e68227fcd`
- **Slot size (`ota_slot_size`):** `3145728` bytes (`0x300000`)

Adopt on a Fleetforge server after flashing or registering:

```bash
curl -sS -X POST "$BASE/v1/partition-profiles" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "layout_id": "ab-8m-ui-v1",
    "partition_table_sha256": "7f3af463ed71d59c2aa35cf0fc8d52befb100c1750d83681f5f8ed1e68227fcd",
    "ota_slot_size": 3145728
  }'
```

### Generating the Latin-Extended Montserrat Font (`>=8 MB` Flash)

Use [`generate_latin_ext_font.sh`](../../agent/components/fleetforge_ui/profiles/generate_latin_ext_font.sh)
with `Montserrat-Medium.ttf` (`0x20-0x7F,0xA0-0x24F`, 4 bpp) and compile with
`-DCONFIG_MS_FONT_LATIN_EXT_CUSTOM=1` once the generated C file is present; without the
generated asset, `ff_ms_font_latin_ext.c` falls back cleanly to `lv_font_montserrat_20`.

## 3. Bench Coulomb Profiling Procedure (`ESP32-S3` E-Ink Hardware)

All physical silicon measurements below are **`PENDING PHYSICAL SILICON`**. Do not populate
with simulated or estimated numbers.

### Test Setup
1. Power the `ESP32-S3` e-paper board from a calibrated DC power analyzer / coulomb counter
   on the battery input (`VBAT = 3.8 V`, USB `VBUS` disconnected so `AXP2101` charges nothing).
2. Flash `sdkconfig.eink-4m` (`ab-4m-v1`) with `CONFIG_MS_FIXED_WAKE_S=7200` and a valid
   `ff_cfg` blob (`power_class=sleepy` locked immediately via `ff_set_power_class()`).
3. Verify `ALDO3` stays OFF during `304 Not Modified` timer wakes (`ALDO3=OFF`, `epd_init`
   skipped) and cycles cleanly (`ALDO3=ON` -> `2.75 s` full refresh -> `ALDO3=OFF`) on `ext1`
   button wakes (`GPIO 4/5/6`).
4. Measure at least `N = 5` consecutive cycles per wake class after initial `phy` calibration
   is cached in NVS, integrating current from `RST` release to `esp_deep_sleep()` entry.

### Wake Energy Profile (`VBAT = 3.8 V`)

| Wake Path | Radio + TLS | `ALDO3` / `SSD1677` | Awake Duration (s) | Charge per Wake (mAh) | Energy per Wake (mWh) | Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Cold boot + `fleetforge_start()` + `200` render | Wi-Fi + MQTTS + HTTPS | `ON` (`~2.75 s` full refresh) | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` |
| Timer wake + `304 Not Modified` (`If-None-Match`) | Wi-Fi + MQTTS + HTTPS `304` | `OFF` (pre-fetch ETag gate) | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` |
| `ext1` button wake + `2.75 s` full refresh | Wi-Fi + MQTTS + HTTPS `200` | `ON` (`2.75 s` full refresh) | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` |
| Deep-sleep baseline (`AXP2101` `ALDO3` off, `GPIO 3` pull-up off) | Off | `OFF` | Continuous | `PENDING PHYSICAL SILICON` (uA) | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` |

### Sleepy Schedule Matrix (`ms_sleepy_schedule_s`)

| Window | Local Hours | Fixed Wake (`wake_s`) | Expected Daily Wakes | Daily Budget (mAh) | Estimated Battery Life |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Daytime (`2h`) | `06:00–22:00` | `7200` | `8` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` |
| Quiet hours (`4h`) | `22:00–06:00` | `14400` | `2` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` |
| Interactive `ext1` presses | Anytime | On-demand | Operator-driven | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` |

## 4. `UI-9` QEMU Self-Test Fault Injection & 24h Sleepy Soak Log Template

### QEMU Fault Injection (`CONFIG_MS_FAULT_INJECT_MODE`)
1. Stage an image built with `CONFIG_MS_FAULT_INJECT_MODE=3` (render fault) via `apply: "on_command"`,
   power-cycle QEMU into `PENDING_VERIFY`, and confirm the serial log prints `ui_render_fault`
   and `ff_selftest_report(false, "ui_render_fault")` triggers immediate bootloader rollback
   without `safe_window` deadlock.
2. Repeat with `CONFIG_MS_FAULT_INJECT_MODE=1` (malformed payload) and `2` (offline stale hold)
   to verify zero panics, zero `ESP_ERROR_CHECK`/`abort`, and preserved cached ETag.

#### Measured QEMU `UI-9` Results (2026-12-23)

Executed on `qemu-system-xtensa` (`esp_develop_9.2.2_20260417`, `-machine esp32 -m 4M -no-reboot`)
with `ota_0` (`0x20000`, `seq=1`, `VALID=0x2`) holding stock `fleetforge-agent` (`1,067,136 B`)
and `ota_1` (`0x200000`, `seq=2`, `NEW=0x0` -> `PENDING_VERIFY`) holding `fleetforge_surface_node`
running standalone offline (`ff_set_offline_mode(true)` without a live MQTT broker):

| Mode | Injected Fault | `ms_wake` Outcome | `ALDO3` | Self-Test Verdict (`ALLOW_DEGRADED`) | Post-Boot `otadata` (`slot0` / `slot1`) | Next Cold Boot |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `1` | Malformed JSON (`\u0000`) | `outcome=4` (`http=5`, `parse=4`, `stale=0`) | Stayed `OFF` | `act=0 ok=1 reason=none` (confirmed) | `0x2` (`VALID`) / `0x2` (`VALID`) | Not needed (0 panics) |
| `2` | Offline transport error | `outcome=3` (`http=3`, `parse=0`, `stale=1`) | Stayed `OFF` | `act=0 ok=1 reason=none` (confirmed) | `0x2` (`VALID`) / `0x2` (`VALID`) | Not needed (0 panics) |
| `3` | Render fault | `outcome=6` (`http=0`, `parse=0`, `gen=1`) | `ON` -> `OFF` | `act=1 ok=0 reason=ui_render_fault` (rollback) | `0x2` (`VALID`) / `0x3` (`INVALID`) | Booted `0x20000` (`fleetforge-agent`) |

### 24h Sleepy Hardware Soak Log Template

#### Live USB Bench Bring-Up Observations (2026-12-23, Waveshare `ESP32-S3-ePaper-3.97`, `VBUS = 1`)

USB-powered OTA & MicroSurface checks completed on physical silicon (`VBAT` coulomb
integration, unplugged battery deep-sleep `uA`, and `24h` soak remain `PENDING PHYSICAL SILICON`):

| Build | Event | `ms_wake` Outcome | `ALDO3` | Duration / Refresh | Free Internal DRAM / Largest Block | Result |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `1.0.0` (no PSRAM) | `PENDING_VERIFY` OTA boot | `GET /surface` `200 OK`, then `ui_panel_init_fault` | Stayed `OFF` | `13.7 s` rollback | `< 48,008 B` contiguous | Auto-rolled back cleanly to prior `ota_1` slot (`UI-9` rollback verified on silicon) |
| `1.0.1` (Octal PSRAM) | `PENDING_VERIFY` OTA boot (`cold`) | `RENDERED` (`out=2`, `http=200`) | `ON -> OFF` | `awake=11.72 s` (`epd_refresh=2.313 s`) | `103,743 B` / `31,744 B` | Confirmed (`selftest passed`, `power_class=sleepy`, `expected_wake_s=7200`) |
| `1.0.1` (Octal PSRAM) | `+60 s` USB timer poll | `NOOP_304` (`out=0`, `http=304`) | `OFF` (`epd_init` skipped) | `awake=1.472 s` | `109,107 B` / `31,744 B` | Verified `304` pre-`epd_init()` gate on silicon |

#### Unplugged `VBAT` 24h Sleepy Soak Log

| Timestamp (UTC) | Boot / Wake # | Wake Cause (`timer`/`ext1`/`cold`) | `ms_wake` Outcome | `ALDO3` State | `PENDING_VERIFY` / Rollback | `VBAT` (V) | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `PENDING PHYSICAL SILICON` | `1` | `cold` | `PENDING PHYSICAL SILICON` | `ON->OFF` | `PENDING PHYSICAL SILICON` | `PENDING PHYSICAL SILICON` | Initial `24h` soak start |
| `PENDING PHYSICAL SILICON` | `2` | `timer` | `NOOP_304` expected | `OFF` | `none` | `PENDING PHYSICAL SILICON` | Verify `304` skips `epd_init` |
| `PENDING PHYSICAL SILICON` | `N` | `ext1` | `RENDERED` expected | `ON->OFF` | `none` | `PENDING PHYSICAL SILICON` | Button wake refresh |
| `PENDING PHYSICAL SILICON` | `N+1` | `ota_pending` | `RENDER_FAULT` test | `ON->OFF` | `rolled_back` expected | `PENDING PHYSICAL SILICON` | Confirm rollback never blocked |
