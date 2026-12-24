"""Content-addressed on-disk SHA-256 artifact cache with single-flight upstream pull (`V3-1`)."""

from __future__ import annotations

import hashlib
import os
import ssl
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from edge_relay.config import SHA256_HEX_RE


class ArtifactCacheError(RuntimeError):
    """Raised when an artifact digest is invalid, corrupt, or unreachable offline."""


UpstreamFetcher = Callable[[str], bytes]


class DiskArtifactCache:
    """Persistent SHA-256 verified artifact cache for UGV / field edge relays.

    Guarantees:
    - Only blobs whose SHA-256 matches the requested 64-hex digest are committed via
      atomic temp-file + `fsync` + `os.replace`.
    - Concurrent cache misses for the same `sha256` serialize behind a per-digest lock so
      N simultaneous child drones trigger at most ONE upstream pull.
    - Total on-disk usage stays bounded by `max_bytes` via mtime LRU eviction.
    """

    def __init__(
        self,
        cache_dir: Path,
        *,
        max_bytes: int = 128 * 1024 * 1024,
        max_artifact_bytes: int = 16 * 1024 * 1024,
        upstream_base_url: str = "",
        upstream_fetcher: UpstreamFetcher | None = None,
        ssl_context: ssl.SSLContext | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self._dir = cache_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._max_bytes = max_bytes
        self._max_artifact_bytes = max_artifact_bytes
        self._upstream_base_url = upstream_base_url.rstrip("/")
        self._upstream_fetcher = upstream_fetcher
        self._ssl_context = ssl_context
        self._timeout_s = timeout_s
        self.upstream_online = True
        self.upstream_fetches = 0
        self.cache_hits = 0
        self._meta_lock = threading.Lock()
        self._digest_locks: dict[str, threading.Lock] = {}

    @property
    def has_upstream(self) -> bool:
        return bool(self._upstream_fetcher is not None or self._upstream_base_url)

    def _validate_sha(self, sha256: str) -> str:
        if not SHA256_HEX_RE.match(sha256):
            raise ArtifactCacheError(f"invalid sha256 digest: {sha256!r}")
        return sha256

    def _blob_path(self, sha256: str) -> Path:
        self._validate_sha(sha256)
        return self._dir / f"{sha256}.bin"

    def _lock_for(self, sha256: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._digest_locks.get(sha256)
            if lock is None:
                lock = threading.Lock()
                self._digest_locks[sha256] = lock
            return lock

    def cached_digests(self) -> list[str]:
        digests: list[str] = []
        for entry in sorted(self._dir.glob("*.bin")):
            stem = entry.stem
            if SHA256_HEX_RE.match(stem) and entry.is_file():
                digests.append(stem)
        return digests

    def has(self, sha256: str) -> bool:
        try:
            path = self._blob_path(sha256)
        except ArtifactCacheError:
            return False
        return path.is_file()

    def get_cached_path(self, sha256: str) -> Path | None:
        path = self._blob_path(sha256)
        if not path.is_file():
            return None
        try:
            os.utime(path, None)
        except OSError:
            pass
        return path

    def put_verified(self, sha256: str, data: bytes) -> Path:
        self._validate_sha(sha256)
        if len(data) == 0 or len(data) > self._max_artifact_bytes:
            raise ArtifactCacheError(
                f"artifact size {len(data)} outside 1..{self._max_artifact_bytes}"
            )
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha256:
            raise ArtifactCacheError(f"sha256 mismatch: expected {sha256}, got {actual}")
        target = self._blob_path(sha256)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{sha256[:12]}-", suffix=".tmp", dir=self._dir)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise ArtifactCacheError(f"failed writing cache blob {sha256}: {exc}") from exc
        self._evict_lru(protect=sha256)
        return target

    def _evict_lru(self, *, protect: str) -> None:
        with self._meta_lock:
            entries: list[tuple[float, int, Path]] = []
            total = 0
            for path in self._dir.glob("*.bin"):
                if not path.is_file() or not SHA256_HEX_RE.match(path.stem):
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, path))
            if total <= self._max_bytes:
                return
            entries.sort(key=lambda item: item[0])
            for _mtime, size, path in entries:
                if total <= self._max_bytes:
                    break
                if path.stem == protect:
                    continue
                try:
                    path.unlink()
                    total -= size
                except OSError:
                    continue

    def _fetch_upstream(self, url_or_path: str) -> bytes:
        if self._upstream_fetcher is not None:
            return self._upstream_fetcher(url_or_path)
        if url_or_path.startswith(("http://", "https://")):
            target_url = url_or_path
        elif self._upstream_base_url:
            target_url = f"{self._upstream_base_url}{url_or_path}"
        else:
            raise ArtifactCacheError("no upstream configured for cache miss")
        parsed = urllib.parse.urlsplit(target_url)
        if parsed.scheme not in ("http", "https"):
            raise ArtifactCacheError(f"unsupported upstream scheme: {parsed.scheme!r}")
        handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
        if parsed.scheme == "https" and self._ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=self._ssl_context))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(target_url, timeout=self._timeout_s) as resp:
                buf = bytearray()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > self._max_artifact_bytes:
                        raise ArtifactCacheError("upstream artifact exceeded max_artifact_bytes")
                return bytes(buf)
        except (urllib.error.URLError, OSError) as exc:
            raise ArtifactCacheError(f"upstream fetch failed: {type(exc).__name__}") from exc

    def resolve_or_pull(self, sha256: str, upstream_path_or_url: str) -> Path:
        """Return cached file path for `sha256`, pulling once from upstream on cache miss."""
        self._validate_sha(sha256)
        existing = self.get_cached_path(sha256)
        if existing is not None:
            with self._meta_lock:
                self.cache_hits += 1
            return existing

        with self._lock_for(sha256):
            existing = self.get_cached_path(sha256)
            if existing is not None:
                with self._meta_lock:
                    self.cache_hits += 1
                return existing
            if not self.upstream_online:
                raise ArtifactCacheError("gateway offline and artifact is not cached locally")
            data = self._fetch_upstream(upstream_path_or_url)
            path = self.put_verified(sha256, data)
            with self._meta_lock:
                self.upstream_fetches += 1
                self.cache_hits += 1
            return path

    def read_bytes(self, sha256: str, *, offset: int = 0, length: int | None = None) -> bytes:
        path = self.get_cached_path(sha256)
        if path is None:
            raise ArtifactCacheError(f"artifact {sha256} is not cached")
        with path.open("rb") as handle:
            if offset > 0:
                handle.seek(offset)
            return handle.read() if length is None else handle.read(length)
