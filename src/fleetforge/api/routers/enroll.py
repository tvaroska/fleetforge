"""Device enrollment — `POST /v1/enroll`. **CRITICAL.**

The **device-facing** half of the enrollment credential. Its admin-facing sibling
(`routers/enrollment.py`, note the name) issues, lists and revokes the tokens this
endpoint burns. `spec/device-protocol.md` → *Enrolment happens over HTTPS, not MQTT*
is the exchange, verbatim; this is steps 2 → 4 of it.

It is one of the narrow public write endpoints in the API (alongside `/v1/auth/login`,
`/v1/auth/firebase`, `/v1/auth/reset-password`, and `/v1/progress`) — the token in
the body *is* the credential — and it is the codebase's only path into `devices`
(`fleetforge.registry`).

Four orderings, each preventing a specific disaster:

1. **Verify the token secret before burning.** `BURN_SQL` keys on `id` alone, and an
   `ffe_` token's id is *not* a secret: it is in the issuance response body and in the
   api log. Burning before `averify_secret` would let anyone who has read a log line
   destroy every outstanding token — a bench full of boards that will not enroll, with
   the dashboard reporting them `used` and nothing failing loudly. The order is
   `deps.require_admin`'s: parse → row → `dummy_verify` on a miss → verify → burn.
2. **Insert the device before the burn, in the same transaction.**
   `enrollment_tokens.used_by_device_id` is a real FK, so burning first is an
   `IntegrityError` on the happy path — and a refused burn must roll the device row
   back, or a rejected enrollment leaves a fleet member behind.
3. **Reject a bad identity before the burn** (`schemas.EnrollRequest`). A burn
   followed by a DB CHECK violation is a token destroyed by a firmware typo.
4. **Commit before provisioning the broker.** `db/models.py::Device` put
   `broker_provisioned_at` in the schema "so provisioning can be reconciled and
   retried idempotently after a partial enrollment" — the schema already chose this.
   Holding a row lock and a pooled connection across an MQTT round-trip turns a broker
   outage into `idle in transaction` on a 256 M container. The inverse failure — a
   broker credential for a device that is not enrolled — is prevented by the *order*,
   not by a transaction.

Nothing here logs the broker password, the token plaintext, or the secret half.
"""

import hashlib
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fleetforge.api.deps import (
    BrokerDep,
    SessionMakerDep,
    SettingsDep,
    client_key,
    enroll_limiter,
    now_utc,
)
from fleetforge.api.schemas import EnrollRequest, EnrollResponse
from fleetforge.auth.enrollment import BURN_SQL, RETRY_LOOKUP_SQL
from fleetforge.auth.hashing import averify_secret, dummy_verify
from fleetforge.auth.ratelimit import FixedWindowLimiter
from fleetforge.auth.tokens import ENROLLMENT_TOKEN_PREFIX, parse_token
from fleetforge.broker import BrokerProvisioningError, generate_broker_password
from fleetforge.config import Settings
from fleetforge.db.models import Device, EnrollmentToken
from fleetforge.device_certs import (
    issue_device_certificate,
    load_mtls_ca,
    refresh_crl_best_effort,
)
from fleetforge.events import DeviceEvent, EventType, emit
from fleetforge.presence import is_online
from fleetforge.registry import IDENTITY_FIELDS, CrossProjectEnrollError, enroll_device
from fleetforge.tls_ca import (
    CaBundle,
    CsrValidationError,
    IssuedDeviceCert,
    TlsConfigError,
    validate_device_csr,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["enrollment"])

LimiterDep = Annotated[FixedWindowLimiter, Depends(enroll_limiter)]

# No `WWW-Authenticate`: the token in the body is not an HTTP auth scheme. As with
# `require_admin`, nothing in the response says *why* — the log distinguishes.
INVALID_TOKEN = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid enrollment token"
)

