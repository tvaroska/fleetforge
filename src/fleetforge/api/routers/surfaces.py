"""Opt-in HTTP MicroSurface v1 router (`/v1/devices/{device_id}/surface*`) (`UI-1`..`UI-3`).

Mounted ONLY when `Settings.ff_surfaces_enabled` is `True`. Enforces split auth:
- Publishers: project-scoped `ffa_...` (`ui:write` or `admin`) on `PUT /surface`, `GET /surface/inbox`,
  and `POST /surface/inbox/ack`.
- Devices: per-device HTTP Basic auth (`authenticate_device_basic`, matched to `{device_id}`) on
  `GET /surface` and `POST /surface/actions`.
- Ops Kiosk: `ff_session` `SameSite=Strict` cookie or `ffa_...` Bearer (`read` RBAC) on
  `GET /surface/view`.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from sqlalchemy.ext.asyncio import AsyncSession

from fleetforge.a2ui_micro import is_a2ui_payload, translate_a2ui_to_surface
from fleetforge.api.deps import (
    FORBIDDEN,
    AdminDep,
    AuthContext,
    SessionMakerDep,
    SettingsDep,
    bearer_scheme,
    check_project_access,
    cookie_scheme,
    require_admin,
)
from fleetforge.api.router_helpers import (
    INVALID_DEVICE_CREDENTIAL,
    authenticate_device_basic,
    parse_device_basic_auth,
)
from fleetforge.db.models import Device, ProjectRole
from fleetforge.identity import DEVICE_ID_RE
from fleetforge.surface_kiosk import KIOSK_CSP, render_surface_kiosk_html
from fleetforge.surface_store import PostgresSurfaceStore, SurfaceStore
from fleetforge.surfaces import (
    SurfaceActionDisallowedError,
    SurfaceActionRecord,
    SurfaceNotFoundError,
    SurfaceReadOnlyError,
    SurfaceRecord,
    SurfaceStaleGenerationError,
    SurfaceValidationError,
    etag_matches,
    surface_document_to_wire_dict,
    validate_surface_document,
)

router = APIRouter(prefix="/v1/devices", tags=["surfaces"])

DEVICE_NOT_FOUND = HTTPException(
    status_code=status.HTTP_404_NOT_FOUND,
    detail="device not found",
)
SURFACE_NOT_FOUND = HTTPException(
    status_code=status.HTTP_404_NOT_FOUND,
    detail="surface not found",
)

DeviceIdPath = Annotated[str, Path(pattern=DEVICE_ID_RE.pattern)]
SurfaceFormatQuery = Annotated[Literal["auto", "micro", "a2ui"], Query(alias="format")]
_SURFACE_READ_SCOPES = ("read", "write:artifacts", "deploy", "enroll", "ui:write")


class SurfaceWriteResponse(BaseModel):
    """Metadata returned when a publisher stores or updates a device's surface."""

    device_id: str
    gen: int
    etag: str
    changed: bool
    title: str
    subtitle: str
    refresh_s: int
    ui_readonly: bool
    source_protocol: str
    block_count: int
    updated_at: dt.datetime


class SurfaceActionResponse(BaseModel):
    """Result of submitting a device action (`deduplicated=True` returns HTTP 200)."""

    action_id: uuid.UUID
    device_id: str
    idem_key: str
    gen: int
    verb: str
    target: str
    deduplicated: bool
    created_at: dt.datetime


class SurfaceInboxItem(BaseModel):
    """One queued device action drained by an outbound agent publisher."""

    id: uuid.UUID
    device_id: str
    idem_key: str
    gen: int
    verb: str
    target: str
    params: dict[str, Any] | None = None
    created_at: dt.datetime
    acked_at: dt.datetime | None = None
    acked_by: str | None = None


class SurfaceInboxResponse(BaseModel):
    device_id: str
    actions: list[SurfaceInboxItem]


class SurfaceActionRequest(BaseModel):
    """Strict payload schema for `POST /v1/devices/{device_id}/surface/actions`."""

    model_config = ConfigDict(extra="forbid")

    idem_key: StrictStr
    gen: StrictInt
    verb: StrictStr
    target: StrictStr = ""
    params: dict[str, Any] | None = None


class SurfaceAckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class SurfaceAckResponse(BaseModel):
    device_id: str
    acked: int


def get_surface_store(sessionmaker: SessionMakerDep) -> SurfaceStore:
    """Return the `SurfaceStore` Port adapter (overridable in unit/port tests)."""
    return PostgresSurfaceStore(sessionmaker)


SurfaceStoreDep = Annotated[SurfaceStore, Depends(get_surface_store)]


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Read request bytes with streaming `MaxBytes` enforcement before JSON parsing (`UI-3`)."""
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            declared = int(raw_len.strip())
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invalid Content-Length header",
            ) from None
        if declared < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invalid Content-Length header",
            )
        if declared > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"payload exceeds {max_bytes} byte limit",
            )

    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"payload exceeds {max_bytes} byte limit",
            )
        buf.extend(chunk)
    return bytes(buf)


def _require_project_pinned_ui_token(admin: AuthContext) -> None:
    """Defense-in-depth: userless non-admin `ui:write` tokens must be pinned to a project."""
    if admin.user_id is None and "admin" not in admin.scopes and admin.project_id is None:
        raise FORBIDDEN


def _reject_non_finite_json(token: str) -> Any:
    raise SurfaceValidationError(f"non-finite JSON constant {token!r} is not allowed")


async def _load_live_device(session: AsyncSession, device_id: str) -> Device:
    device = await session.get(Device, device_id)
    if device is None or device.decommissioned_at is not None:
        raise DEVICE_NOT_FOUND
    return device


async def _authenticate_device_for_path(
    session: AsyncSession,
    auth_header: str | None,
    device_id: str,
) -> Device:
    device = await authenticate_device_basic(session, auth_header)
    if device is None:
        raise INVALID_DEVICE_CREDENTIAL
    if device.device_id != device_id:
        raise FORBIDDEN
    return device


def _action_to_inbox_item(act: SurfaceActionRecord) -> SurfaceInboxItem:
    return SurfaceInboxItem(
        id=act.id,
        device_id=act.device_id,
        idem_key=act.idem_key,
        gen=act.gen,
        verb=act.verb,
        target=act.target,
        params=act.params,
        created_at=act.created_at,
        acked_at=act.acked_at,
        acked_by=act.acked_by,
    )


def _format_etag_header(etag: str) -> str:
    return f'"{etag}"'


def _surface_write_response(record: SurfaceRecord) -> SurfaceWriteResponse:
    return SurfaceWriteResponse(
        device_id=record.device_id,
        gen=record.gen,
        etag=record.etag,
        changed=record.changed,
        title=record.document.title,
        subtitle=record.document.subtitle,
        refresh_s=record.document.refresh_s,
        ui_readonly=record.document.ui_readonly,
        source_protocol=record.source_protocol,
        block_count=len(record.document.blocks),
        updated_at=record.updated_at,
    )


@router.put(
    "/{device_id}/surface",
    response_model=SurfaceWriteResponse,
    summary="Publish or update a device's MicroSurface v1 or A2UI v0.8/v1.0 surface",
    dependencies=[Depends(bearer_scheme), Depends(cookie_scheme)],
)
async def put_device_surface(
    device_id: DeviceIdPath,
    request: Request,
    response: Response,
    admin: AdminDep,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
    store: SurfaceStoreDep,
    payload_format: SurfaceFormatQuery = "auto",
) -> SurfaceWriteResponse:
    """Store a validated MicroSurface v1 (or translated A2UI) document with visual ETag gating."""
    _require_project_pinned_ui_token(admin)
    raw_bytes = await _read_bounded_body(request, settings.surface_put_max_bytes)

    async with sessionmaker() as session:
        device = await _load_live_device(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            required_scope="ui:write",
            not_found=DEVICE_NOT_FOUND,
        )
        project_id = device.project_id

    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    use_a2ui = payload_format == "a2ui" or content_type in (
        "application/a2ui+json",
        "application/x-ndjson",
        "application/jsonl",
    )

    try:
        if use_a2ui:
            doc, source_protocol = translate_a2ui_to_surface(raw_bytes)
        else:
            try:
                parsed = json.loads(
                    raw_bytes.decode("utf-8"), parse_constant=_reject_non_finite_json
                )
            except RecursionError as exc:
                raise SurfaceValidationError("surface JSON exceeds maximum nesting depth") from exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if payload_format == "auto":
                    doc, source_protocol = translate_a2ui_to_surface(raw_bytes)
                else:
                    raise SurfaceValidationError("invalid JSON surface body") from exc
            else:
                if payload_format == "auto" and is_a2ui_payload(parsed):
                    doc, source_protocol = translate_a2ui_to_surface(parsed)
                elif isinstance(parsed, dict):
                    doc = validate_surface_document(parsed)
                    source_protocol = "micro_surface"
                else:
                    raise SurfaceValidationError("MicroSurface body must be a JSON object")
    except SurfaceValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None

    record = await store.put_surface(
        device_id=device_id,
        project_id=project_id,
        document=doc,
        source_protocol=source_protocol,
        updated_by=admin.subject,
    )
    response.headers["ETag"] = _format_etag_header(record.etag)
    response.headers["Cache-Control"] = "no-store"
    return _surface_write_response(record)


@router.get(
    "/{device_id}/surface",
    summary="Fetch a device's current MicroSurface v1 JSON (device Basic or operator auth)",
)
async def get_device_surface(
    device_id: DeviceIdPath,
    request: Request,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
    store: SurfaceStoreDep,
) -> Response:
    """Serve compact MicroSurface v1 JSON with `If-None-Match` (`304`) support."""
    auth_header = request.headers.get("authorization")
    if parse_device_basic_auth(auth_header) is not None or (
        auth_header is not None and auth_header.strip().lower().startswith("basic ")
    ):
        async with sessionmaker() as session:
            device = await _authenticate_device_for_path(session, auth_header, device_id)
            project_id = device.project_id
    else:
        admin: AuthContext = await require_admin(request, sessionmaker, settings)
        async with sessionmaker() as session:
            device = await _load_live_device(session, device_id)
            await check_project_access(
                session,
                admin,
                device.project_id,
                min_role=ProjectRole.VIEWER,
                required_scope=_SURFACE_READ_SCOPES,
                not_found=DEVICE_NOT_FOUND,
            )
            project_id = device.project_id

    record = await store.get_surface(device_id, project_id=project_id)
    if record is None:
        raise SURFACE_NOT_FOUND

    headers = {
        "ETag": _format_etag_header(record.etag),
        "Cache-Control": "no-store",
    }
    if etag_matches(request.headers.get("if-none-match"), record.etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

    wire = surface_document_to_wire_dict(record.document, gen=record.gen, etag=record.etag)
    return JSONResponse(content=wire, headers=headers)


@router.post(
    "/{device_id}/surface/actions",
    response_model=SurfaceActionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit an idempotent device-originated UI action (device Basic auth only)",
)
async def post_device_surface_action(
    device_id: DeviceIdPath,
    request: Request,
    response: Response,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
    store: SurfaceStoreDep,
) -> SurfaceActionResponse:
    """Record a device action with `ui_readonly` (`403`), `seen_idem` (`200`), and `gen` (`409`)."""
    async with sessionmaker() as session:
        device = await _authenticate_device_for_path(
            session, request.headers.get("authorization"), device_id
        )
        project_id = device.project_id

    raw_bytes = await _read_bounded_body(request, settings.surface_action_max_bytes)

    try:
        body = SurfaceActionRequest.model_validate_json(raw_bytes)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None

    try:
        result = await store.submit_action(
            device_id=device_id,
            project_id=project_id,
            idem_key=body.idem_key,
            gen=body.gen,
            verb=body.verb,
            target=body.target,
            params=body.params,
        )
    except SurfaceNotFoundError:
        raise SURFACE_NOT_FOUND from None
    except SurfaceReadOnlyError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    except SurfaceStaleGenerationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "stale surface generation",
                "current_gen": exc.current_gen,
                "current_etag": exc.current_etag,
            },
        ) from None
    except SurfaceActionDisallowedError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    except SurfaceValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None

    response.status_code = status.HTTP_200_OK if result.deduplicated else status.HTTP_201_CREATED
    act = result.action
    return SurfaceActionResponse(
        action_id=act.id,
        device_id=act.device_id,
        idem_key=act.idem_key,
        gen=act.gen,
        verb=act.verb,
        target=act.target,
        deduplicated=result.deduplicated,
        created_at=act.created_at,
    )


@router.get(
    "/{device_id}/surface/view",
    response_class=HTMLResponse,
    summary="Same-origin HTML + inline-SVG Ops Kiosk view (`ff_session` cookie + `read` RBAC)",
    dependencies=[Depends(bearer_scheme), Depends(cookie_scheme)],
)
async def get_device_surface_view(
    device_id: DeviceIdPath,
    request: Request,
    admin: AdminDep,
    sessionmaker: SessionMakerDep,
    store: SurfaceStoreDep,
) -> Response:
    """Render an HTML-escaped, zero-JS Ops Kiosk page with inline SVG sparklines."""
    async with sessionmaker() as session:
        device = await _load_live_device(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.VIEWER,
            required_scope=("read",),
            not_found=DEVICE_NOT_FOUND,
        )
        project_id = device.project_id

    record = await store.get_surface(device_id, project_id=project_id)
    if record is None:
        raise SURFACE_NOT_FOUND

    headers = {
        "ETag": _format_etag_header(record.etag),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": KIOSK_CSP,
    }
    if etag_matches(request.headers.get("if-none-match"), record.etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

    return HTMLResponse(content=render_surface_kiosk_html(record), headers=headers)


@router.get(
    "/{device_id}/surface/inbox",
    response_model=SurfaceInboxResponse,
    summary="Drain queued device actions for an outbound agent publisher",
    dependencies=[Depends(bearer_scheme), Depends(cookie_scheme)],
)
async def get_device_surface_inbox(
    device_id: DeviceIdPath,
    admin: AdminDep,
    sessionmaker: SessionMakerDep,
    store: SurfaceStoreDep,
    include_acked: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> SurfaceInboxResponse:
    """List pending (or all) actions recorded on `{device_id}`."""
    _require_project_pinned_ui_token(admin)
    async with sessionmaker() as session:
        device = await _load_live_device(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            required_scope="ui:write",
            not_found=DEVICE_NOT_FOUND,
        )
        project_id = device.project_id

    actions = await store.list_inbox(
        device_id, project_id=project_id, include_acked=include_acked, limit=limit
    )
    return SurfaceInboxResponse(
        device_id=device_id,
        actions=[_action_to_inbox_item(a) for a in actions],
    )


@router.post(
    "/{device_id}/surface/inbox/ack",
    response_model=SurfaceAckResponse,
    summary="Acknowledge drained device actions so they leave the pending inbox",
    dependencies=[Depends(bearer_scheme), Depends(cookie_scheme)],
)
async def ack_device_surface_inbox(
    device_id: DeviceIdPath,
    request: Request,
    admin: AdminDep,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
    store: SurfaceStoreDep,
) -> SurfaceAckResponse:
    """Acknowledge one or more drained action IDs for `{device_id}`."""
    _require_project_pinned_ui_token(admin)
    raw_bytes = await _read_bounded_body(request, settings.surface_action_max_bytes)
    try:
        body = SurfaceAckRequest.model_validate_json(raw_bytes)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None

    async with sessionmaker() as session:
        device = await _load_live_device(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            required_scope="ui:write",
            not_found=DEVICE_NOT_FOUND,
        )
        project_id = device.project_id

    acked = await store.ack_actions(
        device_id, body.action_ids, project_id=project_id, acked_by=admin.subject
    )
    return SurfaceAckResponse(device_id=device_id, acked=acked)
