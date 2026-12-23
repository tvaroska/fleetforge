"""Mosquitto mTLS CRL publishing Port/Adapters and listener config renderer (`S-3`).

Mosquitto's existing two `%u` pattern ACLs in `mosquitto/acl` stay untouched: the
optional mTLS listener sets `use_identity_as_username true` and `require_certificate true`,
binding `%u` to the CA-signed certificate's `CN` (strictly the 12-hex `device_id`).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Protocol

from fleetforge.tls_ca import write_crl_atomic

logger = logging.getLogger(__name__)


class CrlPublishError(RuntimeError):
    """Writing or publishing an updated X.509 CRL failed."""


class CrlPublisher(Protocol):
    """Port for delivering a freshly signed PEM CRL to TLS-terminating brokers/proxies."""

    def publish_crl(self, crl_pem: str) -> bool:
        """Persist `crl_pem`. Returns `True` when written, `False` when unconfigured."""
        ...


class NullCrlPublisher:
    """No-op CRL publisher when `MTLS_CRL_PATH` is unset."""

    def publish_crl(self, crl_pem: str) -> bool:
        del crl_pem
        return False


class FileCrlPublisher:
    """Atomically writes the PEM CRL to a shared volume mounted by Mosquitto and nginx."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def publish_crl(self, crl_pem: str) -> bool:
        try:
            write_crl_atomic(self.path, crl_pem)
        except OSError as exc:
            raise CrlPublishError(f"cannot write CRL to {self.path}: {exc}") from exc
        logger.info("updated mTLS CRL at %s (%d bytes)", self.path, len(crl_pem))
        return True


def create_crl_publisher(crl_path: str | None) -> CrlPublisher:
    """Select `FileCrlPublisher` when `crl_path` is set, else `NullCrlPublisher`."""
    if crl_path is None or not crl_path.strip():
        return NullCrlPublisher()
    return FileCrlPublisher(Path(crl_path.strip()))


def render_mosquitto_mtls_conf(
    *,
    port: int = 8883,
    cafile: str = "/mosquitto/certs/ca.pem",
    certfile: str = "/mosquitto/certs/server.pem",
    keyfile: str = "/mosquitto/certs/server.key",
    crlfile: str | None = "/mosquitto/crl/crl.pem",
    require_certificate: bool = True,
    tls_version: str = "tlsv1.2",
) -> str:
    """Render an optional Mosquitto TLS/mTLS listener drop-in (`conf.d/30-mtls.conf`)."""
    if not 1 <= port <= 65535:
        raise ValueError(f"invalid MQTT TLS port: {port}")
    if tls_version not in {"tlsv1.2", "tlsv1.3"}:
        raise ValueError(f"unsupported tls_version: {tls_version!r}")
    for label, value in (
        ("cafile", cafile),
        ("certfile", certfile),
        ("keyfile", keyfile),
        ("crlfile", crlfile or ""),
    ):
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"{label} must not contain control characters")
    if not cafile or not certfile or not keyfile:
        raise ValueError("cafile, certfile, and keyfile are required")

    lines = [
        "# Optional Fleetforge Mosquitto TLS/mTLS listener (S-3 / S-4).",
        "# Mount into /mosquitto/config/conf.d/30-mtls.conf when certificates are present.",
        f"listener {port}",
        "protocol mqtt",
        f"cafile {cafile}",
        f"certfile {certfile}",
        f"keyfile {keyfile}",
        f"tls_version {tls_version}",
    ]
    if require_certificate:
        lines.extend(
            [
                "require_certificate true",
                "use_identity_as_username true",
            ]
        )
        if crlfile:
            lines.append(f"crlfile {crlfile}")
    else:
        lines.append("require_certificate false")
    return "\n".join(lines) + "\n"
