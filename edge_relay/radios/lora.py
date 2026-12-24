"""Sub-GHz LoRa (`SX1262` / LoRaWAN-compatible) non-IP radio proxy adapter (`V3-3`)."""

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

# LoRa compact header: magic("FF"), kind(u8), seq(u16) = 5 bytes.
_LORA_HDR = struct.Struct(">2sBH")
_LORA_MAGIC = b"FF"
DEFAULT_LORA_MTU_BYTES = 128


class LoraTransceiverBackend(Protocol):
    """SX1262 / concentrator transceiver backend contract with duty-cycle airtime tracking."""

    async def transmit(self, device_id: str, packet: bytes) -> float:
        """Transmit `packet` and return estimated time-on-air in milliseconds."""
        ...

    async def drain_rx(self) -> list[tuple[str, bytes, int | None]]: ...

    async def close(self) -> None: ...


@dataclass
class SimulatedLoraBackend:
    """Deterministic in-process LoRa transceiver enforcing packet MTU and airtime accounting."""

    max_packet_bytes: int = DEFAULT_LORA_MTU_BYTES
    tx_packets: list[tuple[str, bytes]] = field(default_factory=list)
    rx_packets: deque[tuple[str, bytes, int | None]] = field(default_factory=deque)
    total_airtime_ms: float = 0.0
    fail_with: Exception | None = None
    closed: bool = False

    async def transmit(self, device_id: str, packet: bytes) -> float:
        if self.closed:
            raise OSError("LoRa transceiver closed")
        if self.fail_with is not None:
            raise self.fail_with
        if len(packet) > self.max_packet_bytes:
            raise ValueError(f"LoRa packet {len(packet)} B exceeds MTU {self.max_packet_bytes} B")
        self.tx_packets.append((device_id, packet))
        # Approximate SF7/125 kHz time-on-air (~0.6 ms/byte + 20 ms preamble).
        toa_ms = 20.0 + 0.6 * len(packet)
        self.total_airtime_ms += toa_ms
        return toa_ms

    async def drain_rx(self) -> list[tuple[str, bytes, int | None]]:
        if self.fail_with is not None:
            raise self.fail_with
        out: list[tuple[str, bytes, int | None]] = []
        while self.rx_packets:
            out.append(self.rx_packets.popleft())
        return out

    async def close(self) -> None:
        self.closed = True

    def inject_inbound(
        self, device_id: str, kind: RadioFrameKind, seq: int, payload: bytes, rssi_dbm: int = -94
    ) -> None:
        wire = _LORA_HDR.pack(_LORA_MAGIC, int(kind), seq & 0xFFFF) + payload
        self.rx_packets.append((device_id, wire, rssi_dbm))


class LoraRadioAdapter:
    """`RadioProxyPort` adapter framing Fleetforge envelopes over duty-cycle-aware LoRa packets."""

    def __init__(
        self,
        backend: LoraTransceiverBackend,
        *,
        max_packet_bytes: int = DEFAULT_LORA_MTU_BYTES,
        max_duty_airtime_ms: float = 36_000.0,
    ) -> None:
        if max_packet_bytes < 51 or max_packet_bytes > 222:
            raise ValueError(f"LoRa packet MTU {max_packet_bytes} outside 51..222")
        self._backend = backend
        self._max_duty_airtime_ms = max_duty_airtime_ms
        self.airtime_used_ms = 0.0
        self._caps = RadioCapabilities(
            link_type="lora",
            max_payload_bytes=max_packet_bytes - _LORA_HDR.size,
            max_in_flight_chunks=1,
            supports_notifications=False,
            supports_delta=True,
        )

    @property
    def link_type(self) -> RadioLinkType:
        return "lora"

    @property
    def capabilities(self) -> RadioCapabilities:
        return self._caps

    async def send_frame(self, device_id: str, frame: RadioEnvelope) -> None:
        clean_id = validate_device_id(device_id)
        if len(frame.payload) > self._caps.max_payload_bytes:
            raise RadioTransportError(
                f"LoRa frame {len(frame.payload)} B exceeds {self._caps.max_payload_bytes} B"
            )
        if self.airtime_used_ms >= self._max_duty_airtime_ms:
            raise RadioTransportError("LoRa duty-cycle airtime budget exhausted")
        wire = _LORA_HDR.pack(_LORA_MAGIC, int(frame.kind), frame.seq & 0xFFFF) + frame.payload
        try:
            toa_ms = await self._backend.transmit(clean_id, wire)
        except (OSError, ValueError, RuntimeError) as exc:
            raise RadioTransportError(f"LoRa TX failed for {clean_id}: {exc}") from exc
        self.airtime_used_ms += toa_ms

    async def poll_inbound(self) -> list[RadioEnvelope]:
        try:
            items = await self._backend.drain_rx()
        except (OSError, RuntimeError) as exc:
            raise RadioTransportError(f"LoRa RX poll failed: {exc}") from exc
        envelopes: list[RadioEnvelope] = []
        for dev_id, raw, rssi in items:
            if len(raw) < _LORA_HDR.size:
                raise RadioTransportError("LoRa packet shorter than header")
            magic, raw_kind, seq = _LORA_HDR.unpack(raw[: _LORA_HDR.size])
            if magic != _LORA_MAGIC:
                raise RadioTransportError(f"invalid LoRa magic {magic!r}")
            try:
                kind = RadioFrameKind(raw_kind)
            except ValueError as exc:
                raise RadioTransportError(f"unknown LoRa frame kind 0x{raw_kind:02x}") from exc
            envelopes.append(
                RadioEnvelope(
                    device_id=dev_id,
                    kind=kind,
                    seq=seq,
                    payload=raw[_LORA_HDR.size :],
                    rssi_dbm=rssi,
                )
            )
        return envelopes

    async def close(self) -> None:
        await self._backend.close()
