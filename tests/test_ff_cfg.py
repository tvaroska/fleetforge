"""The `ff_cfg` blob — a cross-language contract, checked with no toolchain installed.

Three implementations have to agree about sixteen bytes: `agent/tools/ff_cfg.py` (the
writer used by the QEMU harness), `agent/components/fleetforge/src/ff_cfg.c` (the firmware reader, which no
host test can execute) and — since R0-fe-3 — `frontend/src/ffcfg.ts`, the browser
flasher's `encodeFfCfg()`, which no Python test can execute either. A disagreement is not
a test failure on this box: it is a board that boots, finds a header it does not
recognise, and idles. On a workbench that looks like dead firmware.

So this file does two different jobs:

* **behaviour**, on the Python implementation: round-trip, exact size, and every rejection
  branch (the ones that matter are the ones that keep a half-written config from being
  treated as a good one).
* **tripwires**, on the C and TypeScript sources read as *text*, plus a shared golden
  vector for the TypeScript writer. The header's constants are retyped here, never
  imported, and the field names the other two implementations use are grepped out of
  them. That is the same idiom `test_agent_partitions.py` established for the partition
  table, and it is the only way a pure-Python test can hold the other two to the contract.

`agent/tools/ff_cfg.py` is imported by path: `agent/` is not a package and must not
become one — it ships inside the ESP-IDF builder image, where `fleetforge` does not exist.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import struct
import zlib
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, cast

import pytest

from tests.agent_src import AGENT_DIR, COMPONENT_INCLUDE, COMPONENT_SRC, read_c_family
from tests.agent_test_helpers import (
    DEVICE_PROTOCOL,
    FF_CFG_C,
    FF_IDENTITY_C,
    FF_OTA_C,
    _code,
    _function_body,
    spec_hb_keys,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FF_CFG_PY = AGENT_DIR / "tools" / "ff_cfg.py"
FF_CFG_H = COMPONENT_INCLUDE / "ff_cfg.h"
FF_IDENTITY_H = COMPONENT_INCLUDE / "ff_identity.h"
# The `up/status` vocabulary is component-private since R3-fw-2 (src/, not include/).
FF_MQTT_INTERNAL_H = COMPONENT_SRC / "ff_mqtt_internal.h"
# The third implementation and the vector both writers are pinned to (R0-fe-3).
FF_CFG_TS = REPO_ROOT / "frontend" / "src" / "ffcfg.ts"
FF_CFG_VECTOR = REPO_ROOT / "frontend" / "src" / "ffcfg.vector.json"
FF_CFG_NETS_VECTOR = REPO_ROOT / "frontend" / "src" / "ffcfg.nets.vector.json"
# R5-spec-1's proposal: Patch A3 (the `cancelled` line of the up/status machine) lives here
# until the owner pastes it into the spec.
SELF_TEST_DOC = REPO_ROOT / "docs" / "features" / "self-test.md"
PATCH_A3_HEADING = "**A3, `up/status` state machine.**"

# Retyped from the format's documentation, never imported from the module under test.
# `<4sHHII` = magic, version, reserved, payload_len, crc32.
MAGIC = b"FFCF"
VERSION = 1
HEADER = struct.Struct("<4sHHII")
HEADER_SIZE = 16
PARTITION_SIZE = 4096
MAX_PAYLOAD = 4080

# A minimal, valid config: the two keys the firmware has no default for.
MINIMAL = {"api_base": "http://10.0.2.2:8080", "mqtt_uri": "mqtt://10.0.2.2:8883"}


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ff_cfg_tool", FF_CFG_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ff_cfg = _load_module()


def _blob(fields: dict[str, object] | None = None) -> bytes:
    return cast(bytes, ff_cfg.encode(dict(MINIMAL) if fields is None else fields))


class TestEncode:
    def test_is_exactly_one_partition(self) -> None:
        """A blob is flashed at an offset; anything but 4096 bytes overwrites a neighbour."""
        assert len(_blob()) == PARTITION_SIZE

    def test_header_is_the_documented_layout(self) -> None:
        magic, version, reserved, payload_len, crc = HEADER.unpack(_blob()[:HEADER_SIZE])
        payload = _blob()[HEADER_SIZE : HEADER_SIZE + payload_len]
        assert (magic, version, reserved) == (MAGIC, VERSION, 0)
        assert json.loads(payload) == MINIMAL
        assert crc == zlib.crc32(payload)

    def test_tail_is_erased_flash(self) -> None:
        """0xff, not 0x00: a short write then looks erased rather than like NUL data."""
        blob = _blob()
        payload_len = HEADER.unpack(blob[:HEADER_SIZE])[3]
        tail = blob[HEADER_SIZE + payload_len :]
        assert set(tail) == {0xFF}

    def test_round_trip(self) -> None:
        fields = {
            **MINIMAL,
            "token": "ffe_" + "x" * 32,
            "link": "ethernet",
            "hb_s": 10,
            "ntp": "pool.ntp.org",
            "power": "always_on",
        }
        assert ff_cfg.decode(ff_cfg.encode(fields)) == fields

    def test_payload_is_compact(self) -> None:
        """No spaces: 4080 bytes is a real ceiling and pretty-printing wastes ~15% of it."""
        blob = _blob()
        payload_len = HEADER.unpack(blob[:HEADER_SIZE])[3]
        assert b", " not in blob[HEADER_SIZE : HEADER_SIZE + payload_len]

    def test_requires_the_two_keys_with_no_default(self) -> None:
        with pytest.raises(ff_cfg.ConfigError, match="mqtt_uri"):
            ff_cfg.encode({"api_base": "http://x:8080"})

    def test_refuses_an_oversized_payload(self) -> None:
        """A long URL plus a long passphrase really does reach 4080 bytes."""
        with pytest.raises(ff_cfg.ConfigError, match="over the"):
            ff_cfg.encode({**MINIMAL, "psk": "p" * MAX_PAYLOAD})

    def test_refuses_a_non_object(self) -> None:
        with pytest.raises(ff_cfg.ConfigError):
            ff_cfg.encode(["api_base"])


class TestDecodeRejections:
    """Every branch here has a twin in `ff_cfg.c`, and both exist for one reason: a board
    with an unreadable config must idle loudly rather than connect approximately."""

    def test_erased_flash_says_never_configured(self) -> None:
        with pytest.raises(ff_cfg.ConfigError, match="never been configured"):
            ff_cfg.decode(b"\xff" * PARTITION_SIZE)

    def test_bad_magic(self) -> None:
        blob = bytearray(_blob())
        blob[0:4] = b"XXXX"
        with pytest.raises(ff_cfg.ConfigError, match="magic"):
            ff_cfg.decode(bytes(blob))

    def test_unknown_version(self) -> None:
        blob = bytearray(_blob())
        blob[4:6] = (VERSION + 1).to_bytes(2, "little")
        with pytest.raises(ff_cfg.ConfigError, match="version 2"):
            ff_cfg.decode(bytes(blob))

    def test_nonzero_reserved(self) -> None:
        blob = bytearray(_blob())
        blob[6:8] = (1).to_bytes(2, "little")
        with pytest.raises(ff_cfg.ConfigError, match="reserved"):
            ff_cfg.decode(bytes(blob))

    def test_payload_len_past_the_partition(self) -> None:
        blob = bytearray(_blob())
        blob[8:12] = (MAX_PAYLOAD + 1).to_bytes(4, "little")
        with pytest.raises(ff_cfg.ConfigError, match="payload_len"):
            ff_cfg.decode(bytes(blob))

    def test_crc_mismatch_is_a_partial_write(self) -> None:
        """The single most important rejection: a torn write is not a valid config."""
        blob = bytearray(_blob())
        blob[HEADER_SIZE] = ord("[")  # corrupt one payload byte, leave the header alone
        with pytest.raises(ff_cfg.ConfigError, match="crc32 mismatch"):
            ff_cfg.decode(bytes(blob))

    def test_short_blob(self) -> None:
        with pytest.raises(ff_cfg.ConfigError, match="shorter than"):
            ff_cfg.decode(_blob()[:8])

    def test_payload_that_is_not_json(self) -> None:
        payload = b"not json at all"
        header = HEADER.pack(MAGIC, VERSION, 0, len(payload), zlib.crc32(payload))
        blob = header + payload
        with pytest.raises(ff_cfg.ConfigError, match="not JSON"):
            ff_cfg.decode(blob + b"\xff" * (PARTITION_SIZE - len(blob)))

    def test_payload_that_is_json_but_not_an_object(self) -> None:
        payload = b"[1,2,3]"
        header = HEADER.pack(MAGIC, VERSION, 0, len(payload), zlib.crc32(payload))
        blob = header + payload
        with pytest.raises(ff_cfg.ConfigError, match="not an object"):
            ff_cfg.decode(blob + b"\xff" * (PARTITION_SIZE - len(blob)))


class TestValidate:
    """Refuse, before flashing, what the server would refuse after a token is burned."""

    def test_sleepy_needs_a_wake_interval(self) -> None:
        with pytest.raises(ff_cfg.ConfigError, match="sleepy"):
            ff_cfg.validate({**MINIMAL, "link": "ethernet", "power": "sleepy"})

    def test_wifi_needs_an_ssid(self) -> None:
        with pytest.raises(ff_cfg.ConfigError, match="ssid"):
            ff_cfg.validate({**MINIMAL, "link": "wifi"})

    def test_scheme_selects_tls_so_it_is_checked(self) -> None:
        with pytest.raises(ff_cfg.ConfigError, match="api_base"):
            ff_cfg.validate({**MINIMAL, "api_base": "10.0.2.2:8080", "link": "ethernet"})

    def test_a_valid_ethernet_config_passes(self) -> None:
        ff_cfg.validate({**MINIMAL, "link": "ethernet", "hb_s": 10})

    def test_hb_s_zero_overflow_and_field_byte_caps_are_refused(self) -> None:
        """FE-4: validate rejects hb_s=0, hb_s>86400, bool hb_s, and strings exceeding ff_cfg.h caps."""
        for bad_hb in (0, -5, 86401, True):
            with pytest.raises(ff_cfg.ConfigError, match="--hb"):
                ff_cfg.validate({**MINIMAL, "link": "ethernet", "hb_s": bad_hb})
        ff_cfg.validate({**MINIMAL, "link": "ethernet", "hb_s": 86400})

        with pytest.raises(ff_cfg.ConfigError, match="api_base"):
            ff_cfg.validate(
                {**MINIMAL, "link": "ethernet", "api_base": "https://e.test/" + "a" * 150}
            )
        with pytest.raises(ff_cfg.ConfigError, match="mqtt_uri"):
            ff_cfg.validate(
                {**MINIMAL, "link": "ethernet", "mqtt_uri": "mqtts://e.test/" + "b" * 150}
            )
        with pytest.raises(ff_cfg.ConfigError, match="token"):
            ff_cfg.validate({**MINIMAL, "link": "ethernet", "token": "t" * 128})
        with pytest.raises(ff_cfg.ConfigError, match="ntp"):
            ff_cfg.validate({**MINIMAL, "link": "ethernet", "ntp": "n" * 64})


class TestDescribeHidesSecrets:
    def test_token_and_psk_are_never_rendered(self) -> None:
        rendered = ff_cfg.describe({**MINIMAL, "token": "ffe_secret", "psk": "hunter2"})
        assert "ffe_secret" not in rendered
        assert "hunter2" not in rendered
        assert "not shown" in rendered


class TestKnownNetworks:
    """R2b-fw-1: the `nets` list (spec/device-protocol.md -> Known networks), on the writer.

    The writer refuses everything the firmware reader idles on, plus the cap the reader
    would survive by truncating. No refusal and no rendering may carry a passphrase.
    """

    PSK = "hunter2-not-real"
    BASE: ClassVar[dict[str, object]] = {
        **MINIMAL,
        "link": "wifi",
        "ssid": "home",
        "psk": "top-secret-psk",
    }

    def _refused(self, fields: Mapping[str, object], match: str) -> None:
        with pytest.raises(ff_cfg.ConfigError, match=match) as info:
            ff_cfg.validate(fields)
        assert self.PSK not in str(info.value)
        assert "top-secret-psk" not in str(info.value)

    def test_round_trip(self) -> None:
        fields = {**self.BASE, "nets": [{"ssid": "shed", "psk": self.PSK}, {"ssid": "bench"}]}
        ff_cfg.validate(fields)
        assert ff_cfg.decode(ff_cfg.encode(fields)) == fields

    def test_accepts_four_networks_with_an_open_one(self) -> None:
        nets = [{"ssid": "a", "psk": self.PSK}, {"ssid": "b"}, {"ssid": "c", "psk": ""}]
        ff_cfg.validate({**self.BASE, "nets": nets})

    def test_accepts_a_list_on_ethernet(self) -> None:
        """The board parses it and ignores it: the QEMU proof that the parser ran."""
        ff_cfg.validate({**self.BASE, "link": "ethernet", "nets": [{"ssid": "shed"}]})

    def test_refuses_five_networks(self) -> None:
        nets = [{"ssid": f"n{i}", "psk": self.PSK} for i in range(4)]
        self._refused({**self.BASE, "nets": nets}, "at most 4")

    def test_refuses_nets_without_a_top_level_ssid(self) -> None:
        fields = {**MINIMAL, "link": "ethernet", "nets": [{"ssid": "shed", "psk": self.PSK}]}
        self._refused(fields, "top-level")

    def test_refuses_an_empty_entry_ssid(self) -> None:
        self._refused({**self.BASE, "nets": [{"ssid": "", "psk": self.PSK}]}, r"nets\[0\]\.ssid")

    def test_refuses_a_missing_entry_ssid(self) -> None:
        self._refused({**self.BASE, "nets": [{"psk": self.PSK}]}, r"nets\[0\]\.ssid")

    def test_refuses_a_33_byte_ssid(self) -> None:
        nets = [{"ssid": "s"}, {"ssid": "x" * 33, "psk": self.PSK}]
        self._refused({**self.BASE, "nets": nets}, r"nets\[1\]\.ssid")

    def test_refuses_a_33_byte_ssid_counted_in_utf8_bytes(self) -> None:
        self._refused({**self.BASE, "nets": [{"ssid": "é" * 17}]}, r"nets\[0\]\.ssid")

    def test_refuses_a_65_byte_psk(self) -> None:
        nets = [{"ssid": "shed", "psk": self.PSK * 5}]
        with pytest.raises(ff_cfg.ConfigError, match=r"nets\[0\]\.psk") as info:
            ff_cfg.validate({**self.BASE, "nets": nets})
        assert self.PSK not in str(info.value)

    def test_refuses_a_non_string_psk(self) -> None:
        self._refused({**self.BASE, "nets": [{"ssid": "shed", "psk": 12345678}]}, r"\.psk")

    def test_refuses_an_over_length_top_level_psk(self) -> None:
        with pytest.raises(ff_cfg.ConfigError, match="psk") as info:
            ff_cfg.validate({**self.BASE, "psk": "p" * 65})
        assert "p" * 65 not in str(info.value)

    def test_refuses_a_non_list(self) -> None:
        self._refused({**self.BASE, "nets": "shed"}, "list")

    def test_refuses_a_non_object_entry(self) -> None:
        self._refused({**self.BASE, "nets": ["shed"]}, r"nets\[0\]")

    def test_refuses_a_duplicate_ssid(self) -> None:
        self._refused({**self.BASE, "nets": [{"ssid": "home", "psk": self.PSK}]}, "repeats")

    def test_describe_hides_a_nested_psk(self) -> None:
        rendered = ff_cfg.describe(
            {**self.BASE, "nets": [{"ssid": "shed", "psk": self.PSK}, {"ssid": "bench"}]}
        )
        assert self.PSK not in rendered
        assert "top-secret-psk" not in rendered
        assert "'shed'" in rendered
        assert f"<{len(self.PSK)} chars, not shown>" in rendered

    def test_the_cli_writes_the_list_and_never_echoes_a_passphrase(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "ff_cfg.bin"
        argv = [
            "--out", str(out), "--api-base", "http://a", "--mqtt-uri", "mqtt://b",
            "--ssid", "home", "--psk", "toplevelpw",
            "--net", "shed", "pw-shed-1", "--net", "bench",
        ]  # fmt: skip
        assert ff_cfg.main(argv) == 0
        assert ff_cfg.decode(out.read_bytes())["nets"] == [
            {"ssid": "shed", "psk": "pw-shed-1"},
            {"ssid": "bench"},
        ]
        assert ff_cfg.main([*argv, "--print"]) == 0
        captured = capsys.readouterr()
        assert "pw-shed-1" not in captured.out + captured.err
        assert "toplevelpw" not in captured.out + captured.err

    def test_the_cli_refuses_three_values_for_one_net(self, tmp_path: Path) -> None:
        argv = ["--out", str(tmp_path / "x.bin"), "--api-base", "http://a", "--mqtt-uri",
                "mqtt://b", "--ssid", "a", "--net", "b", "p1", "p2"]  # fmt: skip
        assert ff_cfg.main(argv) == 1
        assert not (tmp_path / "x.bin").exists()

    def test_the_cap_is_retyped_on_both_sides(self) -> None:
        assert "#define FF_CFG_MAX_NETS 4" in FF_CFG_H.read_text()
        assert ff_cfg.MAX_NETWORKS == 4
        assert ff_cfg.MAX_SSID_BYTES == 32
        assert ff_cfg.MAX_PSK_BYTES == 64
        assert "#define FF_CFG_MAX_SSID 33" in FF_CFG_H.read_text()
        assert "#define FF_CFG_MAX_PSK 65" in FF_CFG_H.read_text()


class TestTypeScriptWriterAgrees:
    """The third implementation: `frontend/src/ffcfg.ts`, the browser flasher's encoder.

    It cannot be executed here (no node in this suite's environment), so the contract is
    held two ways, exactly as the C reader's is:

    * a **golden vector** — `frontend/src/ffcfg.vector.json` carries the fields and the
      sha256 of the blob the PYTHON writer makes from them. `frontend/src/ffcfg.test.ts`
      asserts the same digest from the TypeScript side, so if the two writers ever
      disagree about a byte exactly one of the two suites goes red.
    * **text tripwires** over the TypeScript source, in the idiom `TestCSourceAgrees`
      established: constants retyped here, never imported.

    The vector is ASCII-only on purpose and the file says so: `json.dumps` defaults to
    `ensure_ascii=True` and `JSON.stringify` does not, so a non-ASCII SSID makes the two
    writers emit different bytes for the same decoded object. The contract is the decoded
    object; a byte-exact vector is only possible where the two encodings coincide.
    """

    VECTORS = pytest.mark.parametrize(
        "vector_path",
        [
            pytest.param(FF_CFG_VECTOR, id="single"),
            pytest.param(FF_CFG_NETS_VECTOR, id="nets"),
        ],
    )

    @staticmethod
    def _vector(path: Path) -> dict[str, object]:
        return cast(dict[str, object], json.loads(path.read_text()))

    @VECTORS
    def test_the_python_writer_reproduces_the_vector_digest(self, vector_path: Path) -> None:
        vector = self._vector(vector_path)
        blob = ff_cfg.encode(vector["fields"])
        assert hashlib.sha256(blob).hexdigest() == vector["sha256"]

    @VECTORS
    def test_the_vector_is_ascii_only(self, vector_path: Path) -> None:
        """Non-ASCII would make the two writers disagree on bytes while agreeing on fields."""
        assert vector_path.read_text().isascii()
        assert json.dumps(self._vector(vector_path)["fields"]).isascii()

    @VECTORS
    def test_the_vector_is_a_config_both_sides_would_accept(self, vector_path: Path) -> None:
        ff_cfg.validate(self._vector(vector_path)["fields"])

    def test_the_nets_vector_carries_an_open_network(self) -> None:
        """Pins the "psk absent, never empty" rule in bytes both writers must reproduce."""
        fields = cast(dict[str, Any], self._vector(FF_CFG_NETS_VECTOR)["fields"])
        nets = cast(list[dict[str, Any]], fields["nets"])
        assert any("psk" not in entry for entry in nets)

    @pytest.mark.parametrize("key", ff_cfg.KNOWN_KEYS)
    def test_every_field_name_is_written_by_the_browser(self, key: str) -> None:
        assert f"'{key}'" in FF_CFG_TS.read_text()

    @pytest.mark.parametrize(
        "line",
        [
            f"export const MAX_NETWORKS = {ff_cfg.MAX_NETWORKS}",
            f"export const MAX_SSID_BYTES = {ff_cfg.MAX_SSID_BYTES}",
            f"export const MAX_PSK_BYTES = {ff_cfg.MAX_PSK_BYTES}",
        ],
    )
    def test_the_known_network_limits_are_retyped_in_the_browser(self, line: str) -> None:
        assert line in FF_CFG_TS.read_text()

    @pytest.mark.parametrize(
        "constant",
        ["'FFCF'", "4096", "4080", "16", "0xedb88320"],
    )
    def test_the_encoder_retypes_the_format_constants(self, constant: str) -> None:
        """`0xedb88320` is the reflected CRC-32/IEEE polynomial `zlib.crc32` uses."""
        assert constant in FF_CFG_TS.read_text()


class TestCSourceAgrees:
    """Tripwires over the C reader, which no host test can run. Read as text on purpose."""

    @pytest.mark.parametrize(
        "constant",
        ['"FFCF"', "1", "16", "4096", "4080", '"ff_cfg"', "0x40"],
    )
    def test_header_retypes_the_format_constants(self, constant: str) -> None:
        assert constant in FF_CFG_H.read_text()

    @pytest.mark.parametrize(
        "key",
        [
            "api_base",
            "mqtt_uri",
            "token",
            "ssid",
            "psk",
            "link",
            "ntp",
            "hb_s",
            "power",
            "wake_s",
            "nets",
        ],
    )
    def test_every_field_name_is_read_by_the_firmware(self, key: str) -> None:
        """A rename on one side fails here rather than on a bench with a serial cable."""
        assert f'"{key}"' in _code(FF_CFG_C)

    def test_the_python_writer_and_the_c_reader_know_the_same_keys(self) -> None:
        source = _code(FF_CFG_C)
        assert all(f'"{key}"' in source for key in ff_cfg.KNOWN_KEYS)

    def test_link_values_match(self) -> None:
        """`link` selects an adapter behind the ff_net seam, so the firmware decides it and
        must know both spellings. `power` is passed through verbatim to `up/announce` and
        judged by the server (`EnrollRequest`), so only its default is fixed here."""
        source = _code(FF_CFG_C)
        for value in ff_cfg.LINKS:
            assert f'"{value}"' in source
        assert f'"{ff_cfg.POWER_CLASSES[0]}"' in _code(FF_CFG_H)


class TestAnnounceMatchesTheSpec:
    """`ff_identity.c` builds the announce payload; the spec prints it. Same keys, or the
    server stores an identity the board did not send."""

    def _spec_announce_keys(self) -> list[str]:
        text = DEVICE_PROTOCOL.read_text()
        start = text.index("### `up/announce` — identity")
        block = text[start : text.index("```", text.index("```json", start) + 7)]
        return re.findall(r'^\s*"([a-z_]+)":', block, re.MULTILINE)

    def test_the_firmware_builds_exactly_the_spec_keys(self) -> None:
        source = _code(FF_IDENTITY_C)
        spec_keys = self._spec_announce_keys()
        assert spec_keys, "the spec's up/announce example could not be parsed"
        for key in spec_keys:
            assert f'"{key}"' in source, f"ff_identity.c never emits {key!r}"

    def test_the_enroll_body_is_flat(self) -> None:
        """`{token, …announce}`, never `{token, identity:{…}}` — spec step 2, and what
        `api/schemas.py::EnrollRequest` reads."""
        source = _code(FF_IDENTITY_C)
        assert '"identity"' not in source
        assert '"token"' in source

    def test_heartbeat_carries_the_spec_fields(self) -> None:
        """Every key of the spec's hb example, parsed (R4-fw-1), not a hard-coded list."""
        source = _code(read_c_family("ff_identity"))
        keys = spec_hb_keys()
        assert "min_free_heap" in keys
        for key in keys:
            assert f'"{key}"' in source

    def test_the_announce_claims_the_ota_capability(self) -> None:
        """R1-fw-1. The agent stages and applies, so it must say so.

        `POST /v1/devices/{id}/deploy` answers **409** to a device whose `capabilities`
        does not contain `ota` (`api/routers/deploys.py`), and an empty array is exactly
        what this file shipped at R0. The failure is silent and remote: firmware that can
        perform an update, in a fleet the server refuses to deploy to, with the error
        appearing nowhere near the cause.
        """
        source = _code(FF_IDENTITY_C)
        assert '"capabilities"' in source
        assert '"ota"' in source, "ff_identity.c no longer claims the ota capability"


class TestTheReportedVersionIsTheRunningOne:
    """R1-fw-2. `fw_version` is what BOOTED, never what a command asked for.

    A board that reports the version it was told to install reports the right answer on
    every deploy that worked and the wrong one on every deploy that did not — i.e. it is
    silent exactly when the fleet needs it. Nothing at runtime would say so, and the fix
    ships by OTA to a board whose OTA reporting is the thing that is broken.
    """

    def test_the_running_version_has_one_source(self) -> None:
        source = _code(FF_IDENTITY_C)
        assert "ff_identity_fw_version(void)" in source
        assert "esp_app_get_description()->version" in source
        assert "const char *ff_identity_fw_version(void);" in _code(FF_IDENTITY_H)

    def test_announce_and_heartbeat_both_use_it(self) -> None:
        source = _code(read_c_family("ff_identity"))
        announce = _function_body(source, "announce_object")
        heartbeat = _function_body(source, "ff_identity_heartbeat_json")
        assert (
            'cJSON_AddStringToObject(root, "fw_version", ff_identity_fw_version());' in announce
        ), "up/announce must take fw_version from the running image"
        assert (
            'append_str_field(out, cap, &pos, true, "fw_version", ff_identity_fw_version())'
            in heartbeat
        ), "up/hb must take fw_version from the running image"

    def test_the_ota_path_cannot_report_a_version(self) -> None:
        """`ff_ota_cmd_t::version` is the version the SERVER asked for. It reaches one log
        line and dies there: ff_ota.c neither builds an identity payload nor knows how."""
        assert FF_OTA_C.is_file()
        source = _code(read_c_family("ff_ota"))
        assert '"fw_version"' not in source
        assert "ff_identity" not in source


class TestStatusStatesMatchTheSpec:
    """`up/status` may only carry a state the spec's machine contains.

    `ff_mqtt.h` spells the states once for both publishers (ff_mqtt.c's `failed` paths and
    ff_ota.c's walk). A state the spec does not print is a state
    `ingestor/protocol.py` will file and no dashboard can explain — and, being firmware,
    it cannot be corrected without an OTA of the thing that is broken.
    """

    def _spec_states(self) -> set[str]:
        text = DEVICE_PROTOCOL.read_text()
        start = text.index("### `up/status` — the update transaction")
        # The second fenced block in that section is the state machine; the first is the
        # JSON example.
        fence = text.index("```", text.index("```", text.index("```json", start) + 7) + 3)
        block = text[fence : text.index("```", fence + 3)]
        states = set(re.findall(r"[a-z_]{4,}", block))
        # R5-fw-4 builds `cancelled` ahead of the owner's Patch A3 (the R4-fw-2 precedent).
        # Until the spec's machine prints it, the proposal's A3 line counts too; once it is
        # pasted this switches itself off and the spec alone decides again.
        if "cancelled" not in states:
            states |= self._patch_a3_states()
        return states

    def _patch_a3_states(self) -> set[str]:
        doc = SELF_TEST_DOC.read_text()
        start = doc.index("\n" + PATCH_A3_HEADING) + 1
        fence = doc.index("```", start)
        block = doc[fence + 3 : doc.index("```", fence + 3)]
        return set(re.findall(r"[a-z_]{4,}", block))

    def test_patch_a3_adds_only_cancelled(self) -> None:
        """The proposal this class leans on is exactly one state (R5-spec-1 A3)."""
        assert self._patch_a3_states() == {"cancelled"}

    def test_every_state_the_firmware_can_publish_is_in_the_machine(self) -> None:
        declared = set(
            re.findall(r'#define FF_STATUS_[A-Z_]+ "([a-z_]+)"', FF_MQTT_INTERNAL_H.read_text())
        )
        assert declared, "ff_mqtt_internal.h declares no FF_STATUS_* states"
        spec_states = self._spec_states()
        assert spec_states, "the spec's up/status machine could not be parsed"
        assert declared <= spec_states, f"not in spec/device-protocol.md: {declared - spec_states}"

    def test_the_walk_the_agent_performs_is_declared(self) -> None:
        """ff_ota.c walks to `rebooting`; since R2-be-1 ff_mqtt.c reports the outcome after
        the reboot — `confirming`/`confirmed`, or `rolling_back`/`rolled_back` from the
        image the board returned to. R5-fw-4 adds `cancelled`, the end of a transaction the
        `cancel` command stopped before its reboot. R5-fw-5 adds `awaiting_safe_window`: an
        image that registered a safe-window rule reports it while a reboot (an apply or a
        decided rollback) waits for the rule."""
        declared = set(
            re.findall(r'#define FF_STATUS_[A-Z_]+ "([a-z_]+)"', FF_MQTT_INTERNAL_H.read_text())
        )
        assert declared == {
            "staging",
            "downloading",
            "verifying",
            "staged",
            "applying",
            "rebooting",
            "failed",
            "confirming",
            "confirmed",
            "rolling_back",
            "rolled_back",
            "cancelled",  # R5-fw-4: the cancel verb (R5-spec-1 D4, Patch A3)
            "awaiting_safe_window",  # R5-fw-5: the safe-window wait (R5-spec-1 D7, D12)
        }


class TestLocalCaTrustAnchor:
    """S-4: optional `ca` PEM trust anchor across Python, TypeScript, and C."""

    SAMPLE_CA = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"

    def test_cap_parity_and_no_struct_bloat(self) -> None:
        header = FF_CFG_H.read_text(encoding="utf-8")
        ts = FF_CFG_TS.read_text(encoding="utf-8")
        assert "#define FF_CFG_MAX_CA_PEM 1024" in header
        assert ff_cfg.MAX_CA_PEM_BYTES == 1023
        assert "export const MAX_CA_PEM_BYTES = 1023" in ts
        assert "ca" in ff_cfg.KNOWN_KEYS
        assert "'ca'" in ts
        # Must live in static storage in ff_cfg.c, never inside stack-allocated ff_cfg_t.
        assert "char ca[" not in header
        assert "static char s_ca_pem[FF_CFG_MAX_CA_PEM];" in FF_CFG_C.read_text(encoding="utf-8")

    def test_cli_round_trip_crlf_normalization_and_describe(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ca_file = tmp_path / "ca.pem"
        ca_file.write_bytes(b"  -----BEGIN CERTIFICATE-----\r\nMIIB\r\n-----END CERTIFICATE-----  ")
        out = tmp_path / "cfg.bin"
        rc = ff_cfg.main(
            [
                "--out",
                str(out),
                "--api-base",
                "https://192.168.1.50:8443",
                "--mqtt-uri",
                "mqtts://192.168.1.50:8884",
                "--link",
                "ethernet",
                "--ca",
                str(ca_file),
                "--print",
            ]
        )
        assert rc == 0
        decoded = ff_cfg.decode(out.read_bytes())
        assert decoded["ca"] == self.SAMPLE_CA
        shown = capsys.readouterr().out
        assert f"ca=<{len(self.SAMPLE_CA)} bytes PEM>" in shown
        assert "BEGIN CERTIFICATE" not in shown

    @pytest.mark.parametrize(
        "bad_ca",
        [
            "not a pem",
            "-----END CERTIFICATE-----\n-----BEGIN CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\n-----BEGIN PRIVATE KEY-----\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\né\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\n" + "A" * 1000 + "\n-----END CERTIFICATE-----\n",
            123,
        ],
    )
    def test_validate_rejects_bad_ca(self, bad_ca: Any) -> None:
        with pytest.raises(ff_cfg.ConfigError):
            ff_cfg.validate(
                {
                    "api_base": "https://192.168.1.50:8443",
                    "mqtt_uri": "mqtts://192.168.1.50:8884",
                    "link": "ethernet",
                    "ca": bad_ca,
                }
            )


class TestThreadLinkAndDataset:
    """V3-2: `link="thread"` and optional `thread_dataset` TLV hex across Python, TS, and C."""

    SAMPLE_DATASET = "0e080000000000010000000300000f35060004001fffe00208dead00beef00cafe"

    def test_cap_parity_and_static_storage(self) -> None:
        header = FF_CFG_H.read_text(encoding="utf-8")
        ts = FF_CFG_TS.read_text(encoding="utf-8")
        assert "#define FF_CFG_MAX_THREAD_DATASET 512" in header
        assert ff_cfg.MAX_THREAD_DATASET_HEX == 508
        assert "export const MAX_THREAD_DATASET_HEX = 508" in ts
        assert "thread" in ff_cfg.LINKS
        assert "thread_dataset" in ff_cfg.KNOWN_KEYS
        assert "'thread_dataset'" in ts
        assert "char thread_dataset[" not in header
        assert "static char s_thread_dataset[FF_CFG_MAX_THREAD_DATASET];" in FF_CFG_C.read_text(
            encoding="utf-8"
        )

    def test_cli_round_trip_and_secret_redaction(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "thread_cfg.bin"
        rc = ff_cfg.main(
            [
                "--out",
                str(out),
                "--api-base",
                "https://[fd00::1]:8443",
                "--mqtt-uri",
                "mqtts://[fd00::1]:8884",
                "--link",
                "thread",
                "--power",
                "sleepy",
                "--wake",
                "60",
                "--thread-dataset",
                self.SAMPLE_DATASET.upper(),
                "--print",
            ]
        )
        assert rc == 0
        decoded = ff_cfg.decode(out.read_bytes())
        assert decoded["link"] == "thread"
        assert decoded["thread_dataset"] == self.SAMPLE_DATASET
        shown = capsys.readouterr().out
        assert self.SAMPLE_DATASET not in shown
        assert "not shown" in shown

    @pytest.mark.parametrize(
        "bad_dataset",
        ["", "abc", "zz" * 16, "00" * 255, 12345],
    )
    def test_validate_rejects_bad_thread_dataset(self, bad_dataset: Any) -> None:
        with pytest.raises(ff_cfg.ConfigError):
            ff_cfg.validate(
                {
                    "api_base": "https://[fd00::1]:8443",
                    "mqtt_uri": "mqtts://[fd00::1]:8884",
                    "link": "thread",
                    "thread_dataset": bad_dataset,
                }
            )
