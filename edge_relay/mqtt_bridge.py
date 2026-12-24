"""Bidirectional child MQTT republisher & upstream HTTP sync for `edge_relay` (`V3-1`).

Connects to two MQTT sessions behind `MqttSessionPort`:
- **Local field broker** (`ff/v1/d/{child_id}/up/#` in, `ff/v1/d/{child_id}/dn/#` out)
- **Upstream Fleetforge broker** (authenticated as `gateway_id`, relying on per-child
  Mosquitto `dynsec` ACLs `gw-<gateway_id>` for `ff/v1/d/{child_id}/up/#` publish and
  `ff/v1/d/{child_id}/dn/#` subscribe/receive).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import aiomqtt

from edge_relay.cache import ArtifactCacheError, DiskArtifactCache
from edge_relay.config import EdgeRelayConfig, validate_device_id
from edge_relay.spool import OfflineSpool

logger = logging.getLogger(__name__)

_UNSET: Any = object()
_TOPIC_RE = re.compile(r"\Aff/v1/d/([0-9a-f]{12})/(up|dn)/([a-z0-9_]+)\Z")
_ARTIFACT_BIN_RE = re.compile(r"\A/v1/artifact/([0-9a-f]{64})/bin\Z")
_RETAINED_UP = frozenset({"announce", "presence", "status", "hb"})


@dataclass(frozen=True, slots=True)
class MqttMessage:
    """Decoded wire message exchanged over `MqttSessionPort`."""

    topic: str
    payload: bytes
    qos: int = 1
    retain: bool = False


class MqttSessionPort(Protocol):
    """Minimal async MQTT Port satisfied by `AiomqttSessionAdapter` and in-memory fakes."""

    async def subscribe(self, topic: str, *, qos: int = 1) -> None: ...

    async def publish(
        self, topic: str, payload: bytes, *, qos: int = 1, retain: bool = False
    ) -> None: ...


class AiomqttSessionAdapter:
    """Thin `MqttSessionPort` adapter wrapping a connected `aiomqtt.Client`."""

    def __init__(self, client: aiomqtt.Client) -> None:
        self._client = client

    async def subscribe(self, topic: str, *, qos: int = 1) -> None:
        await self._client.subscribe(topic, qos=qos)

    async def publish(
        self, topic: str, payload: bytes, *, qos: int = 1, retain: bool = False
    ) -> None:
        await self._client.publish(topic, payload, qos=qos, retain=retain)


DownstreamChildHandler = Callable[[str, str, bytes, bool], Awaitable[bool]]


def rewrite_url_to_relay(raw_url: str, relay_base_url: str) -> tuple[str, str | None, str | None]:
    """Rewrite `/v1/artifact/{sha}/bin?...` origin onto `relay_base_url`.

    Returns `(rewritten_url, sha256_or_none, path_and_query_or_none)`.
    """
    parsed = urllib.parse.urlsplit(raw_url)
    match = _ARTIFACT_BIN_RE.match(parsed.path)
    if match is None:
        return raw_url, None, None
    sha256 = match.group(1)
    pq = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    return f"{relay_base_url.rstrip('/')}{pq}", sha256, pq


class MqttRelayBridge:
    """Bridges flat `ff/v1/d/{child_id}/{up,dn}/*` topics with artifact pre-warm and spooling."""

    def __init__(
        self,
        config: EdgeRelayConfig,
        cache: DiskArtifactCache,
        spool: OfflineSpool,
        *,
        downstream_override: DownstreamChildHandler | None = None,
        http_request_fn: Callable[[str, str, bytes | None, dict[str, str]], tuple[int, bytes]]
        | None = None,
    ) -> None:
        self._config = config
        self._cache = cache
        self._spool = spool
        self._allowed: set[str] = set(config.allowed_child_ids)
        self._downstream_override = downstream_override
        self._http_request_fn = http_request_fn
        self._upstream: MqttSessionPort | None = None
        self._local: MqttSessionPort | None = None
        self.republished_up = 0
        self.republished_dn = 0
        self.spooled_up = 0
        self.rejected_unauthorized = 0

    @property
    def allowed_children(self) -> frozenset[str]:
        return frozenset(self._allowed)

    def add_child(self, child_id: str) -> None:
        clean = validate_device_id(child_id)
        if clean == self._config.gateway_id:
            raise ValueError("gateway cannot attach itself as a child")
        self._allowed.add(clean)

    def attach_sessions(
        self,
        *,
        local: MqttSessionPort | None = _UNSET,
        upstream: MqttSessionPort | None = _UNSET,
    ) -> None:
        if local is not _UNSET:
            self._local = local
        if upstream is not _UNSET:
            self._upstream = upstream
            self._cache.upstream_online = upstream is not None

    async def subscribe_all(self) -> None:
        """Subscribe local broker to child `up/#` and upstream broker to child `dn/#`."""
        for child_id in sorted(self._allowed):
            if self._local is not None:
                await self._local.subscribe(f"ff/v1/d/{child_id}/up/#", qos=1)
            if self._upstream is not None:
                await self._upstream.subscribe(f"ff/v1/d/{child_id}/dn/#", qos=1)

    async def handle_local_up(self, msg: MqttMessage) -> bool:
        """Forward an authorized child's `up/*` message upstream, or spool when offline."""
        match = _TOPIC_RE.match(msg.topic)
        if match is None or match.group(2) != "up":
            self.rejected_unauthorized += 1
            return False
        child_id, _, channel = match.groups()
        if child_id not in self._allowed:
            self.rejected_unauthorized += 1
            logger.warning("dropping unauthorized child up message for %s", child_id)
            return False

        retain = msg.retain or (channel in _RETAINED_UP and bool(msg.payload))
        if self._upstream is not None:
            try:
                await self._upstream.publish(msg.topic, msg.payload, qos=1, retain=retain)
                self.republished_up += 1
                return True
            except (aiomqtt.MqttError, OSError):
                logger.warning(
                    "upstream MQTT publish failed for %s/%s; spooling", child_id, channel
                )
                self._upstream = None
                self._cache.upstream_online = False

        try:
            decoded = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if isinstance(decoded, dict) and self._spool.append(child_id, channel, decoded):
            self.spooled_up += 1
            return True
        return False

    async def handle_upstream_dn(self, msg: MqttMessage) -> bool:
        """Pre-warm stage artifacts locally, rewrite URLs to relay origin, and forward `dn/*`."""
        match = _TOPIC_RE.match(msg.topic)
        if match is None or match.group(2) != "dn":
            self.rejected_unauthorized += 1
            return False
        child_id, _, channel = match.groups()
        if child_id not in self._allowed:
            self.rejected_unauthorized += 1
            logger.warning("dropping unauthorized upstream dn message for %s", child_id)
            return False

        out_payload = msg.payload
        if channel == "cmd" and msg.payload:
            out_payload = await self._prepare_stage_payload(msg.payload)

        retain = channel == "cfg"
        if self._downstream_override is not None:
            handled = await self._downstream_override(child_id, channel, out_payload, retain)
            if handled:
                self.republished_dn += 1
                return True

        if self._local is None:
            return False
        await self._local.publish(msg.topic, out_payload, qos=1, retain=retain)
        self.republished_dn += 1
        return True

    async def _prepare_stage_payload(self, raw: bytes) -> bytes:
        try:
            cmd = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return raw
        if not isinstance(cmd, dict) or cmd.get("type") != "stage":
            return raw
        artifact = cmd.get("artifact")
        if not isinstance(artifact, dict):
            return raw

        changed = False
        url = artifact.get("url")
        if isinstance(url, str):
            new_url, sha, pq = rewrite_url_to_relay(url, self._config.relay_public_base_url)
            if sha and pq:
                await self._prewarm_best_effort(sha, url if url.startswith("http") else pq)
                if new_url != url:
                    artifact["url"] = new_url
                    changed = True

        delta = artifact.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("url"), str):
            durl = str(delta["url"])
            new_durl, dsha, dpq = rewrite_url_to_relay(durl, self._config.relay_public_base_url)
            if dsha and dpq:
                await self._prewarm_best_effort(dsha, durl if durl.startswith("http") else dpq)
                if new_durl != durl:
                    delta["url"] = new_durl
                    changed = True

        if not changed:
            return raw
        return json.dumps(cmd, separators=(",", ":")).encode("utf-8")

    async def _prewarm_best_effort(self, sha256: str, source_url: str) -> None:
        if self._cache.has(sha256) or not self._cache.upstream_online:
            return
        try:
            await asyncio.to_thread(self._cache.resolve_or_pull, sha256, source_url)
        except ArtifactCacheError as exc:
            logger.warning("pre-warm for %s skipped: %s", sha256[:12], exc)

    def _basic_auth_headers(self) -> dict[str, str]:
        raw = f"{self._config.gateway_id}:{self._config.gateway_mqtt_password}".encode()
        encoded = base64.b64encode(raw).decode("ascii")
        return {
            "Authorization": f"Basic {encoded}",
            "Content-Type": "application/json",
        }

    def _http_call(
        self, method: str, path: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self._config.upstream_api_base}{path}"
        encoded_body = json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers = self._basic_auth_headers()
        if self._http_request_fn is not None:
            status_code, resp_bytes = self._http_request_fn(method, url, encoded_body, headers)
            parsed: Any = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
            return status_code, parsed if isinstance(parsed, dict) else {}

        handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
        if url.startswith("https://"):
            ssl_ctx: ssl.SSLContext = self._config.build_ssl_context()
            handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, data=encoded_body, headers=headers, method=method)  # noqa: S310
        try:
            with opener.open(req, timeout=self._config.http_timeout_s) as resp:
                resp_bytes = bytes(resp.read())
                parsed_resp: Any = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
                return int(resp.status), parsed_resp if isinstance(parsed_resp, dict) else {}
        except urllib.error.HTTPError as exc:
            return int(exc.code), {}

    async def register_relay_and_prefetch(self) -> dict[str, Any]:
        """Register cache origin via `PUT /v1/devices/{gw}/relay` and prefetch needed artifacts."""
        status_code, data = await asyncio.to_thread(
            self._http_call,
            "PUT",
            f"/v1/devices/{self._config.gateway_id}/relay",
            {
                "relay_base_url": self._config.relay_public_base_url,
                "cached_artifacts": self._cache.cached_digests(),
            },
        )
        if status_code != 200:
            raise OSError(f"PUT /relay failed with HTTP {status_code}")

        new_children: list[str] = []
        for cid in data.get("child_device_ids") or []:
            if isinstance(cid, str) and cid != self._config.gateway_id:
                clean = validate_device_id(cid)
                if clean not in self._allowed:
                    self._allowed.add(clean)
                    new_children.append(clean)

        for child_id in new_children:
            if self._local is not None:
                await self._local.subscribe(f"ff/v1/d/{child_id}/up/#", qos=1)
            if self._upstream is not None:
                await self._upstream.subscribe(f"ff/v1/d/{child_id}/dn/#", qos=1)

        for item in data.get("needed_artifacts") or []:
            if isinstance(item, dict) and isinstance(item.get("sha256"), str):
                url = str(item.get("url") or "")
                if url:
                    await self._prewarm_best_effort(item["sha256"], url)
        return data

    async def flush_spool(self) -> int:
        """Drain buffered offline child envelopes via `POST /v1/devices/{gw}/relay-sync`."""
        total_flushed = 0
        while self._spool.pending_count() > 0:
            batch_body, consumed = self._spool.peek_sync_batch(
                cached_artifacts=self._cache.cached_digests()
            )
            if consumed == 0:
                break
            status_code, _ = await asyncio.to_thread(
                self._http_call,
                "POST",
                f"/v1/devices/{self._config.gateway_id}/relay-sync",
                batch_body,
            )
            if status_code != 200:
                raise OSError(f"POST /relay-sync failed with HTTP {status_code}")
            self._spool.commit_consumed(consumed)
            total_flushed += consumed
        return total_flushed
