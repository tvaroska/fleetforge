"""Threaded local HTTP artifact cache server with RFC 9110 `Range` (`206`) support (`V3-1`)."""

from __future__ import annotations

import http.server
import logging
import os
import re
import threading
import urllib.parse

from edge_relay.cache import ArtifactCacheError, DiskArtifactCache

logger = logging.getLogger(__name__)

_ARTIFACT_BIN_RE = re.compile(r"\A/v1/artifact/([0-9a-f]{64})/bin\Z")
_RANGE_RE = re.compile(r"\Abytes=(?:(\d+)-(\d*)|-(\d+))\Z")
_STREAM_CHUNK_BYTES = 65536


def parse_byte_range(header: str, total_size: int) -> tuple[int, int] | None:
    """Parse a single `Range: bytes=start-[end]` or suffix `bytes=-N` into inclusive `(start, end)`."""
    match = _RANGE_RE.match(header.strip())
    if match is None or total_size <= 0:
        return None
    suffix_str = match.group(3)
    if suffix_str is not None:
        suffix_len = int(suffix_str)
        if suffix_len <= 0:
            return None
        return max(0, total_size - suffix_len), total_size - 1
    start = int(match.group(1))
    end_str = match.group(2)
    end = total_size - 1 if not end_str else min(int(end_str), total_size - 1)
    if start >= total_size or end < start:
        return None
    return start, end


class EdgeArtifactHttpServer:
    """Serves `/v1/artifact/{sha256}/bin` from `DiskArtifactCache` to child fleet nodes."""

    def __init__(
        self,
        cache: DiskArtifactCache,
        *,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
    ) -> None:
        self._cache = cache
        self._bind_host = bind_host
        self._bind_port = bind_port
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("EdgeArtifactHttpServer is not running")
        host, port = self._server.server_address[:2]
        host_str = host.decode("ascii") if isinstance(host, bytes) else str(host)
        if ":" in host_str and not host_str.startswith("["):
            return f"http://[{host_str}]:{port}"
        return f"http://{host_str}:{port}"

    def start(self) -> str:
        cache = self._cache

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/healthz":
                    body = b'{"status":"ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                match = _ARTIFACT_BIN_RE.match(parsed.path)
                if match is None:
                    self.send_error(404, "not found")
                    return

                sha256 = match.group(1)
                query = f"?{parsed.query}" if parsed.query else ""
                try:
                    blob_path = cache.resolve_or_pull(sha256, f"{parsed.path}{query}")
                except ArtifactCacheError as exc:
                    status_code = 503 if not cache.upstream_online else 502
                    self.send_error(status_code, str(exc))
                    return

                try:
                    handle = blob_path.open("rb")
                except FileNotFoundError:
                    self.send_error(503, "artifact evicted concurrently; retry")
                    return

                with handle:
                    total_size = os.fstat(handle.fileno()).st_size
                    range_hdr = self.headers.get("Range")
                    start = 0
                    end = total_size - 1
                    status_code = 200
                    if range_hdr:
                        parsed_range = parse_byte_range(range_hdr, total_size)
                        if parsed_range is None:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total_size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        start, end = parsed_range
                        status_code = 206

                    length = end - start + 1
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("ETag", f'"{sha256}"')
                    if status_code == 206:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()

                    remaining = length
                    handle.seek(start)
                    while remaining > 0:
                        chunk = handle.read(min(_STREAM_CHUNK_BYTES, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)

            def log_message(self, _fmt: str, *_args: object) -> None:
                # Never log query-string bearer tokens (`?exp=&sig=`).
                return

        self._server = http.server.ThreadingHTTPServer((self._bind_host, self._bind_port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
