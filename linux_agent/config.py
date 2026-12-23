"""Configuration loader, hardware identity helpers, and deterministic slot geometry."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEVICE_ID_RE = re.compile(r"^[0-9a-f]{12}$")
IFACE_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,15}$")
_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
_ZERO_DEVICE_ID = "000000000000"
_BROADCAST_DEVICE_ID = "ffffffffffff"

POWER_CLASSES = ("always_on", "sleepy")
SLOT_BACKENDS = ("directory", "rpi_tryboot")
DEFAULT_OTA_SLOT_SIZE = 4 * 1024 * 1024
DEFAULT_CONFIRM_TIMEOUT_S = 300.0
DEFAULT_HB_S = 60


def compute_partition_table_sha256(
    slot_a_offset: int,
    slot_b_offset: int,
    ota_slot_size: int,
) -> str:
    """Compute a deterministic geometry SHA-256 matching the Fleetforge partition spec."""
    if ota_slot_size <= 0 or slot_a_offset < 0 or slot_b_offset < 0:
        raise ValueError("slot offsets must be non-negative and ota_slot_size must be positive")
    entries = sorted(
        [
            (slot_a_offset, f"0:16:{slot_a_offset}:{ota_slot_size}\n"),
            (slot_b_offset, f"0:17:{slot_b_offset}:{ota_slot_size}\n"),
        ],
        key=lambda item: item[0],
    )
    canonical = "".join(line for _, line in entries)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def read_mac_device_id(
    iface: str = "eth0",
    *,
    sys_net_root: Path = Path("/sys/class/net"),
) -> str:
    """Read `/sys/class/net/<iface>/address` into a canonical 12-hex lowercase device_id."""
    if not IFACE_NAME_RE.fullmatch(iface) or iface in {".", ".."}:
        raise ValueError(f"invalid network interface name: {iface!r}")
    addr_path = sys_net_root / iface / "address"
    raw = addr_path.read_text(encoding="utf-8").strip().lower()
    if not _MAC_RE.fullmatch(raw):
        raise ValueError(f"malformed MAC address in {addr_path}: {raw!r}")
    device_id = raw.replace(":", "")
    if device_id in {_ZERO_DEVICE_ID, _BROADCAST_DEVICE_ID} or not DEVICE_ID_RE.fullmatch(
        device_id
    ):
        raise ValueError(f"unusable MAC address for device_id: {raw!r}")
    return device_id


def ensure_private_dir(path: Path) -> Path:
    """Create `path` if missing and enforce `0700` directory permissions."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _validate_agent_identity(cfg: LinuxAgentConfig) -> None:
    if not DEVICE_ID_RE.fullmatch(cfg.device_id):
        raise ValueError(f"device_id must match ^[0-9a-f]{{12}}$, got {cfg.device_id!r}")
    if cfg.parent_device_id is not None and not DEVICE_ID_RE.fullmatch(cfg.parent_device_id):
        raise ValueError(
            f"parent_device_id must match ^[0-9a-f]{{12}}$, got {cfg.parent_device_id!r}"
        )
    if cfg.power_class not in POWER_CLASSES:
        raise ValueError(f"power_class must be one of {POWER_CLASSES}, got {cfg.power_class!r}")
    if cfg.power_class == "sleepy" and (
        cfg.expected_wake_interval_s is None or cfg.expected_wake_interval_s <= 0
    ):
        raise ValueError("power_class='sleepy' requires positive expected_wake_interval_s")


def _validate_agent_bounds(cfg: LinuxAgentConfig) -> None:
    if not cfg.api_base.strip():
        raise ValueError("api_base must not be empty")
    if not cfg.mqtt_host.strip():
        raise ValueError("mqtt_host must not be empty")
    if not (1 <= cfg.mqtt_port <= 65535):
        raise ValueError(f"mqtt_port out of range: {cfg.mqtt_port}")
    if cfg.ota_slot_size <= 0 or cfg.max_artifact_bytes <= 0:
        raise ValueError("ota_slot_size and max_artifact_bytes must be positive")
    if cfg.confirm_timeout_s <= 0:
        raise ValueError("confirm_timeout_s must be positive")
    if cfg.hb_s <= 0:
        raise ValueError("hb_s must be positive")
    if cfg.slot_backend not in SLOT_BACKENDS:
        raise ValueError(f"slot_backend must be one of {SLOT_BACKENDS}, got {cfg.slot_backend!r}")
    if cfg.require_signature and not cfg.signing_pubkeys_pem:
        raise ValueError("require_signature=True requires at least one signing public key")


