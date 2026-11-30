"""Shared API router helpers so routers never import sibling routers (`A-29`)."""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable, Sequence

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fleetforge.api.deps import AuthContext
from fleetforge.api.schemas import CommandSummary, DockSyncRequest
from fleetforge.api.schemas import DeploySender as DeploySenderSchema
from fleetforge.config import Settings
from fleetforge.db.models import AdminToken, Device
from fleetforge.deploys import DeploySender
from fleetforge.device_commands import CommandSnapshot
from fleetforge.identity import is_valid_device_id

INVALID_DEVICE_CREDENTIAL = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="invalid device credentials",
    headers={"WWW-Authenticate": "Basic"},
)


async def resolve_deploy_sender(session: AsyncSession, admin: AuthContext) -> DeploySender:
    """Resolve the sender record via one PK read for the token's label."""
    token = await session.get(AdminToken, admin.token_id)
    return DeploySender(
        subject=admin.subject,
        token_id=str(admin.token_id),
        credential=token.name if token is not None else None,
    )


def command_summary(snapshot: CommandSnapshot | None) -> CommandSummary | None:
    """A board's newest command and its first answer, or `None` (R5-be-2). Field by field."""
    if snapshot is None:
        return None
    return CommandSummary(
        command_id=snapshot.command_id,
        type=snapshot.type,
        cmd_id=snapshot.cmd_id,
        sent_at=snapshot.sent_at,
        sent_by=(
            DeploySenderSchema(
                subject=snapshot.sent_by.subject, credential=snapshot.sent_by.credential
            )
            if snapshot.sent_by is not None
            else None
        ),
        result=snapshot.result,
        detail=snapshot.detail,
        answered_at=snapshot.answered_at,
    )


def parse_device_basic_auth(auth_header: str | None) -> tuple[str, str] | None:
    """Extract `(device_id, mqtt_password)` from an HTTP Basic `Authorization` header."""
    if not auth_header:
        return None
    scheme, _, param = auth_header.strip().partition(" ")
    if scheme.lower() != "basic" or not param:
        return None
    try:
        decoded = base64.b64decode(param.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    if ":" not in decoded:
        return None
    device_id, password = decoded.split(":", 1)
    if not is_valid_device_id(device_id) or not password:
        return None
    return device_id, password


async def authenticate_device_basic(
    session: AsyncSession,
    auth_header: str | None,
) -> Device | None:
    """Authenticate an enrolled live device using HTTP Basic `device_id:mqtt_password`."""
    parsed = parse_device_basic_auth(auth_header)
    if parsed is None:
        return None
    device_id, password = parsed
    candidate_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
    device = (
        await session.scalars(
            select(Device).where(
                Device.device_id == device_id,
                Device.decommissioned_at.is_(None),
            )
        )
    ).one_or_none()
    if (
        device is None
        or not device.mqtt_password_hash
        or not hmac.compare_digest(candidate_hash, device.mqtt_password_hash)
    ):
        return None
    return device


async def _replay_dock_messages(
    session: AsyncSession,
    *,
    device_id: str,
    topic_suffix: str,
    items: Sequence[dict[str, object]],
    now: dt.datetime,
    tolerance: float,
    settings: Settings,
    handle_up: Callable[..., Awaitable[object | None]],
) -> int:
    recorded = 0
    topic = f"ff/v1/d/{device_id}/up/{topic_suffix}"
    for item in items:
        ev = await handle_up(
            session,
            topic=topic,
            payload=json.dumps(item, separators=(",", ":")).encode("utf-8"),
            retained=False,
            received_at=now,
            tolerance=tolerance,
            settings=settings,
        )
        if ev is not None:
            recorded += 1
    return recorded


async def replay_dock_bundle(
    session: AsyncSession,
    *,
    device: Device,
    body: DockSyncRequest,
    now: dt.datetime,
    settings: Settings,
    handle_up: Callable[..., Awaitable[object | None]],
) -> tuple[int, int, int]:
    """Validate and replay a pit-docked device's announce, status, telemetry, and log batches."""
    device_id = device.device_id
    announce_payload = dict(body.announce) if body.announce is not None else {}
    if (
        "device_id" in announce_payload
        and announce_payload["device_id"] is not None
        and announce_payload["device_id"] != device_id
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"announce.device_id {announce_payload['device_id']!r} does not match {device_id}",
        )
    announce_payload.setdefault("device_id", device_id)
    announce_payload.setdefault("platform_type", device.platform_type)
    announce_payload["link_type"] = announce_payload.get("link_type") or "dock"
    if "fw_version" not in announce_payload and device.fw_version is not None:
        announce_payload["fw_version"] = device.fw_version
    if "sub_versions" not in announce_payload and device.sub_versions is not None:
        announce_payload["sub_versions"] = device.sub_versions

    await handle_up(
        session,
        topic=f"ff/v1/d/{device_id}/up/announce",
        payload=json.dumps(announce_payload, separators=(",", ":")).encode("utf-8"),
        retained=False,
        received_at=now,
        tolerance=settings.presence_tolerance,
        settings=settings,
    )
    statuses_recorded = await _replay_dock_messages(
        session,
        device_id=device_id,
        topic_suffix="status",
        items=body.statuses,
        now=now,
        tolerance=settings.presence_tolerance,
        settings=settings,
        handle_up=handle_up,
    )
    telemetry_batches_recorded = await _replay_dock_messages(
        session,
        device_id=device_id,
        topic_suffix="telemetry",
        items=body.telemetry,
        now=now,
        tolerance=settings.presence_tolerance,
        settings=settings,
        handle_up=handle_up,
    )
    log_batches_recorded = await _replay_dock_messages(
        session,
        device_id=device_id,
        topic_suffix="log",
        items=body.logs,
        now=now,
        tolerance=settings.presence_tolerance,
        settings=settings,
        handle_up=handle_up,
    )
    return statuses_recorded, telemetry_batches_recorded, log_batches_recorded
