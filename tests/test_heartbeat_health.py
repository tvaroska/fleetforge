"""R4-fw-1 — `up/hb` carries `min_free_heap`, and `boot_ok` means "the confirm path has run".

`spec/device-protocol.md` -> `up/hb`: the example is the contract, keys in its order.
`min_free_heap` is `esp_get_minimum_free_heap_size()` (the low-water mark since boot) beside
`free_heap`; `boot_ok` is false only while otadata says `ESP_OTA_IMG_PENDING_VERIFY`, read
on every heartbeat. No host test can run the C, so these read it as text, against the spec
example, the way `test_reset_reason.py` does. One builder (`ff_identity_heartbeat_json`)
serves the agent, the ESP-IDF example and the Arduino library. The simulator's
`boot_ok` session behaviour is in `tests/test_simulator.py`.
"""

from __future__ import annotations

import ctypes
import json
import re
import shutil
import subprocess
from pathlib import Path

from fleetforge.ingestor.protocol import HeartbeatPayload, decode
from fleetforge.simulator.device import DeviceIdentity
from tests.agent_src import COMPONENT_SRC, extract_c_function, read_c_family
from tests.agent_test_helpers import (
    DEVICE_PROTOCOL,
    _code,
    _function_body,
)
from tests.agent_test_helpers import (
    spec_hb_example as spec_hb_example,
)
from tests.agent_test_helpers import (
    spec_hb_keys as spec_hb_keys,
)

HB_TOPIC = "ff/v1/d/a4cf12b3de90/up/hb"


def _spec_hb_example_text() -> str:
    """The raw JSON of the first ```json fence under the spec's `up/hb` heading."""
    text = DEVICE_PROTOCOL.read_text()
    start = text.index("### `up/hb` — heartbeat")
    fence = text.index("```json\n", start) + len("```json\n")
    return text[fence : text.index("```", fence)].strip()


def _heartbeat_body() -> str:
    return _function_body(_code(read_c_family("ff_identity")), "ff_identity_heartbeat_json")


def _firmware_hb_keys() -> list[str]:
    """Every key `ff_identity_heartbeat_json` emits, in source order, deduplicated."""
    keys = re.findall(
        r'append_(?:str|u32|rssi|bool)_field\([^;]*?"([a-z_]+)"',
        _heartbeat_body(),
    )
    return list(dict.fromkeys(keys))


def test_the_spec_example_has_min_free_heap_and_boot_ok() -> None:
    example = spec_hb_example()
    min_free_heap = example.get("min_free_heap")
    largest_free_block = example.get("largest_free_block")
    free_heap = example.get("free_heap")
    assert isinstance(min_free_heap, int) and not isinstance(min_free_heap, bool)
    assert isinstance(largest_free_block, int) and not isinstance(largest_free_block, bool)
    assert isinstance(free_heap, int)
    assert min_free_heap <= free_heap, "a low-water mark above the current free heap"
    assert largest_free_block <= free_heap, "largest contiguous block above total free heap"
    assert isinstance(example.get("boot_ok"), bool)


def test_the_firmware_builds_exactly_the_spec_keys() -> None:
    assert _firmware_hb_keys() == spec_hb_keys()


def test_min_free_heap_is_the_idf_low_water_mark() -> None:
    lines = [line for line in _heartbeat_body().splitlines() if '"min_free_heap"' in line]
    assert len(lines) == 1
    assert "esp_get_minimum_free_heap_size()" in lines[0]


def test_largest_free_block_reads_internal_dram_caps() -> None:
    """M2 F-2: `largest_free_block` reads byte-addressable internal DRAM (`MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT`)."""
    lines = [line for line in _heartbeat_body().splitlines() if '"largest_free_block"' in line]
    assert len(lines) == 1
    assert "heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)" in lines[0]


def test_heartbeat_uses_zero_cjson_and_static_task_allocation() -> None:
    """M2 F-3: zero `cJSON`/heap churn in steady-state heartbeats, static internal-DRAM tasks."""
    hb = _heartbeat_body()
    assert "cJSON" not in hb
    assert "malloc" not in hb
    assert "free(" not in hb

    for rel in ("ff_mqtt_pub.c", "ff_log.c", "ff_ota.c", "ff_sec.c", "ff_telemetry.c"):
        code = _code(COMPONENT_SRC / rel)
        assert code.count("xTaskCreateStatic(") == 1, rel
        assert re.search(r"\bxTaskCreate\(", code) is None, rel
        assert "MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT" in code, rel

    mqtt_pub = _code(COMPONENT_SRC / "ff_mqtt_pub.c")
    assert "FF_HEARTBEAT_JSON_MAX" in mqtt_pub
    assert "static char s_hb_payload[" in mqtt_pub


def test_boot_ok_is_read_per_heartbeat() -> None:
    """False only for PENDING_VERIFY, read fresh each beat, never cached at boot.

    A cached value (like `reset_reason`'s) would report false for the whole life of an OTA
    boot that confirmed; also treating `ESP_OTA_IMG_NEW` as not-ok would make an image on a
    rollback-less bootloader a permanent false alarm (DECISIONS 2026-10-15, R4-fw-1).
    """
    source = _code(read_c_family("ff_identity"))
    hb = _heartbeat_body()
    assert re.search(r'append_bool_field\([^;]*?"boot_ok",\s*boot_ok\(\)\)', hb)

    predicate = _function_body(source, "boot_ok")
    assert "esp_ota_get_state_partition(" in predicate
    states = set(re.findall(r"\bESP_OTA_IMG_[A-Z_]+\b", predicate))
    # UNDEFINED is only the initialiser for a failed read; the comparison is PENDING_VERIFY.
    assert states <= {"ESP_OTA_IMG_UNDEFINED", "ESP_OTA_IMG_PENDING_VERIFY"}
    assert re.search(r"return\s+state\s*!=\s*ESP_OTA_IMG_PENDING_VERIFY\s*;", predicate)
    assert "ESP_OTA_IMG_NEW" not in predicate

    # No file-scope cache of the answer: nothing static is named like it.
    assert not re.search(r"\bstatic\s+(?:volatile\s+)?bool\s+s_\w*boot\w*", source)
    assert not re.search(r"\bs_boot_ok\b", source)


