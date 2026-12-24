"""Zigbee ZCL OTA (`0x0019`) & command (`0xFC01`) non-IP radio proxy adapter (`V3-3`)."""

from __future__ import annotations

import struct
from collections import deque
from dataclasses import dataclass, field
from typing import Protocol

from edge_relay.config import validate_device_id
from edge_relay.radios.port import (
    RadioCapabilities,
    RadioEnvelope,
    RadioFrameKind,
    RadioLinkType,
    RadioTransportError,
)

ZIGBEE_OTA_CLUSTER_ID = 0x0019
ZIGBEE_CMD_CLUSTER_ID = 0xFC01
ZIGBEE_MAX_APS_BYTES = 64

# ZCL compact framing: kind(u8), seq(u16) = 3 bytes; leaves 61 bytes for chunk header + data.
_ZCL_HDR = struct.Struct(">BH")


class ZigbeeCoordinatorBackend(Protocol):
    """ZNP/EZSP coordinator backend contract for Zigbee cluster frames."""

    async def send_cluster(self, device_id: str, cluster_id: int, payload: bytes) -> None: ...

    async def drain_indications(self) -> list[tuple[str, int, bytes, int | None]]: ...

    async def close(self) -> None: ...


@dataclass
class SimulatedZigbeeBackend:
    """Deterministic in-process Zigbee coordinator backend enforcing 802.15.4 APS ceilings."""

    max_aps_bytes: int = ZIGBEE_MAX_APS_BYTES
    sent: list[tuple[str, int, bytes]] = field(default_factory=list)
    indications: deque[tuple[str, int, bytes, int | None]] = field(default_factory=deque)
    fail_with: Exception | None = None
    closed: bool = False

    async def send_cluster(self, device_id: str, cluster_id: int, payload: bytes) -> None:
        if self.closed:
            raise OSError("Zigbee coordinator closed")
        if self.fail_with is not None:
            raise self.fail_with
        if len(payload) > self.max_aps_bytes:
            raise ValueError(
                f"Zigbee frame {len(payload)} B exceeds APS limit {self.max_aps_bytes} B"
            )
        self.sent.append((device_id, cluster_id, payload))

    async def drain_indications(self) -> list[tuple[str, int, bytes, int | None]]:
        if self.fail_with is not None:
            raise self.fail_with
        out: list[tuple[str, int, bytes, int | None]] = []
        while self.indications:
            out.append(self.indications.popleft())
        return out

    async def close(self) -> None:
        self.closed = True

    def inject_inbound(
        self, device_id: str, kind: RadioFrameKind, seq: int, payload: bytes, rssi_dbm: int = -71
    ) -> None:
        cluster = (
            ZIGBEE_OTA_CLUSTER_ID
            if kind
            in (RadioFrameKind.STAGE_META, RadioFrameKind.STAGE_CHUNK, RadioFrameKind.STAGE_ACK)
            else ZIGBEE_CMD_CLUSTER_ID
        )
        wire = _ZCL_HDR.pack(int(kind), seq & 0xFFFF) + payload
        self.indications.append((device_id, cluster, wire, rssi_dbm))


class ZigbeeRadioAdapter:
    """`RadioProxyPort` adapter mapping OTA chunks to ZCL `0x0019` and commands to `0xFC01`."""

    def __init__(
        self, backend: ZigbeeCoordinatorBackend, *, max_aps_bytes: int = ZIGBEE_MAX_APS_BYTES
    ) -> None:
        if max_aps_bytes < 32 or max_aps_bytes > 100:
            raise ValueError(f"Zigbee APS limit {max_aps_bytes} outside 32..100")
        self._backend = backend
        self._caps = RadioCapabilities(
            link_type="zigbee",
            max_payload_bytes=max_aps_bytes - _ZCL_HDR.size,
            max_in_flight_chunks=1,
            supports_notifications=True,
            supports_delta=True,
        )

    @property
    def link_type(self) -> RadioLinkType:
        return "zigbee"

    @property
    def capabilities(self) -> RadioCapabilities:
        return self._caps

    async def send_frame(self, device_id: str, frame: RadioEnvelope) -> None:
        clean_id = validate_device_id(device_id)
        if len(frame.payload) > self._caps.max_payload_bytes:
            raise RadioTransportError(
                f"Zigbee frame {len(frame.payload)} B exceeds {self._caps.max_payload_bytes} B"
            )
        cluster = (
            ZIGBEE_OTA_CLUSTER_ID
            if frame.kind in (RadioFrameKind.STAGE_META, RadioFrameKind.STAGE_CHUNK)
            else ZIGBEE_CMD_CLUSTER_ID
        )
        wire = _ZCL_HDR.pack(int(frame.kind), frame.seq & 0xFFFF) + frame.payload
        try:
            await self._backend.send_cluster(clean_id, cluster, wire)
        except (OSError, ValueError, RuntimeError) as exc:
            raise RadioTransportError(f"Zigbee ZCL send failed for {clean_id}: {exc}") from exc

    async def poll_inbound(self) -> list[RadioEnvelope]:
        try:
            items = await self._backend.drain_indications()
        except (OSError, RuntimeError) as exc:
            raise RadioTransportError(f"Zigbee indication poll failed: {exc}") from exc
        envelopes: list[RadioEnvelope] = []
        for dev_id, cluster_id, raw, rssi in items:
            if (
                cluster_id not in (ZIGBEE_OTA_CLUSTER_ID, ZIGBEE_CMD_CLUSTER_ID)
                or len(raw) < _ZCL_HDR.size
            ):
                raise RadioTransportError("malformed Zigbee ZCL indication")
            raw_kind, seq = _ZCL_HDR.unpack(raw[: _ZCL_HDR.size])
            try:
                kind = RadioFrameKind(raw_kind)
            except ValueError as exc:
                raise RadioTransportError(f"unknown Zigbee frame kind 0x{raw_kind:02x}") from exc
            envelopes.append(
                RadioEnvelope(
                    device_id=dev_id,
                    kind=kind,
                    seq=seq,
                    payload=raw[_ZCL_HDR.size :],
                    rssi_dbm=rssi,
                )
            )
        return envelopes

    async def close(self) -> None:
        await self._backend.close()
