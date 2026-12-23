"""HTTP GET + Range-resume artifact downloader with strict TLS and size/hash verification."""

from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from linux_agent.config import LinuxAgentConfig, build_announce_identity
from linux_agent.crypto import sha256_file
from linux_agent.state import AgentCredentials, StateStore

_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_NON_RETRYABLE_HTTP = frozenset({400, 401, 403, 404, 405, 410, 413, 414, 422})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class DownloadError(OSError):
    """Base error for artifact downloads."""


class NonRetryableDownloadError(DownloadError):
    """Error that must not be retried (4xx auth/missing, hash/size/range mismatch, bad URL)."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent automatic redirect following so scheme downgrades and Range are enforced."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def is_loopback_host(hostname: str | None) -> bool:
    return (hostname or "").lower() in _LOOPBACK_HOSTS


def validate_download_url(url: str, *, allow_http: bool = False) -> urllib.parse.SplitResult:
    """Validate artifact URL scheme (`https`, or `http` only on loopback / `allow_http`)."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or not parsed.hostname:
        raise NonRetryableDownloadError(f"unsupported artifact URL: {url!r}")
    if parsed.scheme == "http" and not allow_http and not is_loopback_host(parsed.hostname):
        raise NonRetryableDownloadError(f"refusing insecure http:// artifact URL: {url!r}")
    return parsed