@dataclass(slots=True)
class LinuxAgentConfig:
    """Configuration for the standalone Linux / Raspberry Pi OTA agent."""

    device_id: str
    api_base: str
    mqtt_host: str
    mqtt_port: int = 8883
    mqtt_tls: bool = True
    ca_cert_path: Path | None = None
    client_cert_path: Path | None = None
    client_key_path: Path | None = None
    platform_type: str = "linux-arm64"
    fw_version: str = "0.1.0"
    agent_version: str = "0.1.0"
    link_type: str = "ethernet"
    ssid: str | None = None
    known_networks: int | None = None
    power_class: str = "always_on"
    expected_wake_interval_s: int | None = None
    parent_device_id: str | None = None
    partition_layout: str = "unknown"
    ota_slot_size: int = DEFAULT_OTA_SLOT_SIZE
    partition_table_sha256: str | None = None
    flash_chip_size: int | None = None
    signing_pubkeys_pem: tuple[str, ...] = ()
    require_signature: bool = True
    confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S
    hb_s: int = DEFAULT_HB_S
    state_dir: Path = field(default_factory=lambda: Path("/var/lib/fleetforge"))
    max_artifact_bytes: int = DEFAULT_OTA_SLOT_SIZE
    download_timeout_s: float = 30.0
    download_max_retries: int = 5
    backoff_base_s: float = 0.5
    allow_http: bool = False
    safe_mode_crash_threshold: int = 3
    safe_mode_window_s: int = 60
    slot_backend: str = "directory"
    slot_a_path: Path | None = None
    slot_b_path: Path | None = None
    boot_dir: Path | None = None
    slot_a_partition: int = 2
    slot_b_partition: int = 3
    selftest_cmd: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        _validate_agent_identity(self)
        _validate_agent_bounds(self)
        if self.partition_table_sha256 is None:
            self.partition_table_sha256 = compute_partition_table_sha256(
                0,
                self.ota_slot_size,
                self.ota_slot_size,
            )


def _optional_path(raw: object, *, base_dir: Path) -> Path | None:
    if raw is None or raw == "":
        return None
    candidate = Path(str(raw))
    return candidate if candidate.is_absolute() else (base_dir / candidate).resolve()


def _load_pubkey_ring(raw: Mapping[str, Any], *, base_dir: Path) -> tuple[str, ...]:
    keys: list[str] = []
    inline = raw.get("signing_pubkeys_pem")
    if isinstance(inline, list):
        keys.extend(str(item) for item in inline if str(item).strip())
    paths = raw.get("signing_pubkey_paths")
    if isinstance(paths, list):
        for item in paths:
            p = _optional_path(item, base_dir=base_dir)
            if p is not None:
                keys.append(p.read_text(encoding="utf-8"))
    return tuple(keys)


