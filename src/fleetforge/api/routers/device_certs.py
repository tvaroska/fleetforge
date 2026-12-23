"""Per-device X.509 mTLS certificate lifecycle, CA, and CRL endpoints (`S-3`). **CRITICAL.**

Operator routes are project-scoped via `check_project_access` with a uniform 404 for
unknown, decommissioned, or cross-project devices. `POST /v1/device-certs/rotate` is
authenticated with the board's own HTTP Basic `device_id:mqtt_password` credential and
always uses the server-configured `MTLS_CERT_TTL_DAYS`. `GET /v1/mtls/crl.pem` is
restricted to unpinned superadmins so project-scoped callers cannot enumerate revoked
serials from other projects.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from fleetforge.api.deps import (
    FORBIDDEN,
    READ_SCOPES,
    AdminDep,
    SessionMakerDep,
    SettingsDep,
    UnpinnedAdminDep,
    bearer_scheme,
    check_project_access,
    client_key,
    cookie_scheme,
)
from fleetforge.api.router_helpers import INVALID_DEVICE_CREDENTIAL, authenticate_device_basic
from fleetforge.auth.ratelimit import FixedWindowLimiter
from fleetforge.clock import now_utc
from fleetforge.config import Settings
from fleetforge.db.models import Device, ProjectRole
from fleetforge.db.models_certs import DeviceCertificate
from fleetforge.device_certs import (
    ActiveCertLimitError,
    build_current_crl_pem,
    issue_device_certificate,
    list_device_certificates,
    load_mtls_ca,
    refresh_crl_best_effort,
    revoke_device_certificate,
    self_rotate_block_reason,
)
from fleetforge.tls_ca import MAX_CSR_PEM_BYTES, CaBundle, CsrValidationError, TlsConfigError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["device-certs"])

_ADMIN_AUTH_DEPS = [Depends(bearer_scheme), Depends(cookie_scheme)]
_CERT_WRITE_SCOPES = "enroll"
_SERIAL_HEX_RE = re.compile(r"^[0-9a-fA-F]{1,64}$")
_MTLS_UNAVAILABLE = "device mTLS is not configured on this server"
_SELF_ROTATE_PER_DEVICE = 10
_SELF_ROTATE_GLOBAL = 120
_SELF_ROTATE_PER_IP = 30
_SELF_ROTATE_IP_GLOBAL = 300


def _self_rotate_limiters(request: Request) -> tuple[FixedWindowLimiter, FixedWindowLimiter]:
    ip_lim: FixedWindowLimiter | None = getattr(request.app.state, "cert_rotate_ip_limiter", None)
    if ip_lim is None:
        ip_lim = FixedWindowLimiter(
            per_key=_SELF_ROTATE_PER_IP, per_global=_SELF_ROTATE_IP_GLOBAL, window_s=60.0
        )
        request.app.state.cert_rotate_ip_limiter = ip_lim
    dev_lim: FixedWindowLimiter | None = getattr(request.app.state, "cert_rotate_dev_limiter", None)
    if dev_lim is None:
        dev_lim = FixedWindowLimiter(
            per_key=_SELF_ROTATE_PER_DEVICE, per_global=_SELF_ROTATE_GLOBAL, window_s=60.0
        )
        request.app.state.cert_rotate_dev_limiter = dev_lim
    return ip_lim, dev_lim


RevokeReason = Literal[
    "unspecified",
    "key_compromise",
    "superseded",
    "cessation_of_operation",
]


class DeviceCertSummary(BaseModel):
    """Metadata for one issued per-device X.509 client certificate."""

    serial_hex: str
    fingerprint_sha256: str
    subject_cn: str
    not_before: dt.datetime
    not_after: dt.datetime
    revoked_at: dt.datetime | None = None
    revoked_reason: str | None = None
    issued_by: str | None = None
    created_at: dt.datetime


class DeviceCertList(BaseModel):
    """Certificates recorded for a single device, newest first."""

    device_id: str
    certificates: list[DeviceCertSummary]


class DeviceCertRotateRequest(BaseModel):
    """Operator-initiated CSR signing request for an enrolled device."""

    model_config = ConfigDict(extra="forbid")

    csr_pem: str = Field(min_length=1, max_length=MAX_CSR_PEM_BYTES)
    revoke_previous: bool = True
    ttl_days: int | None = Field(default=None, ge=1, le=3650)


class DeviceSelfCertRotateRequest(BaseModel):
    """Device-initiated CSR rotation request (TTL fixed by server policy)."""

    model_config = ConfigDict(extra="forbid")

    csr_pem: str = Field(min_length=1, max_length=MAX_CSR_PEM_BYTES)
    revoke_previous: bool = True


class DeviceCertIssued(BaseModel):
    """Signed client certificate returned on rotation."""

    device_id: str
    serial_hex: str
    fingerprint_sha256: str
    client_cert_pem: str
    ca_cert_pem: str
    not_before: dt.datetime
    not_after: dt.datetime
    revoked_previous_count: int


class DeviceCertRevokeRequest(BaseModel):
    """Optional revocation reason for `POST /v1/devices/{device_id}/certs/{serial_hex}/revoke`."""

    model_config = ConfigDict(extra="forbid")

    reason: RevokeReason = "unspecified"


def _no_such_device(device_id: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"no such device: {device_id}")


def _no_such_cert(serial_hex: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"no such certificate: {serial_hex}")


async def _live_device_or_404(
    session: AsyncSession, device_id: str, *, for_update: bool = False
) -> Device:
    device = await session.get(Device, device_id, with_for_update=for_update)
    if device is None or device.decommissioned_at is not None:
        raise _no_such_device(device_id)
    return device


def _load_ca_or_503(settings: Settings, *, require_key: bool) -> CaBundle:
    try:
        return load_mtls_ca(settings, require_key=require_key)
    except TlsConfigError as exc:
        logger.warning("mTLS CA unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MTLS_UNAVAILABLE,
        ) from None


def _redact_issued_by(raw: str | None) -> str | None:
    if raw is None:
        return None
    # Keep raw token UUIDs audit-only (DB/logs), never surfaced to project viewers.
    if raw.startswith("token:"):
        return "operator"
    if raw.startswith("enroll:"):
        return "enrollment"
    return raw


def _to_summary(row: DeviceCertificate) -> DeviceCertSummary:
    return DeviceCertSummary(
        serial_hex=row.serial_hex,
        fingerprint_sha256=row.fingerprint_sha256,
        subject_cn=row.subject_cn,
        not_before=row.not_before,
        not_after=row.not_after,
        revoked_at=row.revoked_at,
        revoked_reason=row.revoked_reason,
        issued_by=_redact_issued_by(row.issued_by),
        created_at=row.created_at,
    )


async def _issue_or_http_error(
    session: AsyncSession,
    *,
    ca: CaBundle,
    device: Device,
    csr_pem: str,
    ttl_days: int,
    issued_by: str,
    revoke_previous: bool,
    now: dt.datetime,
) -> tuple[DeviceCertIssued, int]:
    try:
        _, issued, revoked_count = await issue_device_certificate(
            session,
            ca=ca,
            device_id=device.device_id,
            project_id=device.project_id,
            csr_pem=csr_pem,
            ttl_days=ttl_days,
            issued_by=issued_by,
            now=now,
            revoke_previous=revoke_previous,
            revoke_reason="superseded",
        )
    except ActiveCertLimitError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None
    except CsrValidationError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"invalid csr_pem: {exc}",
        ) from None
    except TlsConfigError as exc:
        await session.rollback()
        logger.warning("mTLS signing failed for %s: %s", device.device_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MTLS_UNAVAILABLE,
        ) from None

    return (
        DeviceCertIssued(
            device_id=device.device_id,
            serial_hex=issued.serial_hex,
            fingerprint_sha256=issued.fingerprint_sha256,
            client_cert_pem=issued.cert_pem,
            ca_cert_pem=issued.ca_cert_pem,
            not_before=issued.not_before,
            not_after=issued.not_after,
            revoked_previous_count=revoked_count,
        ),
        revoked_count,
    )


@router.get(
    "/devices/{device_id}/certs",
    response_model=DeviceCertList,
    dependencies=_ADMIN_AUTH_DEPS,
    summary="List X.509 client certificates issued to a device",
)
async def list_certs(
    device_id: str,
    admin: AdminDep,
    sessionmaker: SessionMakerDep,
) -> DeviceCertList:
    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.VIEWER,
            required_scope="read",
            not_found=_no_such_device(device_id),
        )
        rows = await list_device_certificates(
            session, device_id=device_id, project_id=device.project_id
        )
    return DeviceCertList(device_id=device_id, certificates=[_to_summary(r) for r in rows])


@router.post(
    "/devices/{device_id}/certs/rotate",
    response_model=DeviceCertIssued,
    status_code=status.HTTP_201_CREATED,
    dependencies=_ADMIN_AUTH_DEPS,
    summary="Sign a new X.509 client certificate CSR for a device",
)
async def rotate_cert(
    device_id: str,
    body: DeviceCertRotateRequest,
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
) -> DeviceCertIssued:
    now = now_utc()
    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id, for_update=True)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            required_scope=_CERT_WRITE_SCOPES,
            not_found=_no_such_device(device_id),
        )
        ca = _load_ca_or_503(settings, require_key=True)
        ttl_days = body.ttl_days if body.ttl_days is not None else settings.mtls_cert_ttl_days
        if ttl_days > settings.mtls_cert_ttl_days:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"ttl_days cannot exceed configured MTLS_CERT_TTL_DAYS "
                    f"({settings.mtls_cert_ttl_days})"
                ),
            )
        payload, revoked_count = await _issue_or_http_error(
            session,
            ca=ca,
            device=device,
            csr_pem=body.csr_pem,
            ttl_days=ttl_days,
            issued_by=f"token:{admin.token_id}",
            revoke_previous=body.revoke_previous,
            now=now,
        )
        await session.commit()
        if revoked_count > 0:
            await refresh_crl_best_effort(session, settings=settings, now=now)

    logger.info(
        "issued mTLS cert %s for device %s by %s (revoked_previous=%d)",
        payload.serial_hex,
        device_id,
        admin.token_id,
        revoked_count,
    )
    return payload


@router.post(
    "/devices/{device_id}/certs/{serial_hex}/revoke",
    response_model=DeviceCertSummary,
    dependencies=_ADMIN_AUTH_DEPS,
    summary="Revoke a device's X.509 client certificate (idempotent)",
)
async def revoke_cert(
    device_id: str,
    serial_hex: str,
    response: Response,
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
    body: DeviceCertRevokeRequest | None = None,
) -> DeviceCertSummary:
    reason = body.reason if body is not None else "unspecified"
    now = now_utc()
    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id, for_update=True)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            required_scope=_CERT_WRITE_SCOPES,
            not_found=_no_such_device(device_id),
        )
        if not _SERIAL_HEX_RE.fullmatch(serial_hex):
            raise _no_such_cert(serial_hex)
        row, newly_revoked = await revoke_device_certificate(
            session,
            device_id=device_id,
            project_id=device.project_id,
            serial_hex=serial_hex,
            reason=reason,
            now=now,
        )
        if row is None:
            raise _no_such_cert(serial_hex)
        if newly_revoked:
            if reason == "key_compromise":
                # Invalidate HTTP Basic credential so a compromised board cannot self-reissue.
                device.mqtt_password_hash = None
            await session.commit()
        # Snapshot before refresh_crl_best_effort so a CRL-publish rollback cannot expire `row`.
        summary = _to_summary(row)

    if newly_revoked:
        async with sessionmaker() as crl_session:
            published = await refresh_crl_best_effort(crl_session, settings=settings, now=now)
        response.headers["X-FF-CRL-Published"] = "true" if published else "false"
        if settings.mtls_enabled and settings.mtls_crl_path and not published:
            logger.error("CRL publish failed after revoking cert %s for %s", serial_hex, device_id)
        logger.info(
            "revoked mTLS cert %s for device %s by %s (reason=%s)",
            summary.serial_hex,
            device_id,
            admin.token_id,
            reason,
        )
    return summary


@router.post(
    "/device-certs/rotate",
    response_model=DeviceCertIssued,
    status_code=status.HTTP_201_CREATED,
    summary="Rotate the calling device's own X.509 client certificate (HTTP Basic)",
)
async def device_self_rotate_cert(
    request: Request,
    body: DeviceSelfCertRotateRequest,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
) -> DeviceCertIssued:
    ip_lim, dev_lim = _self_rotate_limiters(request)
    ip_key = client_key(request)
    if ip_lim.acquire(ip_key) is None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="certificate rotation rate limit exceeded",
            headers={"Retry-After": str(ip_lim.retry_after(ip_key))},
        )
    now = now_utc()
    async with sessionmaker() as session:
        authed = await authenticate_device_basic(session, request.headers.get("authorization"))
        if authed is None:
            raise INVALID_DEVICE_CREDENTIAL
        if dev_lim.acquire(authed.device_id) is None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="certificate rotation rate limit exceeded",
                headers={"Retry-After": str(dev_lim.retry_after(authed.device_id))},
            )
        device = await session.get(
            Device, authed.device_id, with_for_update=True, populate_existing=True
        )
        if device is None or device.decommissioned_at is not None or not device.mqtt_password_hash:
            raise INVALID_DEVICE_CREDENTIAL
        blocked = await self_rotate_block_reason(session, device_id=device.device_id)
        if blocked is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"self-rotation is blocked after certificate revocation ({blocked})",
            )
        ca = _load_ca_or_503(settings, require_key=True)
        payload, revoked_count = await _issue_or_http_error(
            session,
            ca=ca,
            device=device,
            csr_pem=body.csr_pem,
            ttl_days=settings.mtls_cert_ttl_days,
            issued_by=f"device:{device.device_id}",
            revoke_previous=body.revoke_previous,
            now=now,
        )
        await session.commit()
        if revoked_count > 0:
            await refresh_crl_best_effort(session, settings=settings, now=now)

    logger.info(
        "device %s self-rotated mTLS cert %s (revoked_previous=%d)",
        payload.device_id,
        payload.serial_hex,
        revoked_count,
    )
    return payload


@router.get(
    "/mtls/ca.pem",
    response_class=PlainTextResponse,
    dependencies=_ADMIN_AUTH_DEPS,
    summary="Fetch the configured public mTLS CA certificate PEM",
)
async def get_mtls_ca_pem(
    admin: AdminDep,
    settings: SettingsDep,
) -> PlainTextResponse:
    if "admin" not in admin.scopes and not (READ_SCOPES & set(admin.scopes)):
        raise FORBIDDEN
    if not settings.mtls_enabled and settings.mtls_artifact_mode == "off":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MTLS_UNAVAILABLE,
        )
    ca = _load_ca_or_503(settings, require_key=False)
    return PlainTextResponse(ca.cert_pem, media_type="application/x-pem-file")


@router.get(
    "/mtls/crl.pem",
    response_class=PlainTextResponse,
    dependencies=_ADMIN_AUTH_DEPS,
    summary="Fetch a freshly signed mTLS certificate revocation list PEM (superadmin only)",
)
async def get_mtls_crl_pem(
    admin: UnpinnedAdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
) -> PlainTextResponse:
    if not admin.is_superadmin:
        raise FORBIDDEN
    ca = _load_ca_or_503(settings, require_key=True)
    now = now_utc()
    async with sessionmaker() as session:
        crl_pem = await build_current_crl_pem(
            session, ca=ca, ttl_hours=settings.mtls_crl_ttl_hours, now=now
        )
    return PlainTextResponse(
        crl_pem,
        media_type="application/x-pem-file",
        headers={"Cache-Control": "no-store"},
    )
