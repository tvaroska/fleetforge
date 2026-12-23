"""Per-device X.509 mTLS certificate lifecycle and CRL management (`S-3`).

Transport-agnostic core service (no `fastapi` or `fleetforge.api` imports).
Revocation helpers guard on `to_regclass('device_certificates')` so core OTA flows
(decommission, transfer, re-enroll) remain safe on pre-`0024` schemas.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from fleetforge.broker.mtls import CrlPublisher, CrlPublishError, create_crl_publisher
from fleetforge.config import Settings
from fleetforge.db.models_certs import DeviceCertificate
from fleetforge.db.models_devices import Device
from fleetforge.tls_ca import (
    CaBundle,
    IssuedDeviceCert,
    TlsConfigError,
    build_crl_pem,
    load_ca_bundle,
    sign_device_csr,
)

logger = logging.getLogger(__name__)

VALID_REVOKE_REASONS = frozenset(
    {
        "unspecified",
        "key_compromise",
        "superseded",
        "cessation_of_operation",
        "decommissioned",
        "project_transfer",
        "re_enrolled",
    }
)


MAX_ACTIVE_CERTS_PER_DEVICE = 2
SELF_ROTATE_BLOCKED_REASONS = frozenset(
    {"key_compromise", "cessation_of_operation", "decommissioned"}
)
_CRL_EXPIRY_SKEW = dt.timedelta(minutes=5)
_CRL_LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtext('fleetforge:mtls:crl'))")


class MtlsNotConfiguredError(TlsConfigError):
    """mTLS is disabled or missing its CA certificate/key."""


class ActiveCertLimitError(ValueError):
    """Device already holds `MAX_ACTIVE_CERTS_PER_DEVICE` active certificates."""


def load_mtls_ca(settings: Settings, *, require_key: bool = True) -> CaBundle:
    """Load the configured mTLS CA bundle from `settings`, failing closed."""
    if require_key and not settings.mtls_enabled:
        raise MtlsNotConfiguredError("device mTLS is disabled (set MTLS_ENABLED=true)")
    if not settings.mtls_ca_cert_pem or not settings.mtls_ca_cert_pem.strip():
        raise MtlsNotConfiguredError("MTLS_CA_CERT_PEM is not configured")
    if require_key and (not settings.mtls_ca_key_pem or not settings.mtls_ca_key_pem.strip()):
        raise MtlsNotConfiguredError("MTLS_CA_KEY_PEM is not configured")
    bundle = load_ca_bundle(
        settings.mtls_ca_cert_pem,
        settings.mtls_ca_key_pem if require_key else None,
    )
    if require_key and not bundle.can_sign:
        raise MtlsNotConfiguredError("MTLS_CA_KEY_PEM is not configured")
    return bundle


async def _has_certs_table(session: AsyncSession) -> bool:
    return (await session.scalar(text("SELECT to_regclass('device_certificates')"))) is not None


async def issue_device_certificate(
    session: AsyncSession,
    *,
    ca: CaBundle,
    device_id: str,
    project_id: uuid.UUID,
    csr_pem: str,
    ttl_days: int,
    issued_by: str,
    now: dt.datetime,
    revoke_previous: bool = False,
    revoke_reason: str = "superseded",
) -> tuple[DeviceCertificate, IssuedDeviceCert, int]:
    """Sign `csr_pem` and insert a `DeviceCertificate` row without committing."""
    if not await _has_certs_table(session):
        raise MtlsNotConfiguredError("device_certificates table is not migrated yet")
    issued = sign_device_csr(
        ca=ca,
        csr_pem=csr_pem,
        device_id=device_id,
        ttl_days=ttl_days,
        now=now,
    )
    revoked_count = 0
    if revoke_previous:
        revoked_count = await revoke_all_device_certificates(
            session,
            device_id=device_id,
            reason=revoke_reason,
            now=now,
        )
    else:
        active_count = int(
            (
                await session.scalar(
                    select(func.count())
                    .select_from(DeviceCertificate)
                    .where(
                        DeviceCertificate.device_id == device_id,
                        DeviceCertificate.revoked_at.is_(None),
                        DeviceCertificate.not_after >= now,
                    )
                )
            )
            or 0
        )
        if active_count >= MAX_ACTIVE_CERTS_PER_DEVICE:
            raise ActiveCertLimitError(
                f"device already has {active_count} active certificates "
                f"(max {MAX_ACTIVE_CERTS_PER_DEVICE}); pass revoke_previous=true"
            )
    row = DeviceCertificate(
        device_id=device_id,
        project_id=project_id,
        serial_hex=issued.serial_hex,
        fingerprint_sha256=issued.fingerprint_sha256,
        subject_cn=issued.subject_cn,
        cert_pem=issued.cert_pem,
        not_before=issued.not_before,
        not_after=issued.not_after,
        issued_by=issued_by,
        created_at=now,
    )
    session.add(row)
    await session.flush()
    return row, issued, revoked_count


async def self_rotate_block_reason(session: AsyncSession, *, device_id: str) -> str | None:
    """Return the blocking revocation reason if the device's latest cert forbids self-rotation."""
    if not await _has_certs_table(session):
        return None
    latest = await session.scalar(
        select(DeviceCertificate)
        .where(DeviceCertificate.device_id == device_id)
        .order_by(DeviceCertificate.created_at.desc(), DeviceCertificate.serial_hex.desc())
        .limit(1)
    )
    if (
        latest is not None
        and latest.revoked_at is not None
        and latest.revoked_reason in SELF_ROTATE_BLOCKED_REASONS
    ):
        return latest.revoked_reason
    return None


