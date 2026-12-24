"""Validated configuration loader for `edge_relay` (`V3-1`)."""

from __future__ import annotations

import json
import re
import ssl
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEVICE_ID_RE = re.compile(r"\A[0-9a-f]{12}\Z")
SHA256_HEX_RE = re.compile(r"\A[0-9a-f]{64}\Z")
MIN_CACHE_BYTES = 2 * 1024 * 1024
DEFAULT_CACHE_BYTES = 128 * 1024 * 1024


class EdgeRelayConfigError(ValueError):
    """Raised when an `edge_relay` configuration file or field is invalid."""


def validate_device_id(value: str, *, field_name: str = "device_id") -> str:
    if not isinstance(value, str) or not DEVICE_ID_RE.match(value):
        raise EdgeRelayConfigError(f"{field_name} must be 12 lowercase hex digits, got {value!r}")
    return value


def validate_http_origin(raw: str, *, field_name: str) -> str:
    cleaned = raw.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise EdgeRelayConfigError(f"{field_name} must be an http:// or https:// origin")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise EdgeRelayConfigError(f"{field_name} must not carry credentials, query, or fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise EdgeRelayConfigError(f"{field_name} has an invalid port") from exc
    return cleaned


@dataclass(frozen=True, slots=True)
class EdgeRelayConfig:
    """Validated runtime settings for one UGV / field edge-relay gateway."""

    gateway_id: str
    upstream_api_base: str
    gateway_mqtt_password: str
    relay_public_base_url: str
    upstream_mqtt_host: str = "127.0.0.1"
    upstream_mqtt_port: int = 8883
    upstream_mqtt_tls: bool = True
    local_mqtt_host: str = "127.0.0.1"
    local_mqtt_port: int = 1883
    local_mqtt_username: str | None = None
    local_mqtt_password: str | None = None
    http_bind_host: str = "0.0.0.0"  # noqa: S104 - gateway LAN/AP artifact listener
    http_bind_port: int = 8088
    cache_dir: Path = field(default_factory=lambda: Path("/var/lib/fleetforge-relay/cache"))
    cache_max_bytes: int = DEFAULT_CACHE_BYTES
    spool_dir: Path = field(default_factory=lambda: Path("/var/lib/fleetforge-relay/spool"))
    ca_cert_path: Path | None = None
    allowed_child_ids: tuple[str, ...] = ()
    sync_interval_s: float = 15.0
    http_timeout_s: float = 20.0
    max_artifact_bytes: int = 16 * 1024 * 1024

    def __post_init__(self) -> None:
        validate_device_id(self.gateway_id, field_name="gateway_id")
        validate_http_origin(self.upstream_api_base, field_name="upstream_api_base")
        validate_http_origin(self.relay_public_base_url, field_name="relay_public_base_url")
        if not self.gateway_mqtt_password:
            raise EdgeRelayConfigError("gateway_mqtt_password must be non-empty")
        if not 1 <= self.upstream_mqtt_port <= 65535:
            raise EdgeRelayConfigError("upstream_mqtt_port must be in 1..65535")
        if not 1 <= self.local_mqtt_port <= 65535:
            raise EdgeRelayConfigError("local_mqtt_port must be in 1..65535")
        if not 0 <= self.http_bind_port <= 65535:
            raise EdgeRelayConfigError("http_bind_port must be in 0..65535")
        if self.cache_max_bytes < MIN_CACHE_BYTES:
            raise EdgeRelayConfigError(f"cache_max_bytes must be >= {MIN_CACHE_BYTES}")
        if self.sync_interval_s < 0.5:
            raise EdgeRelayConfigError("sync_interval_s must be >= 0.5")
        if self.http_timeout_s < 1.0:
            raise EdgeRelayConfigError("http_timeout_s must be >= 1.0")
        for child_id in self.allowed_child_ids:
            validate_device_id(child_id, field_name="allowed_child_ids[]")
            if child_id == self.gateway_id:
                raise EdgeRelayConfigError("gateway_id cannot appear in allowed_child_ids")

    def build_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if self.ca_cert_path is not None:
            ctx.load_verify_locations(cafile=str(self.ca_cert_path))
        return ctx


def load_config(path: Path) -> EdgeRelayConfig:
    """Load and validate an `EdgeRelayConfig` from a JSON file."""
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EdgeRelayConfigError(f"cannot read relay config {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise EdgeRelayConfigError("relay config root must be a JSON object")

    children_raw = raw.get("allowed_child_ids") or []
    if not isinstance(children_raw, list) or not all(isinstance(c, str) for c in children_raw):
        raise EdgeRelayConfigError("allowed_child_ids must be a list of 12-hex device IDs")

    ca_raw = raw.get("ca_cert_path")
    ca_path = Path(ca_raw) if isinstance(ca_raw, str) and ca_raw.strip() else None

    return EdgeRelayConfig(
        gateway_id=str(raw.get("gateway_id") or ""),
        upstream_api_base=str(raw.get("upstream_api_base") or "").rstrip("/"),
        gateway_mqtt_password=str(raw.get("gateway_mqtt_password") or ""),
        relay_public_base_url=str(raw.get("relay_public_base_url") or "").rstrip("/"),
        upstream_mqtt_host=str(raw.get("upstream_mqtt_host") or "127.0.0.1"),
        upstream_mqtt_port=int(raw.get("upstream_mqtt_port", 8883)),
        upstream_mqtt_tls=bool(raw.get("upstream_mqtt_tls", True)),
        local_mqtt_host=str(raw.get("local_mqtt_host") or "127.0.0.1"),
        local_mqtt_port=int(raw.get("local_mqtt_port", 1883)),
        local_mqtt_username=(
            str(raw["local_mqtt_username"]) if raw.get("local_mqtt_username") else None
        ),
        local_mqtt_password=(
            str(raw["local_mqtt_password"]) if raw.get("local_mqtt_password") else None
        ),
        http_bind_host=str(raw.get("http_bind_host") or "0.0.0.0"),  # noqa: S104
        http_bind_port=int(raw.get("http_bind_port", 8088)),
        cache_dir=Path(str(raw.get("cache_dir") or "/var/lib/fleetforge-relay/cache")),
        cache_max_bytes=int(raw.get("cache_max_bytes", DEFAULT_CACHE_BYTES)),
        spool_dir=Path(str(raw.get("spool_dir") or "/var/lib/fleetforge-relay/spool")),
        ca_cert_path=ca_path,
        allowed_child_ids=tuple(dict.fromkeys(children_raw)),
        sync_interval_s=float(raw.get("sync_interval_s", 15.0)),
        http_timeout_s=float(raw.get("http_timeout_s", 20.0)),
        max_artifact_bytes=int(raw.get("max_artifact_bytes", 16 * 1024 * 1024)),
    )