# One body for used-by-another / revoked / expired. The caller has already proved
# possession of the secret, but the dashboard — not the wire — is where an operator
# diagnoses a dead token, and three distinct messages would only help someone probing.
TOKEN_UNUSABLE = HTTPException(
    status_code=status.HTTP_409_CONFLICT, detail="enrollment token is not usable"
)

UNKNOWN_PARENT = HTTPException(
    status_code=status.HTTP_400_BAD_REQUEST, detail="unknown parent device"
)

# Uniform 409 body — never confirms whether `device_id` exists in another project (A-13).
CROSS_PROJECT_ENROLL = TOKEN_UNUSABLE

# Stamped only once the broker really holds the credential (`ensure_client` → True).
# A separate, tiny transaction: the enrollment is already committed by then.
MARK_PROVISIONED_SQL = text(
    "UPDATE devices SET broker_provisioned_at = now() WHERE device_id = :device_id"
)


def _prepare_enroll_mtls(settings: Settings, csr_pem: str | None) -> CaBundle | None:
    """Validate mTLS CA config and CSR *after* token auth and *before* burning the token."""
    if csr_pem is None:
        return None
    try:
        ca = load_mtls_ca(settings, require_key=True)
    except TlsConfigError as exc:
        logger.warning("enrollment CSR refused: mTLS CA unavailable (%s)", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="device mTLS is not configured on this server",
        ) from None
    try:
        validate_device_csr(csr_pem)
    except CsrValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"invalid csr_pem: {exc}",
        ) from None
    return ca


