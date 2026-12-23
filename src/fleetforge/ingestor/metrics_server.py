"""Minimal fail-closed HTTP/1.1 Prometheus `/metrics` server for the ingestor (`P-1`).

Pure stdlib `asyncio.start_server` with bounded header reads (`<= 8192` bytes), a 5 s read
timeout, strict `GET /metrics` routing, and constant-time bearer-token authentication.
When `bearer_token` is unset or blank, requests to `/metrics` fail closed with `503`.
"""

from __future__ import annotations

import asyncio
import logging

from fleetforge.metrics import PROMETHEUS_CONTENT_TYPE, IngestorMetrics, verify_bearer_token

logger = logging.getLogger("fleetforge.ingestor.metrics")

MAX_HEADER_BYTES = 8192
READ_TIMEOUT_S = 5.0
WRITE_TIMEOUT_S = 5.0
MAX_CONCURRENT_CONNECTIONS = 16

_STATUS_REASONS: dict[int, str] = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    431: "Request Header Fields Too Large",
    503: "Service Unavailable",
}


class _HeaderTooLargeError(Exception):
    pass


class _MalformedRequestError(Exception):
    pass


async def _read_raw_headers(reader: asyncio.StreamReader) -> bytes:
    buf = bytearray()
    async with asyncio.timeout(READ_TIMEOUT_S):
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                raise _MalformedRequestError("unexpected EOF before end of headers")
            buf.extend(chunk)
            if len(buf) > MAX_HEADER_BYTES:
                raise _HeaderTooLargeError("request headers exceed 8192 bytes")
            if b"\r\n\r\n" in buf or b"\n\n" in buf:
                return bytes(buf)


def _parse_request_head(raw: bytes) -> tuple[str, str, dict[str, str]]:
    head_bytes = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
    lines = head_bytes.decode("latin-1").replace("\r\n", "\n").split("\n")
    if not lines or not lines[0].strip():
        raise _MalformedRequestError("empty request line")

    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[0] or not parts[1] or not parts[2].startswith("HTTP/"):
        raise _MalformedRequestError("malformed HTTP request line")

    method, target, _version = parts
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line:
            raise _MalformedRequestError("malformed header line")
        name, _, value = line.partition(":")
        key = name.strip().lower()
        if not key:
            raise _MalformedRequestError("empty header name")
        if key == "authorization" and key in headers:
            raise _MalformedRequestError("duplicate authorization header")
        headers[key] = value.strip()
    return method, target, headers


def _build_http_response(
    status_code: int,
    body: bytes,
    *,
    content_type: str = "text/plain; charset=utf-8",
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    reason = _STATUS_REASONS.get(status_code, "Error")
    header_lines = [
        f"HTTP/1.1 {status_code} {reason}",
        f"Content-Type: {content_type}",
        "Cache-Control: no-store",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    if extra_headers:
        for name, value in extra_headers.items():
            header_lines.append(f"{name}: {value}")
    head = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii")
    return head + body


async def _write_and_close(writer: asyncio.StreamWriter, payload: bytes) -> None:
    try:
        writer.write(payload)
        async with asyncio.timeout(WRITE_TIMEOUT_S):
            await writer.drain()
    except (OSError, TimeoutError):
        transport = writer.transport
        if transport is not None:
            transport.abort()
    finally:
        writer.close()
        try:
            async with asyncio.timeout(WRITE_TIMEOUT_S):
                await writer.wait_closed()
        except (OSError, TimeoutError):
            transport = writer.transport
            if transport is not None:
                transport.abort()


async def _handle_connection(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    registry: IngestorMetrics,
    bearer_token: str | None,
) -> None:
    try:
        raw = await _read_raw_headers(reader)
        method, target, headers = _parse_request_head(raw)
    except TimeoutError:
        await _write_and_close(writer, _build_http_response(408, b"request timeout\n"))
        return
    except _HeaderTooLargeError:
        await _write_and_close(writer, _build_http_response(431, b"request headers too large\n"))
        return
    except _MalformedRequestError:
        await _write_and_close(writer, _build_http_response(400, b"bad request\n"))
        return

    if method != "GET":
        await _write_and_close(
            writer,
            _build_http_response(405, b"method not allowed\n", extra_headers={"Allow": "GET"}),
        )
        return

    path = target.split("?", 1)[0]
    if path != "/metrics":
        await _write_and_close(writer, _build_http_response(404, b"not found\n"))
        return

    if not bearer_token or not bearer_token.strip():
        await _write_and_close(
            writer,
            _build_http_response(503, b"metrics bearer token not configured\n"),
        )
        return

    if not verify_bearer_token(headers.get("authorization"), bearer_token):
        await _write_and_close(
            writer,
            _build_http_response(
                401,
                b"unauthorized\n",
                extra_headers={"WWW-Authenticate": "Bearer"},
            ),
        )
        return

    body = registry.render().encode("utf-8")
    await _write_and_close(
        writer,
        _build_http_response(200, body, content_type=PROMETHEUS_CONTENT_TYPE),
    )


async def start_metrics_server(
    host: str,
    port: int,
    *,
    registry: IngestorMetrics,
    bearer_token: str | None,
) -> asyncio.Server:
    """Start the ingestor's fail-closed Prometheus `/metrics` HTTP/1.1 server."""

    sem = asyncio.Semaphore(MAX_CONCURRENT_CONNECTIONS)

    async def client_connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if sem.locked():
            await _write_and_close(writer, _build_http_response(503, b"too many connections\n"))
            return
        async with sem:
            await _handle_connection(reader, writer, registry=registry, bearer_token=bearer_token)

    return await asyncio.start_server(
        client_connected, host=host, port=port, limit=MAX_HEADER_BYTES
    )