async def list_device_certificates(
    session: AsyncSession,
    *,
    device_id: str,
    project_id: uuid.UUID,
    limit: int = 100,
) -> list[DeviceCertificate]:
    """List certificates for `(device_id, project_id)`, active first then newest first."""
    if not await _has_certs_table(session):
        return []
    stmt = (
        select(DeviceCertificate)
        .where(
            DeviceCertificate.device_id == device_id,
            DeviceCertificate.project_id == project_id,
        )
        .order_by(
            DeviceCertificate.revoked_at.is_not(None).asc(),
            DeviceCertificate.created_at.desc(),
            DeviceCertificate.serial_hex.desc(),
        )
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def revoke_device_certificate(
    session: AsyncSession,
    *,
    device_id: str,
    project_id: uuid.UUID,
    serial_hex: str,
    reason: str,
    now: dt.datetime,
) -> tuple[DeviceCertificate | None, bool]:
    """Revoke one certificate for `(device_id, project_id)`. Returns `(row, newly_revoked)`."""
    if reason not in VALID_REVOKE_REASONS:
        raise ValueError(f"unsupported revocation reason: {reason!r}")
    if not await _has_certs_table(session):
        return None, False
    normalized = serial_hex.strip().lower().lstrip("0") or "0"
    row = await session.scalar(
        select(DeviceCertificate)
        .where(
            DeviceCertificate.device_id == device_id,
            DeviceCertificate.project_id == project_id,
            DeviceCertificate.serial_hex == normalized,
        )
        .with_for_update()
    )
    if row is None:
        return None, False
    if row.revoked_at is not None:
        return row, False
    row.revoked_at = now
    row.revoked_reason = reason
    await session.flush()
    return row, True


async def revoke_all_device_certificates(
    session: AsyncSession,
    *,
    device_id: str,
    reason: str,
    now: dt.datetime,
) -> int:
    """Revoke every active certificate for `device_id` (no-op on pre-`0024` schemas)."""
    if reason not in VALID_REVOKE_REASONS:
        raise ValueError(f"unsupported revocation reason: {reason!r}")
    if not await _has_certs_table(session):
        return 0
    result = await session.execute(
        update(DeviceCertificate)
        .where(
            DeviceCertificate.device_id == device_id,
            DeviceCertificate.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoked_reason=reason)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def is_client_cert_active(
    session: AsyncSession,
    *,
    device_id: str,
    serial_hex: str,
    fingerprint_sha256: str,
    now: dt.datetime,
) -> bool:
    """Return True iff the certificate is issued, unrevoked, in-window, and belongs to a live device."""
    normalized_serial = serial_hex.strip().lower().lstrip("0") or "0"
    stmt = (
        select(DeviceCertificate.id)
        .join(Device, Device.device_id == DeviceCertificate.device_id)
        .where(
            DeviceCertificate.device_id == device_id,
            DeviceCertificate.serial_hex == normalized_serial,
            DeviceCertificate.fingerprint_sha256 == fingerprint_sha256.lower(),
            DeviceCertificate.project_id == Device.project_id,
            DeviceCertificate.revoked_at.is_(None),
            DeviceCertificate.not_before <= now,
            DeviceCertificate.not_after >= now,
            Device.decommissioned_at.is_(None),
        )
        .limit(1)
    )
    return (await session.scalar(stmt)) is not None


async def build_current_crl_pem(
    session: AsyncSession,
    *,
    ca: CaBundle,
    ttl_hours: int,
    now: dt.datetime,
) -> str:
    """Build a signed PEM CRL covering every unexpired revoked row in `device_certificates`."""
    if not await _has_certs_table(session):
        return build_crl_pem(ca=ca, revoked=(), ttl_hours=ttl_hours, now=now)
    rows = (
        await session.execute(
            select(DeviceCertificate.serial_hex, DeviceCertificate.revoked_at)
            .where(
                DeviceCertificate.revoked_at.is_not(None),
                DeviceCertificate.not_after >= now - _CRL_EXPIRY_SKEW,
            )
            .order_by(DeviceCertificate.revoked_at.asc(), DeviceCertificate.serial_hex.asc())
        )
    ).all()
    revoked = [(str(serial), rev_at) for serial, rev_at in rows if rev_at is not None]
    return build_crl_pem(ca=ca, revoked=revoked, ttl_hours=ttl_hours, now=now)


async def refresh_crl_best_effort(
    session: AsyncSession,
    *,
    settings: Settings,
    now: dt.datetime,
    publisher: CrlPublisher | None = None,
) -> bool:
    """Rebuild and publish the CRL under an advisory lock if mTLS signing is configured.

    Pass a dedicated session (or snapshot ORM rows beforehand): on error, `rollback()`
    expires all ORM instances attached to `session` even with `expire_on_commit=False`.
    """
    if not settings.mtls_enabled or (publisher is None and not settings.mtls_crl_path):
        return False
    target = publisher if publisher is not None else create_crl_publisher(settings.mtls_crl_path)
    try:
        if not await _has_certs_table(session):
            return False
        ca = load_mtls_ca(settings, require_key=True)
        await session.execute(_CRL_LOCK_SQL)
        crl_pem = await build_current_crl_pem(
            session, ca=ca, ttl_hours=settings.mtls_crl_ttl_hours, now=now
        )
        published = target.publish_crl(crl_pem)
        await session.commit()
        return published
    except (TlsConfigError, CrlPublishError, SQLAlchemyError, OSError) as exc:
        try:
            await session.rollback()
        except SQLAlchemyError:
            pass
        logger.warning("mTLS CRL refresh failed: %s", exc)
        return False
