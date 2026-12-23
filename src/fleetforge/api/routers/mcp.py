"""Opt-in stateless MCP `2026-07-28` JSON-RPC endpoint (`POST /v1/mcp`) (`P-2`)."""

from __future__ import annotations

import json
import urllib.parse
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse

from fleetforge.api.deps import (
    AdminDep,
    AuthContext,
    CommandPublisherDep,
    SessionMakerDep,
    SettingsDep,
    bearer_scheme,
    cookie_scheme,
)
from fleetforge.auth.ratelimit import FixedWindowLimiter
from fleetforge.mcp.adapter import McpAdapter
from fleetforge.mcp.backend import PostgresFleetMcpBackend
from fleetforge.mcp.protocol import (
    ERR_INVALID_REQUEST,
    ERR_PARSE_ERROR,
    MCP_PROTOCOL_VERSION,
    FleetMcpBackend,
    McpPrincipal,
)
from fleetforge.mcp.store import McpStateStore, PostgresMcpStateStore

router = APIRouter(prefix="/v1", tags=["mcp"])


def get_mcp_store(sessionmaker: SessionMakerDep) -> McpStateStore:
    """Return the `McpStateStore` Port adapter (overridable in unit/port tests)."""
    return PostgresMcpStateStore(sessionmaker)


def get_mcp_backend(
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
    publisher: CommandPublisherDep,
) -> FleetMcpBackend:
    """Return the `FleetMcpBackend` Port adapter (overridable in unit/port tests)."""
    return PostgresFleetMcpBackend(sessionmaker, settings, publisher)


McpStoreDep = Annotated[McpStateStore, Depends(get_mcp_store)]
McpBackendDep = Annotated[FleetMcpBackend, Depends(get_mcp_backend)]


def _mcp_headers() -> dict[str, str]:
    return {
        "Mcp-Protocol-Version": MCP_PROTOCOL_VERSION,
        "Cache-Control": "no-store",
    }


def _mcp_error_response(
    status_code: int,
    *,
    code: int,
    message: str,
    req_id: Any = None,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers = _mcp_headers()
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        status_code=status_code,
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        headers=headers,
    )


def _limiter_for(request: Request, limit_per_token: int) -> FixedWindowLimiter:
    limiter: FixedWindowLimiter | None = getattr(request.app.state, "mcp_limiter", None)
    if limiter is None or getattr(limiter, "_per_key", None) != limit_per_token:
        limiter = FixedWindowLimiter(
            per_key=limit_per_token,
            per_global=max(limit_per_token * 10, 1000),
            window_s=60.0,
        )
        request.app.state.mcp_limiter = limiter
    return limiter


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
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


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r} is not allowed")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r} is not allowed")
        out[key] = value
    return out


def _safe_req_id(raw: Any) -> str | int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and len(raw) <= 128:
        return raw
    return None


def _origin_tuple(url: str) -> tuple[str, str] | None:
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return (parsed.scheme.lower(), parsed.netloc.lower())


def _origin_allowed(request: Request, public_base_url: str | None) -> bool:
    origins = request.headers.getlist("origin")
    if not origins:
        return True
    if len(origins) > 1:
        return False
    presented = _origin_tuple(origins[0])
    if presented is None:
        return False
    allowed: set[tuple[str, str]] = set()
    req_origin = _origin_tuple(str(request.url))
    if req_origin is not None:
        allowed.add(req_origin)
    if public_base_url:
        pub_origin = _origin_tuple(public_base_url)
        if pub_origin is not None:
            allowed.add(pub_origin)
    return presented in allowed


def _principal_from_admin(admin: AuthContext) -> McpPrincipal:
    return McpPrincipal(
        token_id=admin.token_id,
        subject=admin.subject,
        scopes=admin.scopes,
        user_id=admin.user_id,
        project_id=admin.project_id,
        is_superadmin=admin.is_superadmin,
    )