@router.post(
    "/enroll",
    response_model=EnrollResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
    summary="Exchange a single-use enrollment token for a broker credential",
)
async def enroll(
    request: Request,
    body: EnrollRequest,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
    provisioner: BrokerDep,
    limiter: LimiterDep,
) -> EnrollResponse:
    """`spec/device-protocol.md` steps 2 → 4: token in, broker credential out.

    **Unauthenticated by design** — this is the endpoint a board with no credential
    calls to get one, so hanging it off `AdminDep` would make enrollment impossible.
    An `ffa_` admin token in the `token` field is rejected: `parse_token` checks the
    prefix, and an enrollment endpoint that accepts an admin credential is a second
    way to spend the one that matters.

    200 rather than 201 for both the first burn and the grace-window retry (§ below):
    the retry re-issues a credential for a row that already exists, a 201 there would
    be a lie, and the agent gets one branch instead of two.
    """
    key = client_key(request)

    # Atomically reserve a rate-limit slot before any parsing or Argon2 work so concurrent
    # invalid bursts cannot bypass the cap while hashing is in flight (`FC-8`). Released on
    # successful enrollment so fleets behind one NAT rebooting together never lock out.
    reservation = limiter.acquire(key)
    if reservation is None:
        retry_after = limiter.retry_after(key)
        logger.warning("enrollment rate-limited for %s", key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="too many enrollment attempts",
            headers={"Retry-After": str(retry_after)},
        )

    device_id = body.device_id
    parts = parse_token(body.token, ENROLLMENT_TOKEN_PREFIX)
    if parts is None:
        logger.info("enrollment rejected for %s: no usable ffe_ token presented", device_id)
        raise INVALID_TOKEN

    if body.proto != 1:
        # Stored, never rejected: "the server must tolerate agents it cannot update."
        logger.info("device %s announces proto %s at enrollment", device_id, body.proto)

    async with sessionmaker() as session:
        row = await session.get(EnrollmentToken, parts.token_id)
        if row is None:
            # Burn a verification so an unknown id costs about what a wrong secret does.
            await dummy_verify()
            logger.info("enrollment rejected: unknown token id %s", parts.token_id)
            raise INVALID_TOKEN

        # THE ORDER THAT MATTERS: the secret is verified before anything can burn.
        if not await averify_secret(parts.secret, row.secret_hash):
            logger.info("enrollment rejected: bad secret for token %s", parts.token_id)
            raise INVALID_TOKEN

        group_id = row.group_id
        now = now_utc()
        password = generate_broker_password()
        password_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()

        # Reject dead tokens and validate caller-supplied fields before inspecting cross-project
        # device existence so dead tokens or malformed CSRs cannot act as a MAC existence oracle.
        if (
            row.revoked_at is not None
            or (row.used_at is not None and row.used_by_device_id != device_id)
            or (row.used_at is None and row.expires_at is not None and row.expires_at <= now)
        ):
            logger.info(
                "enrollment refused for %s: token %s is used, revoked or expired",
                device_id,
                parts.token_id,
            )
            raise TOKEN_UNUSABLE

        if body.parent_device_id is not None:
            parent = await session.get(Device, body.parent_device_id)
            if (
                parent is None
                or parent.decommissioned_at is not None
                or parent.project_id != row.project_id
                or parent.device_id == device_id
            ):
                logger.info(
                    "enrollment refused for %s: invalid parent device %s for project %s",
                    device_id,
                    body.parent_device_id,
                    row.project_id,
                )
                raise UNKNOWN_PARENT

        ca_bundle = _prepare_enroll_mtls(settings, body.csr_pem)

        existing = await session.get(Device, device_id)
        had_existing = existing is not None
        prev_parent_id = existing.parent_device_id if existing is not None else None
        reset_gateway_role = existing is not None and (
            existing.decommissioned_at is not None or existing.project_id != row.project_id
        )
        if (
            existing is not None
            and existing.decommissioned_at is None
            and existing.project_id != row.project_id
        ):
            logger.info(
                "enrollment refused for %s: already enrolled in project %s (token project %s)",
                device_id,
                existing.project_id,
                row.project_id,
            )
            raise CROSS_PROJECT_ENROLL

        issued_cert: IssuedDeviceCert | None = None
        revoked_certs = 0

        try:
            device = await enroll_device(
                session,
                device_id=device_id,
                # The group and project come from the TOKEN. A device never chooses its own.
                group_id=group_id,
                identity={field: getattr(body, field) for field in IDENTITY_FIELDS},
                enrolled_at=now,
                project_id=row.project_id,
                mqtt_password_hash=password_hash,
            )
        except CrossProjectEnrollError:
            await session.rollback()
            raise CROSS_PROJECT_ENROLL from None
        except IntegrityError as exc:
            await session.rollback()
            orig_text = str(getattr(exc, "orig", exc)).lower()
            constraint = str(
                getattr(getattr(exc, "orig", None), "constraint_name", "") or ""
            ).lower()
            if "parent_device_id" in constraint or "parent_device_id" in orig_text:
                logger.info(
                    "enrollment refused for %s: unknown parent device %s",
                    device_id,
                    body.parent_device_id,
                )
                raise UNKNOWN_PARENT from None
            logger.warning(
                "enrollment integrity conflict for %s (%s)",
                device_id,
                constraint or type(exc).__name__,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="device enrollment conflict",
            ) from None

        burned = (
            await session.execute(BURN_SQL, {"token_id": parts.token_id, "device_id": device_id})
        ).scalar_one_or_none()

        if burned is None:
            # Zero rows: already burned, revoked, or expired. The ONE narrow exception
            # is the grace window — the same device re-presenting the same token after
            # a lost response. It matches on `used_by_device_id`, so a token still
            # enrolls exactly one board, forever.
            retry = (
                await session.execute(
                    RETRY_LOOKUP_SQL,
                    {
                        "token_id": parts.token_id,
                        "device_id": device_id,
                        "window_s": settings.enroll_retry_window_s,
                    },
                )
            ).scalar_one_or_none()
            if retry is None:
                # The device row must NOT survive a refused enrollment.
                await session.rollback()
                logger.info(
                    "enrollment refused for %s: token %s is used, revoked or expired",
                    device_id,
                    parts.token_id,
                )
                raise TOKEN_UNUSABLE
            logger.warning(
                "enrollment retry within the %ds grace window: device %s token %s",
                settings.enroll_retry_window_s,
                device_id,
                parts.token_id,
            )

        if ca_bundle is not None and body.csr_pem is not None:
            try:
                _, issued_cert, revoked_certs = await issue_device_certificate(
                    session,
                    ca=ca_bundle,
                    device_id=device_id,
                    project_id=device.project_id,
                    csr_pem=body.csr_pem,
                    ttl_days=settings.mtls_cert_ttl_days,
                    issued_by=f"enroll:{parts.token_id}",
                    now=now,
                    revoke_previous=True,
                    revoke_reason="re_enrolled",
                )
            except CsrValidationError as exc:
                await session.rollback()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"invalid csr_pem: {exc}",
                ) from None
            except TlsConfigError as exc:
                await session.rollback()
                logger.warning("enrollment CSR signing failed for %s: %s", device_id, exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="device mTLS is not configured on this server",
                ) from None

        await emit(
            session,
            DeviceEvent(
                type=EventType.DEVICE_ENROLLED,
                device_id=device_id,
                project_id=device.project_id,
                at=now,
                # One rule, every reader — never a hardcoded False. On a fresh row it
                # evaluates to False for both power classes, which is correct: the
                # board has not connected yet.
                online=is_online(device, now=now, tolerance=settings.presence_tolerance),
                fw_version=device.fw_version,
            ),
        )
        await session.commit()
        if had_existing or revoked_certs > 0:
            await refresh_crl_best_effort(session, settings=settings, now=now)

    limiter.release(key, reservation)

    # Committed. Only now does a broker credential get created — see docstring (4).
    try:
        provisioned = await provisioner.ensure_client(device_id, password)
        if provisioned:
            if reset_gateway_role:
                await provisioner.delete_gateway_role(device_id)
            if prev_parent_id is not None and prev_parent_id != body.parent_device_id:
                await provisioner.revoke_gateway_child(prev_parent_id, device_id)
            if body.parent_device_id is not None:
                await provisioner.grant_gateway_child(body.parent_device_id, device_id)
    except BrokerProvisioningError as exc:
        logger.error(
            "broker provisioning failed for %s: %s. The enrollment is committed and the "
            "token is burned; reconcile with: broker_provisioned_at IS NULL",
            device_id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="broker provisioning unavailable",
            headers={"Retry-After": "5"},
        ) from None

    if provisioned:
        await _mark_provisioned(sessionmaker, device_id)

    logger.info(
        "enrolled device %s (token %s, group %s, broker_provisioned=%s)",
        device_id,
        parts.token_id,
        group_id,
        provisioned,
    )
    # `mqtt_username` is the device_id, unnormalised: the `%u` pattern ACLs bind to it.
    return EnrollResponse(
        device_id=device_id,
        mqtt_username=device_id,
        mqtt_password=password,
        client_cert_pem=issued_cert.cert_pem if issued_cert is not None else None,
        ca_cert_pem=issued_cert.ca_cert_pem if issued_cert is not None else None,
        cert_serial=issued_cert.serial_hex if issued_cert is not None else None,
        cert_expires_at=issued_cert.not_after if issued_cert is not None else None,
    )


async def _mark_provisioned(sessionmaker: async_sessionmaker[AsyncSession], device_id: str) -> None:
    """Stamp `broker_provisioned_at`. A failure here must not fail the request.

    The broker already holds the credential and the device must get its password, so
    the worst case is a row that is *under*-reported — which is the safe direction for
    `R0-sec-1`'s `WHERE broker_provisioned_at IS NULL` reconcile query.
    """
    try:
        async with sessionmaker() as session:
            await session.execute(MARK_PROVISIONED_SQL, {"device_id": device_id})
            await session.commit()
    except (SQLAlchemyError, OSError) as exc:
        logger.error(
            "device %s is provisioned on the broker but broker_provisioned_at was not "
            "stamped (%s); it will show up in the reconcile query",
            device_id,
            type(exc).__name__,
        )
