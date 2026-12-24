"""Protocol translator between any `RadioProxyPort` and Fleetforge's MQTT/HTTPS waist (`V3-3`).

Speaks ONLY `RadioProxyPort` (never branches on concrete BLE/Zigbee/LoRa adapter classes)
and enforces single-slot airtime serialization (`max_parallel=1`), CRC32 chunk retries,
`ffdelta-v1` preference with full-image fallback, and mid-transfer cancellation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import urllib.parse
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from edge_relay.cache import ArtifactCacheError, DiskArtifactCache
from edge_relay.config import validate_device_id
from edge_relay.mqtt_bridge import MqttMessage
from edge_relay.radios.port import (
    RadioChunk,
    RadioEnvelope,
    RadioFrameKind,
    RadioProxyPort,
    RadioTransportError,
    chunk_payload,
    decode_chunk,
    decode_json_payload,
    encode_chunk,
    encode_json_payload,
    reassemble_chunks,
)

logger = logging.getLogger(__name__)

UpPublishFn = Callable[[MqttMessage], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class RadioTransferResult:
    """Outcome of one chunked radio `stage` transfer to a non-IP child node."""

    device_id: str
    cmd_id: str
    used_delta: bool
    bytes_sent: int
    chunks_sent: int
    retransmissions: int
    cancelled: bool = False


class RadioWaistTranslator:
    """Bridges a non-IP `RadioProxyPort` onto Fleetforge's flat `ff/v1/d/{id}/...` waist."""

    def __init__(
        self,
        *,
        gateway_id: str,
        adapter: RadioProxyPort,
        cache: DiskArtifactCache,
        publish_up: UpPublishFn,
        max_chunk_retries: int = 3,
    ) -> None:
        self._gateway_id = validate_device_id(gateway_id, field_name="gateway_id")
        self._adapter = adapter
        self._cache = cache
        self._publish_up = publish_up
        self._max_chunk_retries = max_chunk_retries
        self._seq = 0
        self._airtime_lock = asyncio.Lock()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._pending_stage_acks: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._announce_chunks: dict[tuple[str, int], dict[int, RadioChunk]] = {}

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFF
        return self._seq

    @property
    def adapter(self) -> RadioProxyPort:
        return self._adapter

    async def poll_and_forward_up(self) -> list[MqttMessage]:
        """Poll inbound radio frames and translate them into Fleetforge `up/*` MQTT messages."""
        frames = await self._adapter.poll_inbound()
        emitted: list[MqttMessage] = []
        for frame in frames:
            msg = await self._handle_inbound_frame(frame)
            if msg is not None:
                emitted.append(msg)
        return emitted

    async def _publish_announce(self, dev_id: str, body: dict[str, Any]) -> MqttMessage:
        announce = dict(body)
        announce["proto"] = 1
        announce["device_id"] = dev_id
        announce["link_type"] = self._adapter.link_type
        announce["parent_device_id"] = self._gateway_id
        announce.setdefault("ssid", None)
        announce.setdefault("known_networks", None)
        raw = json.dumps(announce, separators=(",", ":")).encode("utf-8")
        msg = MqttMessage(topic=f"ff/v1/d/{dev_id}/up/announce", payload=raw, retain=True)
        await self._publish_up(msg)
        return msg

    async def _handle_inbound_frame(self, frame: RadioEnvelope) -> MqttMessage | None:
        dev_id = validate_device_id(frame.device_id)

        if frame.kind == RadioFrameKind.ANNOUNCE_CHUNK:
            chunk = decode_chunk(frame.payload)
            key = (dev_id, chunk.transfer_id)
            bucket = self._announce_chunks.setdefault(key, {})
            bucket[chunk.chunk_index] = chunk
            if len(bucket) < chunk.total_chunks:
                return None
            assembled = reassemble_chunks(list(bucket.values()))
            self._announce_chunks.pop(key, None)
            return await self._publish_announce(dev_id, decode_json_payload(assembled))

        body = decode_json_payload(frame.payload)

        if frame.kind == RadioFrameKind.STAGE_ACK:
            tid = int(body.get("transfer_id", 0))
            self._pending_stage_acks.setdefault((dev_id, tid), []).append(body)
            return None

        if frame.kind == RadioFrameKind.ANNOUNCE:
            return await self._publish_announce(dev_id, body)

        if frame.kind == RadioFrameKind.STATUS:
            raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
            msg = MqttMessage(topic=f"ff/v1/d/{dev_id}/up/status", payload=raw, retain=True)
            await self._publish_up(msg)
            return msg

        if frame.kind == RadioFrameKind.ACK:
            raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
            msg = MqttMessage(topic=f"ff/v1/d/{dev_id}/up/ack", payload=raw, retain=False)
            await self._publish_up(msg)
            return msg

        raise RadioTransportError(f"unexpected inbound radio frame kind: {frame.kind!r}")

    async def send_command(self, device_id: str, cmd: dict[str, Any]) -> None:
        """Translate a non-`stage` `dn/cmd` (`apply`/`cancel`/`rollback`/`reboot`) to a radio frame."""
        dev_id = validate_device_id(device_id)
        cmd_type = str(cmd.get("type") or "")
        if cmd_type == "cancel":
            target_cmd_id = str(cmd.get("cmd_id") or "")
            ev = self._cancel_events.get(target_cmd_id)
            if ev is not None:
                ev.set()

        compact_cmd = {
            "id": str(cmd.get("id") or ""),
            "type": cmd_type,
            **({"cmd_id": str(cmd["cmd_id"])} if cmd.get("cmd_id") else {}),
        }
        cmd_bytes = encode_json_payload(compact_cmd)
        cmd_tid = zlib.crc32(f"cmd:{compact_cmd['id']}:{cmd_type}".encode()) & 0xFFFFFFFF
        cmd_chunks = chunk_payload(
            cmd_bytes,
            transfer_id=cmd_tid,
            max_chunk_data_bytes=self._adapter.capabilities.max_chunk_data_bytes,
        )
        for ch in cmd_chunks:
            await self._adapter.send_frame(
                dev_id,
                RadioEnvelope(
                    device_id=dev_id,
                    kind=RadioFrameKind.CMD,
                    seq=self._next_seq(),
                    payload=encode_chunk(ch),
                ),
            )

    async def stage_artifact(
        self,
        device_id: str,
        stage_cmd: dict[str, Any],
        *,
        prefer_delta: bool = True,
    ) -> RadioTransferResult:
        """Fetch artifact (preferring `ffdelta-v1` delta) and stream CRC32 chunks over the radio."""
        dev_id = validate_device_id(device_id)
        cmd_id = str(stage_cmd.get("id") or "")
        artifact = stage_cmd.get("artifact")
        if not cmd_id or not isinstance(artifact, dict):
            raise RadioTransportError("stage command missing id or artifact")

        cancel_ev = asyncio.Event()
        self._cancel_events[cmd_id] = cancel_ev
        try:
            async with self._airtime_lock:
                return await self._stage_locked(
                    dev_id, cmd_id, stage_cmd, artifact, cancel_ev, prefer_delta=prefer_delta
                )
        finally:
            self._cancel_events.pop(cmd_id, None)

    def _pull_blob(self, sha256: str, url: str) -> bytes:
        parsed = urllib.parse.urlsplit(url)
        pq = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        # Prefer relative `/v1/artifact/...` when the cache has an upstream configured so a
        # URL rewritten onto `relay_public_base_url` never loops back onto our own HTTP server
        # while holding `_lock_for(sha256)`.
        source = pq if (self._cache.has_upstream and pq.startswith("/v1/artifact/")) else url
        path = self._cache.resolve_or_pull(sha256, source)
        blob = path.read_bytes()
        if hashlib.sha256(blob).hexdigest() != sha256:
            raise ArtifactCacheError("cached blob digest mismatch")
        return blob

    async def _stage_locked(
        self,
        dev_id: str,
        cmd_id: str,
        stage_cmd: dict[str, Any],
        artifact: dict[str, Any],
        cancel_ev: asyncio.Event,
        *,
        prefer_delta: bool,
    ) -> RadioTransferResult:
        delta = artifact.get("delta")
        use_delta = (
            prefer_delta
            and self._adapter.capabilities.supports_delta
            and isinstance(delta, dict)
            and delta.get("format") == "ffdelta-v1"
            and isinstance(delta.get("patch_sha256"), str)
            and isinstance(delta.get("url"), str)
        )

        blob: bytes | None = None
        if use_delta and isinstance(delta, dict):
            try:
                blob = await asyncio.to_thread(
                    self._pull_blob, str(delta["patch_sha256"]), str(delta["url"])
                )
            except ArtifactCacheError:
                use_delta = False

        if blob is None:
            full_sha = str(artifact.get("sha256") or "")
            full_url = str(artifact.get("url") or "")
            try:
                blob = await asyncio.to_thread(self._pull_blob, full_sha, full_url)
            except ArtifactCacheError as exc:
                raise RadioTransportError(f"cannot load stage artifact {full_sha}: {exc}") from exc
            use_delta = False

        result = await self._transmit_blob(
            dev_id, cmd_id, stage_cmd, artifact, blob, use_delta=use_delta, cancel_ev=cancel_ev
        )
        # If child refused the delta via STAGE_ACK fallback=True (e.g. active slot mismatch),
        # retry automatically with the full artifact blob per spec failure-fallback rule.
        if result is None and use_delta:
            full_sha = str(artifact.get("sha256") or "")
            full_url = str(artifact.get("url") or "")
            try:
                full_blob = await asyncio.to_thread(self._pull_blob, full_sha, full_url)
            except ArtifactCacheError as exc:
                raise RadioTransportError(
                    f"cannot load fallback full artifact {full_sha}: {exc}"
                ) from exc
            fallback_res = await self._transmit_blob(
                dev_id, cmd_id, stage_cmd, artifact, full_blob, use_delta=False, cancel_ev=cancel_ev
            )
            if fallback_res is None:
                raise RadioTransportError("child refused full-image fallback stage")
            return fallback_res
        if result is None:
            raise RadioTransportError("child refused stage metadata")
        return result

    async def _transmit_blob(
        self,
        dev_id: str,
        cmd_id: str,
        stage_cmd: dict[str, Any],
        artifact: dict[str, Any],
        blob: bytes,
        *,
        use_delta: bool,
        cancel_ev: asyncio.Event,
    ) -> RadioTransferResult | None:
        transfer_id = zlib.crc32(f"{cmd_id}:{int(use_delta)}".encode()) & 0xFFFFFFFF
        max_data = self._adapter.capabilities.max_chunk_data_bytes
        chunks = chunk_payload(blob, transfer_id=transfer_id, max_chunk_data_bytes=max_data)
        delta = (
            artifact.get("delta") if use_delta and isinstance(artifact.get("delta"), dict) else None
        )

        meta_obj: dict[str, Any] = {
            "id": cmd_id,
            "tid": transfer_id,
            "sha": str(artifact.get("sha256") or ""),
            "sz": len(blob),
            "n": len(chunks),
            "fmt": "ffdelta-v1" if use_delta else "full",
            "apply": str(stage_cmd.get("apply") or "auto"),
            "tmo": int(stage_cmd.get("confirm_timeout_s") or 300),
        }
        if artifact.get("sig"):
            meta_obj["sig"] = str(artifact["sig"])
        if delta is not None:
            meta_obj["from"] = str(delta.get("from_sha256") or "")
            meta_obj["psha"] = str(delta.get("patch_sha256") or "")

        meta_chunks = chunk_payload(
            encode_json_payload(meta_obj),
            transfer_id=transfer_id,
            max_chunk_data_bytes=max_data,
        )
        for mch in meta_chunks:
            await self._adapter.send_frame(
                dev_id,
                RadioEnvelope(
                    device_id=dev_id,
                    kind=RadioFrameKind.STAGE_META,
                    seq=self._next_seq(),
                    payload=encode_chunk(mch),
                ),
            )
        await self.poll_and_forward_up()
        acks = self._pending_stage_acks.pop((dev_id, transfer_id), [])
        if any(bool(a.get("fallback")) for a in acks):
            return None

        retransmissions = 0
        chunks_sent = 0
        bytes_sent = 0
        idx = 0
        while idx < len(chunks):
            if cancel_ev.is_set():
                return RadioTransferResult(
                    device_id=dev_id,
                    cmd_id=cmd_id,
                    used_delta=use_delta,
                    bytes_sent=bytes_sent,
                    chunks_sent=chunks_sent,
                    retransmissions=retransmissions,
                    cancelled=True,
                )
            ch = chunks[idx]
            encoded = encode_chunk(ch)
            attempts = 0
            while True:
                await self._adapter.send_frame(
                    dev_id,
                    RadioEnvelope(
                        device_id=dev_id,
                        kind=RadioFrameKind.STAGE_CHUNK,
                        seq=self._next_seq(),
                        payload=encoded,
                    ),
                )
                chunks_sent += 1
                bytes_sent += len(ch.data)
                await self.poll_and_forward_up()
                chunk_acks = self._pending_stage_acks.pop((dev_id, transfer_id), [])
                if any(bool(a.get("fallback")) for a in chunk_acks):
                    return None
                nack = next((a for a in chunk_acks if a.get("nack") is True), None)
                if nack is None:
                    break
                attempts += 1
                retransmissions += 1
                if attempts > self._max_chunk_retries:
                    raise RadioTransportError(
                        f"chunk {idx} exceeded max retries ({self._max_chunk_retries}) on {dev_id}"
                    )
            idx += 1
            await asyncio.sleep(0)

        return RadioTransferResult(
            device_id=dev_id,
            cmd_id=cmd_id,
            used_delta=use_delta,
            bytes_sent=bytes_sent,
            chunks_sent=chunks_sent,
            retransmissions=retransmissions,
            cancelled=False,
        )