def _check_gateway_routing_headers(
    request: Request, payload: dict[str, Any]
) -> JSONResponse | None:
    mcp_method = request.headers.get("mcp-method")
    if mcp_method is not None and mcp_method != payload.get("method"):
        return _mcp_error_response(
            status.HTTP_400_BAD_REQUEST,
            code=ERR_INVALID_REQUEST,
            message="Mcp-Method header does not match JSON-RPC method",
            req_id=_safe_req_id(payload.get("id")),
        )
    mcp_name = request.headers.get("mcp-name")
    if mcp_name is not None:
        method = payload.get("method")
        params = payload.get("params")
        expected_name: Any = None
        if isinstance(params, dict):
            if method == "tools/call":
                expected_name = params.get("name")
            elif method == "resources/read":
                expected_name = params.get("uri")
        if mcp_name != expected_name:
            return _mcp_error_response(
                status.HTTP_400_BAD_REQUEST,
                code=ERR_INVALID_REQUEST,
                message="Mcp-Name header does not match JSON-RPC target",
                req_id=_safe_req_id(payload.get("id")),
            )
    return None


@router.post(
    "/mcp",
    summary="Stateless MCP 2026-07-28 JSON-RPC operator endpoint",
    dependencies=[Depends(bearer_scheme), Depends(cookie_scheme)],
    response_model=None,
)
async def mcp_endpoint(
    request: Request,
    admin: AdminDep,
    settings: SettingsDep,
    store: McpStoreDep,
    backend: McpBackendDep,
) -> JSONResponse:
    """Handle one stateless MCP `2026-07-28` JSON-RPC 2.0 request."""
    if not _origin_allowed(request, settings.public_base_url):
        return _mcp_error_response(
            status.HTTP_403_FORBIDDEN,
            code=ERR_INVALID_REQUEST,
            message="untrusted Origin header",
        )
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return _mcp_error_response(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code=ERR_INVALID_REQUEST,
            message="Content-Type must be application/json",
        )
    for hdr_name in ("mcp-protocol-version", "mcp-method", "mcp-name"):
        if len(request.headers.getlist(hdr_name)) > 1:
            return _mcp_error_response(
                status.HTTP_400_BAD_REQUEST,
                code=ERR_INVALID_REQUEST,
                message=f"duplicate {hdr_name} header is not allowed",
            )
    proto_header = request.headers.get("mcp-protocol-version")
    if proto_header is not None and proto_header != MCP_PROTOCOL_VERSION:
        return _mcp_error_response(
            status.HTTP_400_BAD_REQUEST,
            code=ERR_INVALID_REQUEST,
            message=f"unsupported Mcp-Protocol-Version {proto_header!r}; expected {MCP_PROTOCOL_VERSION}",
        )

    limiter = _limiter_for(request, settings.mcp_rate_limit_per_token)
    rate_key = str(admin.token_id)
    if limiter.acquire(rate_key) is None:
        retry_after = str(limiter.retry_after(rate_key))
        return _mcp_error_response(
            status.HTTP_429_TOO_MANY_REQUESTS,
            code=ERR_INVALID_REQUEST,
            message="MCP per-token rate limit exceeded",
            extra_headers={"Retry-After": retry_after},
        )

    try:
        raw_bytes = await _read_bounded_body(request, settings.mcp_max_body_bytes)
    except HTTPException as exc:
        return _mcp_error_response(
            exc.status_code,
            code=ERR_INVALID_REQUEST,
            message=str(exc.detail),
        )

    try:
        parsed = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=_reject_non_finite,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        return _mcp_error_response(
            status.HTTP_400_BAD_REQUEST,
            code=ERR_PARSE_ERROR,
            message="invalid JSON-RPC payload",
        )

    if not isinstance(parsed, dict):
        return _mcp_error_response(
            status.HTTP_400_BAD_REQUEST,
            code=ERR_INVALID_REQUEST,
            message="JSON-RPC batch arrays and non-object payloads are not supported",
        )

    header_err = _check_gateway_routing_headers(request, parsed)
    if header_err is not None:
        return header_err

    adapter = McpAdapter(backend=backend, store=store, settings=settings)
    rpc_response = await adapter.handle_request(_principal_from_admin(admin), parsed)
    error_obj = rpc_response.get("error")
    status_code = status.HTTP_200_OK
    if (
        isinstance(error_obj, dict)
        and isinstance(error_obj.get("data"), dict)
        and error_obj["data"].get("code") == "mrtr_not_configured"
    ):
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(content=rpc_response, status_code=status_code, headers=_mcp_headers())
