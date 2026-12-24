"""Encode and decode the `ff_cfg` flash-time configuration blob. **A cross-language contract.**

One 4 KB `data`/`0x40` partition at `0x12000` (`agent/partitions.csv`, frozen at R0) holds
everything that differs between two boards flashed from the same bundle: which server they
talk to, how they get on the network, and the single-use enrollment token they exchange for
a broker credential. `agent/components/fleetforge/src/ff_cfg.c` is the reader; this is one of two writers. The
other is the browser flasher (`R0-fe-3`), which will re-implement `encode()` in TypeScript —
so the format has to be describable in a paragraph and implementable with `TextEncoder` and
a CRC32 table.

Layout — little-endian, a 16-byte header then compact JSON, `0xff` to the end:

    0x000  4  magic       b"FFCF"
    0x004  2  version     u16 = 1
    0x006  2  reserved    u16 = 0
    0x008  4  payload_len u32, 1 … 4080
    0x00c  4  crc32       u32, IEEE (zlib.crc32) over exactly payload_len payload bytes
    0x010  N  payload     compact UTF-8 JSON object

**Why a header at all, when the payload is self-describing JSON:** erased flash is all
`0xff`, and so is the tail of a half-written blob. Without magic + length + CRC there is no
way for the firmware to tell "never configured" (a board waiting for the flasher) from
"configured, then a write was interrupted" (a board that must refuse to run) — and the
second one silently connecting somewhere with half a URL is the failure this prevents.

**Why JSON and not a packed struct:** cJSON already ships with ESP-IDF, and unknown keys are
ignored on both sides, so the format evolves additively exactly like the wire protocol
(`spec/device-protocol.md` → *Evolution rules*). A packed struct would need a version bump —
and a re-flash of every board — to carry one new field.

Standard library only, and no import from `fleetforge.*`: this runs inside the pinned ESP-IDF
image, which has no uv and no project venv (same rule as `make_manifest.py` and
`verify_bundle.py`).

**Known networks** (`spec/device-protocol.md` → *Known networks*, R2b-fw-1). The top-level
`ssid`/`psk` are network 1; the optional `nets` is a list of `{"ssid", "psk"}` objects for
networks 2..N in priority order, at most `MAX_NETWORKS` in all. `--net SSID [PSK]` adds one
(repeatable). The header version stays 1: an agent older than 0.4.6 ignores `nets` and joins
the top-level network. `validate()` refuses everything the firmware reader would idle on.

**No secret is printed.** `--token`, `--psk`, a `--net` passphrase and their values never
reach stdout; `describe()` renders the *keys* a blob carries and the length of each secret,
never its bytes — nested `nets[].psk` included. Error messages name a field by index
(`nets[2].psk`), never by value.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import zlib
from pathlib import Path
from typing import Any

MAGIC = b"FFCF"
VERSION = 1

# `<4sHHII`: magic, version, reserved, payload_len, crc32. 16 bytes.
HEADER_STRUCT = struct.Struct("<4sHHII")
HEADER_SIZE = HEADER_STRUCT.size

# agent/partitions.csv → `ff_cfg, data, 0x40, 0x12000, 0x1000`. Retyped, not imported:
# `agent/components/fleetforge/include/ff_cfg.h` retypes it too and `tests/test_ff_cfg.py` is what keeps the three
# equal. A blob that is not exactly one partition long cannot be flashed at an offset.
PARTITION_SIZE = 4096
MAX_PAYLOAD = PARTITION_SIZE - HEADER_SIZE

# Erased flash. The fill is `0xff` rather than `0x00` so that a blob written short still
# looks like erased flash after its payload, instead of like a payload of NUL bytes.
FILL = 0xFF

# Every key `agent/components/fleetforge/src/ff_cfg.c` reads. Unknown keys are *ignored* by both sides (that is
# the whole point of JSON here), so this list is documentation and CLI surface — never a
# validation whitelist. Wi-Fi credentials are `ssid`/`psk`, deliberately NOT
# `wifi_ssid`/`wifi_password`: `tests/test_agent_partitions.py::test_agent_holds_no_credential`
# greps every file under `agent/` for those spellings, and a C string literal naming one
# would fail the build for the whole fleet's benefit. Do not rename them. `nets` is the
# known-networks list (networks 2..N; the top-level ssid/psk are network 1), and its entries
# use the same two spellings.
KNOWN_KEYS = (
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
    "ca",
    "thread_dataset",
)

# Known-network limits, retyped from `agent/components/fleetforge/include/ff_cfg.h` (`FF_CFG_MAX_NETS`, and the field
# capacities `FF_CFG_MAX_SSID` 33 / `FF_CFG_MAX_PSK` 65 minus the NUL). The reader idles on an
# over-length value, so this writer refuses one; it truncates a list past MAX_NETWORKS (with
# a warning) rather than idling, and this writer refuses that too.
MAX_NETWORKS = 4
MAX_SSID_BYTES = 32
MAX_PSK_BYTES = 64
MAX_URI_BYTES = 159
MAX_TOKEN_BYTES = 127
MAX_NTP_BYTES = 63
MAX_CA_PEM_BYTES = 1023
MAX_THREAD_DATASET_HEX = 508
MAX_HB_S = 86400

# The two the firmware cannot invent a default for: it has nowhere to enroll and nowhere
# to connect. `ff_cfg.c` refuses to boot without them rather than falling back.
REQUIRED_KEYS = ("api_base", "mqtt_uri")

# Which of the keys above are secrets, for `describe()` and for the CLI's echo.
SECRET_KEYS = ("token", "psk", "thread_dataset")

LINKS = ("wifi", "ethernet", "thread")
POWER_CLASSES = ("always_on", "sleepy")

# 0600 / 0700, the `.sim/` posture: a written blob holds a live enrollment token.
FILE_MODE = 0o600


class ConfigError(ValueError):
    """The blob (or the fields offered for one) is not usable. Always fatal."""


def encode(fields: dict[str, Any]) -> bytes:
    """Serialise `fields` into exactly `PARTITION_SIZE` bytes.

    Compact separators, `sort_keys=False` — the payload is read by a JSON parser, so key
    order carries no meaning, but a stable order makes two blobs diffable by eye.
    """
    if not isinstance(fields, dict):
        raise ConfigError("ff_cfg payload must be a JSON object")
    missing = [key for key in REQUIRED_KEYS if not fields.get(key)]
    if missing:
        raise ConfigError(
            f"ff_cfg needs {', '.join(missing)}: the agent has no compiled-in default for "
            "either, and a board that guesses one connects somewhere unexpected"
        )

    payload = json.dumps(fields, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_PAYLOAD:
        raise ConfigError(
            f"ff_cfg payload is {len(payload)} bytes, {len(payload) - MAX_PAYLOAD} over the "
            f"{MAX_PAYLOAD}-byte limit ({PARTITION_SIZE}-byte partition minus a "
            f"{HEADER_SIZE}-byte header). A long URL plus a long Wi-Fi password really does "
            "reach this; shorten one or grow the partition, which is a re-flash of the fleet."
        )

    header = HEADER_STRUCT.pack(MAGIC, VERSION, 0, len(payload), zlib.crc32(payload))
    blob = header + payload
    return blob + bytes([FILL]) * (PARTITION_SIZE - len(blob))


def _unpack_header(blob: bytes) -> tuple[int, int]:
    if len(blob) < HEADER_SIZE:
        raise ConfigError(
            f"ff_cfg blob is {len(blob)} bytes, shorter than its {HEADER_SIZE}-byte header"
        )
    magic, version, reserved, payload_len, crc = HEADER_STRUCT.unpack(blob[:HEADER_SIZE])
    if magic != MAGIC:
        if magic == bytes([FILL]) * 4:
            raise ConfigError("ff_cfg is erased (all 0xff): this board has never been configured")
        raise ConfigError(f"ff_cfg has no {MAGIC.decode()} magic (got {magic!r})")
    if version != VERSION:
        raise ConfigError(
            f"ff_cfg version {version} is not {VERSION}; this agent cannot read it "
            "(the flasher and the firmware are from different releases)"
        )
    if reserved != 0:
        raise ConfigError(f"ff_cfg reserved field is {reserved}, not 0")
    if not 1 <= payload_len <= MAX_PAYLOAD:
        raise ConfigError(f"ff_cfg payload_len {payload_len} is outside 1…{MAX_PAYLOAD}")
    if len(blob) < HEADER_SIZE + payload_len:
        raise ConfigError(
            f"ff_cfg claims a {payload_len}-byte payload but the blob holds "
            f"{len(blob) - HEADER_SIZE} bytes after the header — a short write"
        )
    return payload_len, crc


def decode(blob: bytes) -> dict[str, Any]:
    """Parse a blob back into its fields, or raise `ConfigError` naming what was wrong.

    Every rejection here has a matching branch in `agent/components/fleetforge/src/ff_cfg.c`, and both say the
    same thing for the same reason: a board with an unreadable config must idle loudly, not
    connect approximately.
    """
    payload_len, crc = _unpack_header(blob)
    payload = blob[HEADER_SIZE : HEADER_SIZE + payload_len]
    actual = zlib.crc32(payload)
    if actual != crc:
        raise ConfigError(
            f"ff_cfg crc32 mismatch (header 0x{crc:08x}, payload 0x{actual:08x}): "
            "the blob was written partially or corrupted in flash"
        )
    try:
        fields = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"ff_cfg payload is not JSON: {exc}") from exc
    if not isinstance(fields, dict):
        raise ConfigError("ff_cfg payload is JSON but not an object")
    return fields


def _hidden(value: Any) -> str:
    return f"<{len(str(value))} chars, not shown>"


def describe(fields: dict[str, Any]) -> str:
    """A one-line rendering of a decoded blob with every secret reduced to its length.

    `nets` entries are rendered with their own `psk` reduced the same way: a nested
    passphrase is still a passphrase.
    """
    parts = []
    for key, value in fields.items():
        if key in SECRET_KEYS:
            parts.append(f"{key}={_hidden(value)}")
        elif key == "nets" and isinstance(value, list):
            shown = [
                {k: (_hidden(v) if k in SECRET_KEYS else v) for k, v in entry.items()}
                if isinstance(entry, dict)
                else entry
                for entry in value
            ]
            parts.append(f"{key}={shown!r}")
        elif key == "ca" and isinstance(value, str):
            parts.append(f"{key}=<{len(value.encode('utf-8'))} bytes PEM>")
        else:
            parts.append(f"{key}={value!r}")
    return ", ".join(parts)


def _nets_from_args(raw_nets: list[list[str]]) -> list[dict[str, str]]:
    nets: list[dict[str, str]] = []
    for index, values in enumerate(raw_nets):
        if len(values) > 2:
            raise ConfigError(
                f"--net number {index + 1} takes SSID [PSK], not {len(values)} values"
            )
        entry = {"ssid": values[0]}
        if len(values) == 2 and values[1]:
            entry["psk"] = values[1]
        nets.append(entry)
    return nets


def _load_ca_pem(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read --ca file {path}: {exc}") from exc
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ConfigError(f"--ca file {path} is empty")
    return normalized + "\n"


def fields_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """The CLI flags that were actually given, as blob fields.

    Absent flags are absent *keys*, not nulls: `ff_cfg.c` applies its own defaults (which
    come from `spec/prd.md` → Timing), and writing them here would freeze today's values
    into every board flashed today.
    """
    fields: dict[str, Any] = {"api_base": args.api_base.rstrip("/"), "mqtt_uri": args.mqtt_uri}
    for attr in ("token", "ssid", "psk", "link", "power"):
        value = getattr(args, attr)
        if value:
            fields[attr] = value
    if args.no_ntp:
        fields["ntp"] = ""
    elif args.ntp is not None:
        fields["ntp"] = args.ntp
    if args.hb is not None:
        fields["hb_s"] = args.hb
    if args.wake is not None:
        fields["wake_s"] = args.wake
    if args.net:
        fields["nets"] = _nets_from_args(args.net)
    if getattr(args, "ca", None) is not None:
        fields["ca"] = _load_ca_pem(args.ca)
    if getattr(args, "thread_dataset", None):
        fields["thread_dataset"] = str(args.thread_dataset).strip().lower()
    return fields


def _utf8_len(value: str) -> int:
    return len(value.encode("utf-8"))


def _validate_net_entry(entry: Any, index: int, seen: set[str]) -> None:
    where = f"nets[{index}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{where} must be an object with an ssid")
    entry_ssid = entry.get("ssid")
    if not isinstance(entry_ssid, str) or not entry_ssid:
        raise ConfigError(f"{where}.ssid must be a non-empty string")
    if _utf8_len(entry_ssid) > MAX_SSID_BYTES:
        raise ConfigError(f"{where}.ssid is over {MAX_SSID_BYTES} UTF-8 bytes")
    entry_psk = entry.get("psk")
    if entry_psk is not None:
        if not isinstance(entry_psk, str):
            raise ConfigError(f"{where}.psk must be a string")
        if _utf8_len(entry_psk) > MAX_PSK_BYTES:
            raise ConfigError(f"{where}.psk is over {MAX_PSK_BYTES} UTF-8 bytes")
    if entry_ssid in seen:
        raise ConfigError(f"{where}.ssid repeats a network already listed")
    seen.add(entry_ssid)


def _validate_networks(fields: dict[str, Any]) -> None:
    """The known-networks rules, one per branch the firmware reader idles on (and the cap,
    which the reader would survive by truncating but a writer must never rely on).

    Messages name a field by index, never by value: the value may be a passphrase.
    """
    ssid = fields.get("ssid")
    psk = fields.get("psk")
    if ssid is not None and (not isinstance(ssid, str) or _utf8_len(ssid) > MAX_SSID_BYTES):
        raise ConfigError(f"ssid must be a string of at most {MAX_SSID_BYTES} UTF-8 bytes")
    if psk is not None and (not isinstance(psk, str) or _utf8_len(psk) > MAX_PSK_BYTES):
        raise ConfigError(f"psk must be a string of at most {MAX_PSK_BYTES} UTF-8 bytes")
    nets = fields.get("nets")
    if nets is None:
        return
    if not isinstance(nets, list):
        raise ConfigError("nets must be a list of {ssid, psk} objects")
    if not ssid:
        raise ConfigError(
            "nets needs a top-level --ssid: the top level is network 1, and an agent older "
            "than 0.4.6 reads nothing else"
        )
    if 1 + len(nets) > MAX_NETWORKS:
        raise ConfigError(
            f"at most {MAX_NETWORKS} networks (the top-level ssid plus {MAX_NETWORKS - 1} in "
            f"nets); this config lists {1 + len(nets)}"
        )
    seen = {ssid}
    for index, entry in enumerate(nets):
        _validate_net_entry(entry, index, seen)


def _validate_string_caps(fields: dict[str, Any]) -> None:
    for key, limit in (
        ("api_base", MAX_URI_BYTES),
        ("mqtt_uri", MAX_URI_BYTES),
        ("token", MAX_TOKEN_BYTES),
        ("ntp", MAX_NTP_BYTES),
    ):
        value = fields.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or _utf8_len(value) > limit:
            raise ConfigError(f"{key} must be a string of at most {limit} UTF-8 bytes")


def _validate_timing(fields: dict[str, Any]) -> None:
    power = fields.get("power", "always_on")
    if power not in POWER_CLASSES:
        raise ConfigError(f"power must be one of {list(POWER_CLASSES)}, not {power!r}")
    if power == "sleepy":
        wake_s = fields.get("wake_s")
        if isinstance(wake_s, bool) or not isinstance(wake_s, int) or wake_s <= 0:
            raise ConfigError(
                "power=sleepy needs a positive --wake, or POST /v1/enroll refuses the identity "
                "(422) and presence has no 2.5x window to compute from"
            )
    hb_s = fields.get("hb_s")
    if hb_s is not None and (
        isinstance(hb_s, bool) or not isinstance(hb_s, int) or not 1 <= hb_s <= MAX_HB_S
    ):
        raise ConfigError(f"--hb must be an integer in 1..{MAX_HB_S}")


def _validate_endpoints(fields: dict[str, Any]) -> None:
    for scheme, key in (("http", "api_base"), ("mqtt", "mqtt_uri")):
        value = fields.get(key)
        if not isinstance(value, str) or (
            not value.startswith(f"{scheme}://") and not value.startswith(f"{scheme}s://")
        ):
            raise ConfigError(
                f"{key} must start with {scheme}:// or {scheme}s:// — the scheme is what selects "
                f"TLS on the device (got {value!r})"
            )


def _validate_ca(fields: dict[str, Any]) -> None:
    ca = fields.get("ca")
    if ca is None:
        return
    if not isinstance(ca, str) or not ca.isascii():
        raise ConfigError("ca must be an ASCII PEM certificate string")
    if _utf8_len(ca) > MAX_CA_PEM_BYTES:
        raise ConfigError(f"ca must be at most {MAX_CA_PEM_BYTES} bytes")
    if "PRIVATE KEY" in ca:
        raise ConfigError("ca must be a public PEM certificate, never a private key")
    begin = ca.find("-----BEGIN CERTIFICATE-----")
    end = ca.find("-----END CERTIFICATE-----")
    if begin < 0 or end <= begin:
        raise ConfigError("ca must contain a PEM CERTIFICATE block")


def _validate_thread_dataset(fields: dict[str, Any]) -> None:
    dataset = fields.get("thread_dataset")
    if dataset is None:
        return
    if not isinstance(dataset, str) or not dataset:
        raise ConfigError("thread_dataset must be a non-empty even-length hex TLV string")
    if len(dataset) > MAX_THREAD_DATASET_HEX or (len(dataset) % 2) != 0:
        raise ConfigError(
            f"thread_dataset must be even-length hex of at most {MAX_THREAD_DATASET_HEX} chars"
        )
    if any(ch not in "0123456789abcdefABCDEF" for ch in dataset):
        raise ConfigError("thread_dataset must contain hexadecimal characters only")


def validate(fields: dict[str, Any]) -> None:
    """Refuse a config the *server* or the firmware would refuse, before it is flashed.

    The same ordering rule `POST /v1/enroll` and the simulator both follow: a `sleepy`
    board with no wake interval that reaches the HTTP call spends a single-use token to
    earn a 422. Here it costs nothing to catch.
    """
    link = fields.get("link", "wifi")
    if link not in LINKS:
        raise ConfigError(f"link must be one of {list(LINKS)}, not {link!r}")
    if link == "wifi" and not fields.get("ssid"):
        raise ConfigError(
            "link=wifi needs --ssid (and normally --psk): the board cannot join a network without one"
        )
    _validate_timing(fields)
    _validate_string_caps(fields)
    _validate_networks(fields)
    _validate_endpoints(fields)
    _validate_ca(fields)
    _validate_thread_dataset(fields)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write an ff_cfg blob for one board (4096 bytes, flashed at the ff_cfg offset).",
        epilog="The output holds a live enrollment token: write it into a 0700 directory "
        "that is gitignored (.qemu/ is what `just agent-cfg` uses).",
    )
    parser.add_argument("--out", type=Path, required=True, help="where to write the 4096-byte blob")
    parser.add_argument("--api-base", required=True, help="origin serving /v1, no trailing slash")
    parser.add_argument("--mqtt-uri", required=True, help="mqtt://host:port or mqtts://host:port")
    parser.add_argument("--token", default="", help="the single-use ffe_ enrollment token")
    parser.add_argument("--ssid", default="", help="Wi-Fi SSID (link=wifi)")
    parser.add_argument("--psk", default="", help="Wi-Fi passphrase (link=wifi)")
    parser.add_argument("--link", choices=LINKS, default="", help="default: wifi")
    parser.add_argument(
        "--ntp", default=None, help="SNTP server; default pool.ntp.org on the device"
    )
    parser.add_argument(
        "--no-ntp",
        action="store_true",
        help="disable SNTP entirely — the board keeps a 1970 clock and every TLS "
        "handshake fails on 'certificate not yet valid'. A test knob, not a setting.",
    )
    parser.add_argument("--hb", type=int, default=None, help="heartbeat seconds; default 60")
    parser.add_argument("--power", choices=POWER_CLASSES, default="", help="default: always_on")
    parser.add_argument(
        "--wake", type=int, default=None, help="expected_wake_interval_s (power=sleepy)"
    )
    parser.add_argument(
        "--net",
        action="append",
        nargs="+",
        metavar=("SSID", "PSK"),
        help="another known network, after --ssid, in priority order (repeatable; at most "
        f"{MAX_NETWORKS} networks in all). Omit PSK for an open network.",
    )
    parser.add_argument(
        "--ca",
        type=Path,
        default=None,
        help=f"optional local-CA PEM certificate file (<= {MAX_CA_PEM_BYTES} bytes, S-4)",
    )
    parser.add_argument(
        "--thread-dataset",
        default="",
        help=f"optional OpenThread active dataset TLV hex (<= {MAX_THREAD_DATASET_HEX} chars, V3-2)",
    )
    parser.add_argument(
        "--print", dest="show", action="store_true", help="decode a written blob back"
    )
    args = parser.parse_args(argv)

    try:
        fields = fields_from_args(args)
        validate(fields)
        blob = encode(fields)
    except ConfigError as exc:
        print(f"ff_cfg: {exc}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    # O_CREAT's mode applies only on creation, so chmod as well — an existing 0644 blob
    # from an earlier run must not keep a live token world-readable (state.py's rule).
    handle = os.open(args.out, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, FILE_MODE)
    try:
        os.write(handle, blob)
    finally:
        os.close(handle)
    os.chmod(args.out, FILE_MODE)

    print(f"ff_cfg: wrote {len(blob)} bytes to {args.out} (0{FILE_MODE:o})")
    if args.show:
        print(f"  {describe(decode(blob))}")
    else:
        shown = [key for key in fields if key not in SECRET_KEYS]
        secret = [key for key in fields if key in SECRET_KEYS]
        print(
            f"  keys: {', '.join(shown)}"
            + (f" (+ {', '.join(secret)}, not shown)" if secret else "")
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