def load_config(path: Path) -> LinuxAgentConfig:
    """Load `LinuxAgentConfig` from JSON, resolving relative paths and securing `state_dir`."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config file must contain a JSON object")
    base_dir = path.resolve().parent

    device_id = raw.get("device_id")
    if not device_id and raw.get("mac_iface"):
        device_id = read_mac_device_id(str(raw["mac_iface"]))
    if not isinstance(device_id, str):
        raise ValueError("config requires 'device_id' or 'mac_iface'")

    state_dir = _optional_path(raw.get("state_dir"), base_dir=base_dir) or Path(
        "/var/lib/fleetforge"
    )
    ensure_private_dir(state_dir)

    raw_selftest = raw.get("selftest_cmd")
    selftest_cmd = (
        tuple(str(part) for part in raw_selftest)
        if isinstance(raw_selftest, list) and raw_selftest
        else None
    )

    return LinuxAgentConfig(
        device_id=device_id,
        api_base=str(raw["api_base"]),
        mqtt_host=str(raw["mqtt_host"]),
        mqtt_port=int(raw.get("mqtt_port", 8883)),
        mqtt_tls=bool(raw.get("mqtt_tls", True)),
        ca_cert_path=_optional_path(raw.get("ca_cert_path"), base_dir=base_dir),
        client_cert_path=_optional_path(raw.get("client_cert_path"), base_dir=base_dir),
        client_key_path=_optional_path(raw.get("client_key_path"), base_dir=base_dir),
        platform_type=str(raw.get("platform_type", "linux-arm64")),
        fw_version=str(raw.get("fw_version", "0.1.0")),
        agent_version=str(raw.get("agent_version", "0.1.0")),
        link_type=str(raw.get("link_type", "ethernet")),
        ssid=raw.get("ssid"),
        known_networks=raw.get("known_networks"),
        power_class=str(raw.get("power_class", "always_on")),
        expected_wake_interval_s=raw.get("expected_wake_interval_s"),
        parent_device_id=raw.get("parent_device_id"),
        partition_layout=str(raw.get("partition_layout", "unknown")),
        ota_slot_size=int(raw.get("ota_slot_size", DEFAULT_OTA_SLOT_SIZE)),
        partition_table_sha256=raw.get("partition_table_sha256"),
        flash_chip_size=raw.get("flash_chip_size"),
        signing_pubkeys_pem=_load_pubkey_ring(raw, base_dir=base_dir),
        require_signature=bool(raw.get("require_signature", True)),
        confirm_timeout_s=float(raw.get("confirm_timeout_s", DEFAULT_CONFIRM_TIMEOUT_S)),
        hb_s=int(raw.get("hb_s", DEFAULT_HB_S)),
        state_dir=state_dir,
        max_artifact_bytes=int(raw.get("max_artifact_bytes", DEFAULT_OTA_SLOT_SIZE)),
        download_timeout_s=float(raw.get("download_timeout_s", 30.0)),
        download_max_retries=int(raw.get("download_max_retries", 5)),
        backoff_base_s=float(raw.get("backoff_base_s", 0.5)),
        allow_http=bool(raw.get("allow_http", False)),
        safe_mode_crash_threshold=int(raw.get("safe_mode_crash_threshold", 3)),
        safe_mode_window_s=int(raw.get("safe_mode_window_s", 60)),
        slot_backend=str(raw.get("slot_backend", "directory")),
        slot_a_path=_optional_path(raw.get("slot_a_path"), base_dir=base_dir),
        slot_b_path=_optional_path(raw.get("slot_b_path"), base_dir=base_dir),
        boot_dir=_optional_path(raw.get("boot_dir"), base_dir=base_dir),
        slot_a_partition=int(raw.get("slot_a_partition", 2)),
        slot_b_partition=int(raw.get("slot_b_partition", 3)),
        selftest_cmd=selftest_cmd,
    )


def build_announce_identity(
    config: LinuxAgentConfig,
    *,
    fw_version: str,
    rollback_capable: bool | None,
    capabilities: list[str],
    reset_reason: str | None,
    safe_mode: bool,
    secrets_rev: int | None,
) -> dict[str, Any]:
    """Build the `up/announce` / `POST /v1/enroll` identity dictionary."""
    payload: dict[str, Any] = {
        "proto": 1,
        "device_id": config.device_id,
        "platform_type": config.platform_type,
        "fw_version": fw_version,
        "agent_version": config.agent_version,
        "link_type": config.link_type,
        "ssid": config.ssid,
        "known_networks": config.known_networks,
        "power_class": config.power_class,
        "expected_wake_interval_s": config.expected_wake_interval_s,
        "parent_device_id": config.parent_device_id,
        "partition_layout": config.partition_layout,
        "ota_slot_size": config.ota_slot_size,
        "flash_chip_size": config.flash_chip_size,
        "partition_table_sha256": config.partition_table_sha256,
        "rollback_capable": rollback_capable,
        "capabilities": capabilities,
        "reset_reason": reset_reason,
    }
    if safe_mode:
        payload["safe_mode"] = True
    if secrets_rev is not None:
        payload["secrets_rev"] = secrets_rev
    return payload
