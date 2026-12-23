"""Shared outbound-only HTTPS client, URL/token guards, and A2UI `v0.8` JSONL helpers (`UI-8`).

Zero inbound sockets, HTTP servers, or WebSocket backchannels: every interaction with
Fleetforge uses outbound `HTTPS PUT` / `GET` / `POST` with a project-pinned `ffa_...` token.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import urllib.parse
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any, Literal

import httpx

from fleetforge.auth.tokens import ADMIN_TOKEN_PREFIX
from fleetforge.surfaces import SURFACE_PUT_MAX_BYTES, SurfaceValidationError

logger = logging.getLogger(__name__)

A2UI_V08_KEYS: frozenset[str] = frozenset(
    {"beginRendering", "surfaceUpdate", "dataModelUpdate", "deleteSurface"}
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})
_TOKEN_PREFIX = f"{ADMIN_TOKEN_PREFIX}_"


def _is_loopback_host(host: str) -> bool:
    return host.strip("[]").lower() in _LOOPBACK_HOSTS


def validate_outbound_base_url(
    base_url: str,
    *,
    allow_insecure_loopback: bool = False,
) -> str:
    """Validate an outbound Fleetforge API base URL (`https://` strict, optional loopback `http://`)."""
    if not isinstance(base_url, str):
        raise ValueError("base_url must be a string")
    trimmed = base_url.strip()
    if not trimmed:
        raise ValueError("base_url must not be empty")
    if any(ch <= " " or ch == "\x7f" for ch in trimmed):
        raise ValueError("base_url must not contain whitespace or control characters")

    parsed = urllib.parse.urlsplit(trimmed)
    scheme = parsed.scheme.lower()
    if scheme in ("ws", "wss"):
        raise ValueError("WebSocket schemes (ws, wss) are forbidden for outbound adapters")
    if scheme not in ("http", "https"):
        raise ValueError("base_url must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url must not embed credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url must not contain query or fragment components")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("base_url has an invalid port") from exc

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("base_url must include a hostname")

    if scheme == "http":
        if not allow_insecure_loopback or not _is_loopback_host(host):
            raise ValueError(
                "http:// is forbidden unless targeting loopback with allow_insecure_loopback=True"
            )

    return trimmed.rstrip("/")


def validate_publisher_token(token: str) -> str:
    """Validate a project-pinned `ffa_...` bearer token without logging its value."""
    if not isinstance(token, str):
        raise ValueError("publisher token must be a string")
    if not token:
        raise ValueError("publisher token must not be empty")
    if any(ch <= " " or ch == "\x7f" for ch in token):
        raise ValueError("publisher token must not contain whitespace or control characters")
    if not token.startswith(_TOKEN_PREFIX) or len(token) <= len(_TOKEN_PREFIX):
        raise ValueError("publisher token must start with 'ffa_'")
    return token


def _reject_non_finite_json(token: str) -> Any:
    raise SurfaceValidationError(f"non-finite JSON constant {token!r} is not allowed")


def _coerce_v08_line(raw_line: str, line_no: int) -> dict[str, Any]:
    encoded = raw_line.encode("utf-8")
    if len(encoded) > SURFACE_PUT_MAX_BYTES:
        raise SurfaceValidationError(
            f"A2UI v0.8 JSONL line {line_no} exceeds {SURFACE_PUT_MAX_BYTES} byte limit"
        )
    try:
        parsed = json.loads(raw_line, parse_constant=_reject_non_finite_json)
    except RecursionError as exc:
        raise SurfaceValidationError(
            f"A2UI v0.8 JSONL line {line_no} exceeds maximum nesting depth"
        ) from exc
    except json.JSONDecodeError as exc:
        raise SurfaceValidationError(f"invalid JSON on A2UI v0.8 line {line_no}") from exc

    if not isinstance(parsed, dict):
        raise SurfaceValidationError(f"A2UI v0.8 JSONL line {line_no} must be a JSON object")

    matched_keys = [k for k in A2UI_V08_KEYS if k in parsed]
    if not matched_keys:
        raise SurfaceValidationError(
            f"A2UI v0.8 JSONL line {line_no} has no recognized v0.8 message key"
        )
    for key in matched_keys:
        if not isinstance(parsed[key], dict):
            raise SurfaceValidationError(
                f"A2UI v0.8 message {key!r} on line {line_no} must be a JSON object"
            )
    return parsed


def parse_a2ui_v08_jsonl(
    text_or_lines: str | bytes | Sequence[str],
    *,
    max_bytes: int = SURFACE_PUT_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Parse newline-delimited A2UI `v0.8` JSONL into the JSON array shape expected by `PUT /surface`."""
    if isinstance(text_or_lines, bytes):
        if len(text_or_lines) > max_bytes:
            raise SurfaceValidationError(f"A2UI v0.8 payload exceeds {max_bytes} byte limit")
        try:
            text_val = text_or_lines.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SurfaceValidationError("A2UI v0.8 payload must be valid UTF-8") from exc
        lines = text_val.splitlines()
    elif isinstance(text_or_lines, str):
        if len(text_or_lines.encode("utf-8")) > max_bytes:
            raise SurfaceValidationError(f"A2UI v0.8 payload exceeds {max_bytes} byte limit")
        lines = text_or_lines.splitlines()
    elif isinstance(text_or_lines, Sequence) and not isinstance(
        text_or_lines, (bytes, bytearray, str)
    ):
        line_list = [str(item) for item in text_or_lines]
        raw_joined = "\n".join(line_list)
        if len(raw_joined.encode("utf-8")) > max_bytes:
            raise SurfaceValidationError(f"A2UI v0.8 payload exceeds {max_bytes} byte limit")
        lines = line_list
    else:
        raise SurfaceValidationError("A2UI v0.8 JSONL input must be str, bytes, or line sequence")

    messages: list[dict[str, Any]] = []
    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        messages.append(_coerce_v08_line(stripped, idx))

    if not messages:
        raise SurfaceValidationError("A2UI v0.8 JSONL payload contains no messages")

    serialized = json.dumps(messages, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(serialized) > max_bytes:
        raise SurfaceValidationError(f"coalesced A2UI v0.8 payload exceeds {max_bytes} byte limit")
    return messages


def _apply_readonly_override(
    payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    ui_readonly: bool,
) -> dict[str, Any] | list[dict[str, Any]]:
    if isinstance(payload, Mapping):
        if "messages" in payload and isinstance(payload["messages"], Sequence):
            updated_msgs = _apply_readonly_override(payload["messages"], ui_readonly)
            copied = dict(payload)
            copied["messages"] = updated_msgs
            return copied
        copied = dict(payload)
        if "beginRendering" in copied and isinstance(copied["beginRendering"], Mapping):
            meta = dict(copied["beginRendering"])
            meta["ui_readonly"] = ui_readonly
            copied["beginRendering"] = meta
        elif "createSurface" in copied and isinstance(copied["createSurface"], Mapping):
            meta = dict(copied["createSurface"])
            meta["ui_readonly"] = ui_readonly
            copied["createSurface"] = meta
        else:
            copied["ui_readonly"] = ui_readonly
        return copied

    out: list[dict[str, Any]] = []
    applied = False
    for item in payload:
        entry = dict(item)
        if "beginRendering" in entry and isinstance(entry["beginRendering"], Mapping):
            meta = dict(entry["beginRendering"])
            meta["ui_readonly"] = ui_readonly
            entry["beginRendering"] = meta
            applied = True
        elif "createSurface" in entry and isinstance(entry["createSurface"], Mapping):
            meta = dict(entry["createSurface"])
            meta["ui_readonly"] = ui_readonly
            entry["createSurface"] = meta
            applied = True
        out.append(entry)
    if not applied:
        out.insert(0, {"beginRendering": {"ui_readonly": ui_readonly}})
    return out


def _record_seen_id(
    seen_ids: MutableMapping[str, None] | set[str],
    action_id: str,
    *,
    max_seen: int,
) -> None:
    if isinstance(seen_ids, OrderedDict):
        seen_ids.pop(action_id, None)
        seen_ids[action_id] = None
        while len(seen_ids) > max_seen:
            seen_ids.popitem(last=False)
        return
    if isinstance(seen_ids, MutableMapping):
        seen_ids[action_id] = None
        while len(seen_ids) > max_seen:
            oldest = next(iter(seen_ids))
            del seen_ids[oldest]
        return
    seen_ids.add(action_id)
    while len(seen_ids) > max_seen:
        victim = next((item for item in seen_ids if item != action_id), None)
        if victim is None:
            break
        seen_ids.discard(victim)


class OutboundSurfaceClient:
    """Outbound-only HTTPS client for MicroSurface publishing and inbox draining (`UI-8`)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        allow_insecure_loopback: bool = False,
        timeout_s: float = 10.0,
        max_retries: int = 2,
        retry_backoff_s: float = 0.05,
        ca_cert_path: str | Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = validate_outbound_base_url(
            base_url,
            allow_insecure_loopback=allow_insecure_loopback,
        )
        self._token = validate_publisher_token(token)
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        self._max_retries = max_retries
        self._retry_backoff_s = max(0.0, retry_backoff_s)

        parsed = urllib.parse.urlsplit(self._base_url)
        is_loopback = _is_loopback_host(parsed.hostname or "")
        verify: bool | str = str(ca_cert_path) if ca_cert_path is not None else True

        client_kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": timeout_s,
            "trust_env": not is_loopback,
            "verify": verify,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**client_kwargs)
        self._seen_ids: OrderedDict[str, None] = OrderedDict()

    @property
    def base_url(self) -> str:
        return self._base_url

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> OutboundSurfaceClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        req_headers = self._auth_headers()
        if headers:
            req_headers.update(headers)

        attempt = 0
        while True:
            try:
                response = await self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    content=content,
                    headers=req_headers,
                )
            except httpx.TransportError:
                if attempt >= self._max_retries:
                    raise
                attempt += 1
                await asyncio.sleep(self._retry_backoff_s * attempt)
                continue

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                attempt += 1
                await asyncio.sleep(self._retry_backoff_s * attempt)
                continue

            response.raise_for_status()
            return response

    async def put_surface(
        self,
        device_id: str,
        payload: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | bytes,
        *,
        fmt: Literal["auto", "micro", "a2ui"] = "auto",
        ui_readonly: bool | None = None,
    ) -> dict[str, Any]:
        """Publish a MicroSurface or A2UI document via outbound `PUT /v1/devices/{id}/surface`."""
        path = f"/v1/devices/{urllib.parse.quote(device_id, safe='')}/surface"
        params = {"format": fmt}

        if isinstance(payload, (str, bytes)):
            raw_bytes = payload.encode("utf-8") if isinstance(payload, str) else payload
            if len(raw_bytes) > SURFACE_PUT_MAX_BYTES:
                raise SurfaceValidationError(
                    f"surface payload exceeds {SURFACE_PUT_MAX_BYTES} byte limit"
                )
            if ui_readonly is not None and fmt == "a2ui":
                parsed_msgs = parse_a2ui_v08_jsonl(raw_bytes)
                body_obj = _apply_readonly_override(parsed_msgs, ui_readonly)
                encoded_obj = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=True).encode(
                    "utf-8"
                )
                if len(encoded_obj) > SURFACE_PUT_MAX_BYTES:
                    raise SurfaceValidationError(
                        f"surface payload exceeds {SURFACE_PUT_MAX_BYTES} byte limit"
                    )
                resp = await self._request_with_retry(
                    "PUT",
                    path,
                    params=params,
                    content=encoded_obj,
                    headers={"Content-Type": "application/a2ui+json"},
                )
                return dict(resp.json())
            ctype = "application/x-ndjson" if fmt == "a2ui" else "application/json"
            resp = await self._request_with_retry(
                "PUT",
                path,
                params=params,
                content=raw_bytes,
                headers={"Content-Type": ctype},
            )
            return dict(resp.json())

        body_payload: dict[str, Any] | list[dict[str, Any]]
        if ui_readonly is not None:
            body_payload = _apply_readonly_override(payload, ui_readonly)
        elif isinstance(payload, Mapping):
            body_payload = dict(payload)
        else:
            body_payload = [dict(item) for item in payload]

        encoded = json.dumps(body_payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        if len(encoded) > SURFACE_PUT_MAX_BYTES:
            raise SurfaceValidationError(
                f"surface payload exceeds {SURFACE_PUT_MAX_BYTES} byte limit"
            )
        ctype = "application/a2ui+json" if fmt == "a2ui" else "application/json"
        resp = await self._request_with_retry(
            "PUT",
            path,
            params=params,
            content=encoded,
            headers={"Content-Type": ctype},
        )
        return dict(resp.json())

    async def put_a2ui_v08_jsonl(
        self,
        device_id: str,
        jsonl: str | bytes | Sequence[str],
        *,
        ui_readonly: bool | None = None,
    ) -> dict[str, Any]:
        """Parse and validate A2UI `v0.8` JSONL, then `PUT` to `/surface?format=a2ui`."""
        messages = parse_a2ui_v08_jsonl(jsonl)
        return await self.put_surface(
            device_id,
            messages,
            fmt="a2ui",
            ui_readonly=ui_readonly,
        )

    async def drain_inbox(
        self,
        device_id: str,
        handler: Callable[[dict[str, Any]], Awaitable[Any] | Any],
        *,
        limit: int = 50,
        seen_ids: MutableMapping[str, None] | set[str] | None = None,
        max_seen: int = 1024,
    ) -> list[dict[str, Any]]:
        """Drain pending device actions, invoke `handler`, and ack only succeeded/seen IDs."""
        if max_seen < 1:
            raise ValueError("max_seen must be positive")
        bounded_limit = max(1, min(200, int(limit)))
        quoted_id = urllib.parse.quote(device_id, safe="")
        inbox_resp = await self._request_with_retry(
            "GET",
            f"/v1/devices/{quoted_id}/surface/inbox",
            params={"limit": bounded_limit},
        )
        inbox_data = inbox_resp.json()
        actions = inbox_data.get("actions", [])
        if not isinstance(actions, list) or not actions:
            return []

        dedup_store = self._seen_ids if seen_ids is None else seen_ids
        processed: list[dict[str, Any]] = []
        ack_ids: list[str] = []

        for raw_action in actions:
            if not isinstance(raw_action, Mapping):
                continue
            action = dict(raw_action)
            aid = str(action.get("id") or "")
            if not aid:
                continue
            if aid in dedup_store:
                ack_ids.append(aid)
                continue
            try:
                outcome = handler(action)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception as exc:  # noqa: BLE001 - user-supplied handler boundary; never ack failed actions
                logger.warning(
                    "Inbox handler failed for action %s on %s (%s); leaving un-acked",
                    aid,
                    device_id,
                    type(exc).__name__,
                )
                continue
            _record_seen_id(dedup_store, aid, max_seen=max_seen)
            ack_ids.append(aid)
            processed.append(action)

        if ack_ids:
            await self._request_with_retry(
                "POST",
                f"/v1/devices/{quoted_id}/surface/inbox/ack",
                json_body={"action_ids": ack_ids},
            )

        return processed
