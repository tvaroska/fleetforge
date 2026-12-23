"""Authenticated Prometheus `/v1/metrics` and `/metrics` endpoints (`P-1`).

Supports either:
- Dedicated fleet-wide scrape token (`METRICS_BEARER_TOKEN` in `Authorization: Bearer ...`), or
- Standard operator RBAC (`require_admin` with `admin` or `READ_SCOPES`, excluding `ui:write`-only
  tokens), strictly scoped to `visible_project_ids(session, admin)` when not unpinned superadmin.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse

from fleetforge.api.deps import (
    FORBIDDEN,
    READ_SCOPES,
    AuthContext,
    SessionMakerDep,
    SettingsDep,
    bearer_scheme,
    cookie_scheme,
    require_admin,
    visible_project_ids,
)
from fleetforge.clock import now_utc
from fleetforge.metrics import PROMETHEUS_CONTENT_TYPE, collect_api_metrics, verify_bearer_token

router = APIRouter(tags=["observability"])


async def require_metrics_auth(
    request: Request,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
) -> AuthContext | None:
    """Authenticate a Prometheus scraper via `METRICS_BEARER_TOKEN` or operator RBAC."""
    if settings.metrics_bearer_token and verify_bearer_token(
        request.headers.get("authorization"), settings.metrics_bearer_token
    ):
        return None

    admin = await require_admin(request=request, sessionmaker=sessionmaker, settings=settings)
    if "admin" not in admin.scopes and not (READ_SCOPES & set(admin.scopes)):
        raise FORBIDDEN
    return admin


MetricsAuthDep = Annotated[AuthContext | None, Depends(require_metrics_auth)]


async def _metrics_response(
    admin: MetricsAuthDep,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
) -> PlainTextResponse:
    async with sessionmaker() as session:
        if admin is None:
            project_ids = None
        elif admin.is_superadmin and admin.project_id is None:
            project_ids = None
        else:
            project_ids = await visible_project_ids(session, admin)

        body = await collect_api_metrics(
            session,
            project_ids=project_ids,
            settings=settings,
            now=now_utc(),
        )
    return PlainTextResponse(
        body,
        media_type=PROMETHEUS_CONTENT_TYPE,
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/v1/metrics",
    summary="Prometheus metrics exposition (v1)",
    response_class=PlainTextResponse,
    dependencies=[Depends(bearer_scheme), Depends(cookie_scheme)],
    responses={
        200: {"content": {PROMETHEUS_CONTENT_TYPE: {}}, "description": "Prometheus text metrics"},
        401: {"description": "Invalid or missing credentials"},
        403: {"description": "Insufficient scope"},
    },
)
async def get_v1_metrics(
    admin: MetricsAuthDep,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
) -> PlainTextResponse:
    """Return Prometheus 0.0.4 metrics scoped to the caller's visible projects."""
    return await _metrics_response(admin, sessionmaker, settings)


@router.get(
    "/metrics",
    include_in_schema=False,
    response_class=PlainTextResponse,
)
async def get_metrics(
    admin: MetricsAuthDep,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
) -> PlainTextResponse:
    """Standard `/metrics` scrape alias hidden from `/v1/openapi.json`."""
    return await _metrics_response(admin, sessionmaker, settings)