def test_the_simulator_sends_exactly_the_spec_keys() -> None:
    body = DeviceIdentity(device_id="a4cf12b3de90").heartbeat(41)
    assert list(body) == spec_hb_keys()
    min_free_heap, free_heap = body["min_free_heap"], body["free_heap"]
    assert isinstance(min_free_heap, int) and isinstance(free_heap, int)
    assert 0 < min_free_heap <= free_heap
    assert body["boot_ok"] is True
    assert DeviceIdentity(device_id="a4cf12b3de90").heartbeat(41, boot_ok=False)["boot_ok"] is False


def test_the_ingestor_reads_the_spec_example() -> None:
    """Additive is harmless server-side: the example still decodes and keeps fw_version."""
    payload = decode(HeartbeatPayload, HB_TOPIC, _spec_hb_example_text().encode())
    assert payload is not None
    assert payload.fw_version == spec_hb_example()["fw_version"]
    assert payload.largest_free_block == spec_hb_example()["largest_free_block"]


def test_c_heartbeat_formatter_emits_valid_json_and_handles_truncation(tmp_path: Path) -> None:
    """Host-`gcc` verification of zero-heap `ff_identity_heartbeat_json` (`F-2` / `F-3`)."""
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc is required to verify ff_identity_heartbeat_json"
    identity_raw = read_c_family("ff_identity")
    extracted = "\n".join(
        extract_c_function(identity_raw, name)
        for name in (
            "append_raw",
            "append_key",
            "append_str_field",
            "append_u32_field",
            "append_rssi_field",
            "append_bool_field",
            "ff_identity_heartbeat_json",
        )
    )
    harness_c = f"""
#include <inttypes.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define MALLOC_CAP_INTERNAL 1
#define MALLOC_CAP_8BIT 2

static const char *g_fw = "1.4.2";
static bool g_have_rssi = true;
static int g_rssi = -61;
static uint32_t g_free_heap = 142000U;
static uint32_t g_min_heap = 98000U;
static size_t g_largest_block = 65536U;
static bool g_boot_ok = true;

static const char *ff_identity_fw_version(void) {{ return g_fw; }}
static bool ff_net_rssi(int *out) {{
    if (!g_have_rssi) return false;
    *out = g_rssi;
    return true;
}}
static uint32_t esp_get_free_heap_size(void) {{ return g_free_heap; }}
static uint32_t esp_get_minimum_free_heap_size(void) {{ return g_min_heap; }}
static size_t heap_caps_get_largest_free_block(uint32_t caps) {{
    return (caps == (MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)) ? g_largest_block : 0U;
}}
static bool boot_ok(void) {{ return g_boot_ok; }}

{extracted}

int run_hb(const char *fw, bool have_rssi, int rssi, uint32_t free_heap, uint32_t min_heap,
           size_t largest_block, bool ok, uint32_t uptime_s, char *out, size_t cap) {{
    g_fw = fw;
    g_have_rssi = have_rssi;
    g_rssi = rssi;
    g_free_heap = free_heap;
    g_min_heap = min_heap;
    g_largest_block = largest_block;
    g_boot_ok = ok;
    return ff_identity_heartbeat_json(uptime_s, out, cap);
}}
"""
    so_path = tmp_path / "libff_hb.so"
    proc = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wframe-larger-than=1024",
            "-shared",
            "-fPIC",
            "-x",
            "c",
            "-",
            "-o",
            str(so_path),
        ],
        input=harness_c.encode("utf-8"),
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

    lib = ctypes.CDLL(str(so_path))
    lib.run_hb.argtypes = [
        ctypes.c_char_p,
        ctypes.c_bool,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_size_t,
        ctypes.c_bool,
        ctypes.c_uint32,
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.run_hb.restype = ctypes.c_int

    buf = ctypes.create_string_buffer(384)
    rc = lib.run_hb(b"1.4.2", True, -61, 142000, 98000, 65536, True, 81234, buf, 384)
    assert rc == len(buf.value)
    assert buf.value.decode("utf-8") == _spec_hb_example_text()

    # Ethernet (`rssi: null`), unconfirmed OTA (`boot_ok: false`), and JSON escaping in fw_version.
    rc2 = lib.run_hb(b'2.0"\\a\n', False, 0, 120000, 88000, 32768, False, 12, buf, 384)
    assert rc2 == len(buf.value)
    parsed = json.loads(buf.value.decode("utf-8"))
    assert parsed == {
        "fw_version": '2.0"\\a\n',
        "uptime_s": 12,
        "rssi": None,
        "free_heap": 120000,
        "min_free_heap": 88000,
        "largest_free_block": 32768,
        "boot_ok": False,
    }
    assert list(parsed) == spec_hb_keys()

    # Undersized buffer fails closed with -1 and clears output.
    small = ctypes.create_string_buffer(32)
    assert lib.run_hb(b"1.4.2", True, -61, 142000, 98000, 65536, True, 81234, small, 32) == -1
    assert small.value == b""