def build_ssl_context(
    *,
    ca_cert_path: Path | None = None,
    client_cert_path: Path | None = None,
    client_key_path: Path | None = None,
) -> ssl.SSLContext:
    """Build a TLS >= 1.2 SSLContext with optional custom CA and mTLS client cert."""
    ctx = ssl.create_default_context(cafile=str(ca_cert_path) if ca_cert_path else None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if client_cert_path is not None:
        ctx.load_cert_chain(
            certfile=str(client_cert_path),
            keyfile=str(client_key_path) if client_key_path else None,
        )
    return ctx


def _build_opener(
    parsed: urllib.parse.SplitResult,
    *,
    ssl_ctx: ssl.SSLContext,
) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
    if is_loopback_host(parsed.hostname):
        handlers.append(urllib.request.ProxyHandler({}))
    if parsed.scheme == "https":
        handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
    return urllib.request.build_opener(*handlers)


def _open_get_with_redirects(
    url: str,
    *,
    offset: int,
    allow_http: bool,
    timeout_s: float,
    ca_cert_path: Path | None,
    client_cert_path: Path | None,
    client_key_path: Path | None,
    max_redirects: int = 5,
) -> tuple[http.client.HTTPResponse, str]:
    current_url = url
    initial_parts = validate_download_url(current_url, allow_http=allow_http)
    initial_origin = (initial_parts.scheme, initial_parts.netloc)

    for _ in range(max_redirects + 1):
        parsed = validate_download_url(current_url, allow_http=allow_http)
        same_origin = (parsed.scheme, parsed.netloc) == initial_origin
        ssl_ctx = build_ssl_context(
            ca_cert_path=ca_cert_path,
            client_cert_path=client_cert_path if same_origin else None,
            client_key_path=client_key_path if same_origin else None,
        )
        headers: dict[str, str] = {}
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
        req = urllib.request.Request(current_url, headers=headers, method="GET")  # noqa: S310
        opener = _build_opener(parsed, ssl_ctx=ssl_ctx)
        try:
            resp: http.client.HTTPResponse = opener.open(req, timeout=timeout_s)
            return resp, current_url
        except urllib.error.HTTPError as exc:
            if exc.code not in _REDIRECT_CODES:
                raise
            location = exc.headers.get("Location") if exc.headers else None
            exc.close()
            if not location:
                raise NonRetryableDownloadError(
                    f"redirect {exc.code} missing Location header"
                ) from None
            next_url = urllib.parse.urljoin(current_url, location)
            next_parts = validate_download_url(next_url, allow_http=allow_http)
            if parsed.scheme == "https" and next_parts.scheme == "http" and not allow_http:
                raise NonRetryableDownloadError(
                    "refusing https -> http downgrade redirect"
                ) from None
            current_url = next_url
    raise NonRetryableDownloadError("too many HTTP redirects")


def _validate_partial_response(
    headers: http.client.HTTPMessage,
    *,
    offset: int,
    expected_size: int,
) -> None:
    content_range = headers.get("Content-Range")
    if not content_range:
        raise NonRetryableDownloadError("206 response missing Content-Range header")
    match = _CONTENT_RANGE_RE.fullmatch(content_range.strip())
    if not match:
        raise NonRetryableDownloadError(f"malformed Content-Range: {content_range!r}")
    start = int(match.group(1))
    end = int(match.group(2))
    total_raw = match.group(3)
    if start != offset or end < start:
        raise NonRetryableDownloadError(
            f"Content-Range {content_range!r} does not match requested offset {offset}"
        )
    if total_raw != "*" and int(total_raw) != expected_size:
        raise NonRetryableDownloadError(
            f"Content-Range total {total_raw} != expected_size {expected_size}"
        )


def _stream_into_file(
    resp: http.client.HTTPResponse,
    dest_path: Path,
    *,
    truncate: bool,
    initial_written: int,
    expected_size: int,
    chunk_size: int,
    on_progress: Callable[[int, int], None] | None,
) -> int:
    mode = "wb" if truncate else "ab"
    written = 0 if truncate else initial_written
    with dest_path.open(mode) as handle:
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            if written + len(chunk) > expected_size:
                raise NonRetryableDownloadError(
                    f"artifact size overflow: {written + len(chunk)} > {expected_size}"
                )
            handle.write(chunk)
            written += len(chunk)
            if on_progress is not None:
                on_progress(written, expected_size)
        handle.flush()
        os.fsync(handle.fileno())
    return written


def _handle_http_error(
    exc: urllib.error.HTTPError,
    dest_path: Path,
    *,
    expected_size: int,
    retried_416: bool,
) -> tuple[bool, bool]:
    """Return `(done, new_retried_416)` or raise `DownloadError` / `NonRetryableDownloadError`."""
    code = exc.code
    exc.close()
    if code == 416:
        current_size = dest_path.stat().st_size if dest_path.exists() else 0
        if current_size == expected_size:
            return True, retried_416
        if retried_416:
            raise NonRetryableDownloadError("HTTP 416 range error after reset") from exc
        dest_path.unlink(missing_ok=True)
        return False, True
    if code in _NON_RETRYABLE_HTTP or (400 <= code < 500 and code not in {408, 429}):
        raise NonRetryableDownloadError(f"HTTP {code} downloading artifact") from exc
    raise DownloadError(f"transient HTTP {code} downloading artifact") from exc


def _verify_completed_file(dest_path: Path, *, expected_size: int, expected_sha256: str) -> str:
    actual_size = dest_path.stat().st_size if dest_path.exists() else -1
    if actual_size != expected_size:
        dest_path.unlink(missing_ok=True)
        raise NonRetryableDownloadError(
            f"downloaded size mismatch: got {actual_size}, expected {expected_size}"
        )
    digest = sha256_file(dest_path)
    if digest != expected_sha256:
        dest_path.unlink(missing_ok=True)
        raise NonRetryableDownloadError(
            f"sha256 mismatch: got {digest}, expected {expected_sha256}"
        )
    return digest


def download_with_range_resume(
    url: str,
    dest_path: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    ca_cert_path: Path | None = None,
    client_cert_path: Path | None = None,
    client_key_path: Path | None = None,
    timeout_s: float = 30.0,
    max_retries: int = 5,
    backoff_base_s: float = 0.5,
    chunk_size: int = 65536,
    allow_http: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Path:
    """Download `url` into `dest_path` using GET + Range resume and disk SHA-256 verification."""
    if expected_size <= 0:
        raise NonRetryableDownloadError(f"expected_size must be positive, got {expected_size}")
    if not _SHA256_RE.fullmatch(expected_sha256):
        raise NonRetryableDownloadError("expected_sha256 must be 64 lowercase hex chars")
    validate_download_url(url, allow_http=allow_http)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    attempt = 0
    full_restarts = 0
    retried_416 = False

    while True:
        offset = dest_path.stat().st_size if dest_path.exists() else 0
        if offset > expected_size:
            dest_path.unlink(missing_ok=True)
            offset = 0
        if offset == expected_size:
            try:
                _verify_completed_file(
                    dest_path,
                    expected_size=expected_size,
                    expected_sha256=expected_sha256,
                )
                return dest_path
            except NonRetryableDownloadError:
                offset = 0

        try:
            resp, _ = _open_get_with_redirects(
                url,
                offset=offset,
                allow_http=allow_http,
                timeout_s=timeout_s,
                ca_cert_path=ca_cert_path,
                client_cert_path=client_cert_path,
                client_key_path=client_key_path,
            )
            try:
                status_code = resp.status
                truncate = offset == 0
                if offset > 0:
                    if status_code == 206:
                        _validate_partial_response(
                            resp.headers,
                            offset=offset,
                            expected_size=expected_size,
                        )
                    elif status_code == 200:
                        full_restarts += 1
                        if full_restarts > 2:
                            raise NonRetryableDownloadError(
                                "server repeatedly ignored Range header with 200 OK"
                            )
                        truncate = True
                    else:
                        raise NonRetryableDownloadError(
                            f"unexpected HTTP status {status_code} on ranged GET"
                        )
                elif status_code == 206:
                    _validate_partial_response(
                        resp.headers,
                        offset=0,
                        expected_size=expected_size,
                    )
                elif status_code != 200:
                    raise NonRetryableDownloadError(f"unexpected HTTP status {status_code}")

                written = _stream_into_file(
                    resp,
                    dest_path,
                    truncate=truncate,
                    initial_written=offset,
                    expected_size=expected_size,
                    chunk_size=chunk_size,
                    on_progress=on_progress,
                )
                if written < expected_size:
                    raise DownloadError(f"short read: {written} < {expected_size}")
                break
            finally:
                resp.close()
        except NonRetryableDownloadError:
            raise
        except urllib.error.HTTPError as exc:
            try:
                done, retried_416 = _handle_http_error(
                    exc,
                    dest_path,
                    expected_size=expected_size,
                    retried_416=retried_416,
                )
                if done:
                    break
                continue
            except NonRetryableDownloadError:
                raise
            except DownloadError as retry_exc:
                attempt += 1
                if attempt > max_retries:
                    raise DownloadError(str(retry_exc)) from retry_exc
        except ssl.SSLCertVerificationError as exc:
            raise NonRetryableDownloadError(f"TLS certificate verification failed: {exc}") from exc
        except (OSError, http.client.HTTPException) as exc:
            attempt += 1
            if attempt > max_retries:
                raise DownloadError(f"download failed after {max_retries} retries: {exc}") from exc

        delay = backoff_base_s * (1 << (attempt - 1))
        if delay > 0:
            sleep_fn(delay)

    _verify_completed_file(dest_path, expected_size=expected_size, expected_sha256=expected_sha256)
    return dest_path


def enroll_device(
    config: LinuxAgentConfig,
    token: str,
    *,
    timeout_s: float = 15.0,
) -> AgentCredentials:
    """Exchange a single-use `ffe_...` enrollment token over `POST /v1/enroll`."""
    if not token or not token.strip():
        raise ValueError("enrollment token must not be empty")
    url = config.api_base.rstrip("/") + "/v1/enroll"
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"invalid api_base URL: {config.api_base!r}")
    if parsed.scheme == "http" and not config.allow_http and not is_loopback_host(parsed.hostname):
        raise ValueError(f"refusing insecure http:// enrollment URL: {url!r}")

    store = StateStore(config.state_dir)
    state = store.load_state(default_fw_version=config.fw_version)
    caps = ["ota", "apply", "cancel", "rollback", "reboot"]
    if config.require_signature:
        caps.append("sig")
    identity = build_announce_identity(
        config,
        fw_version=state.fw_version,
        rollback_capable=state.rollback_capable,
        capabilities=caps,
        reset_reason="poweron",
        safe_mode=state.crash_tracker.safe_mode,
        secrets_rev=state.secrets_rev,
    )
    body = json.dumps({"token": token.strip(), **identity}, separators=(",", ":")).encode("utf-8")

    handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
    if is_loopback_host(parsed.hostname):
        handlers.append(urllib.request.ProxyHandler({}))
    if parsed.scheme == "https":
        ssl_ctx = build_ssl_context(
            ca_cert_path=config.ca_cert_path,
            client_cert_path=config.client_cert_path,
            client_key_path=config.client_key_path,
        )
        handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(  # noqa: S310
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RuntimeError(f"enrollment failed with HTTP {exc.code}") from exc

    creds = AgentCredentials.from_dict(raw)
    if creds.device_id != config.device_id:
        raise RuntimeError(
            f"enrollment returned mismatched device_id {creds.device_id!r} "
            f"(expected {config.device_id!r})"
        )
    store.save_credentials(creds)
    return creds
