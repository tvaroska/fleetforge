"""BLE GATT non-IP radio proxy adapter (`V3-3`)."""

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

# Fleetforge BLE GATT OTA proxy service & characteristics.
BLE_SERVICE_UUID = "46460001-6f74-6170-726f-787900000001"
BLE_CHAR_TX_UUID = "46460002-6f74-6170-726f-787900000001"
BLE_CHAR_RX_UUID = "46460003-6f74-6170-726f-787900000001"

_BLE_HDR = struct.Struct(">BH")
DEFAULT_BLE_ATT_MTU = 247


class BleGattBackend(Protocol):
    """Hardware/OS BLE GATT backend contract (e.g. BlueZ/Bleak or simulated peripheral)."""

    async def write_gatt_char(self, device_id: str, char_uuid: str, data: bytes) -> None: ...

    async def drain_notifications(self) -> list[tuple[str, str, bytes, int | None]]: ...

    async def close(self) -> None: ...


@dataclass
class SimulatedBleGattBackend:
    """Deterministic in-process BLE GATT backend enforcing ATT MTU and write/notify queues."""

    att_mtu: int = DEFAULT_BLE_ATT_MTU
    writes: list[tuple[str, str, bytes]] = field(default_factory=list)
    notifications: deque[tuple[str, str, bytes, int | None]] = field(default_factory=deque)
    fail_with: Exception | None = None
    closed: bool = False

    async def write_gatt_char(self, device_id: str, char_uuid: str, data: bytes) -> None:
        if self.closed:
            raise OSError("BLE GATT backend closed")
        if self.fail_with is not None:
            raise self.fail_with
        max_att_val = self.att_mtu - 3
        if len(data) > max_att_val:
            raise ValueError(f"GATT write {len(data)} B exceeds ATT MTU-3 ({max_att_val} B)")
        self.writes.append((device_id, char_uuid, data))

    async def drain_notifications(self) -> list[tuple[str, str, bytes, int | None]]:
        if self.fail_with is not None:
            raise self.fail_with
        out: list[tuple[str, str, bytes, int | None]] = []
        while self.notifications:
            out.append(self.notifications.popleft())
        return out

    async def close(self) -> None:
        self.closed = True

    def inject_inbound(
        self, device_id: str, kind: RadioFrameKind, seq: int, payload: bytes, rssi_dbm: int = -62
    ) -> None:
        raw = _BLE_HDR.pack(int(kind), seq & 0xFFFF) + payload
        self.notifications.append((device_id, BLE_CHAR_RX_UUID, raw, rssi_dbm))


class BleGattRadioAdapter:
    """`RadioProxyPort` adapter framing Fleetforge envelopes over BLE GATT TX/RX characteristics."""

    def __init__(self, backend: BleGattBackend, *, att_mtu: int = DEFAULT_BLE_ATT_MTU) -> None:
        if att_mtu < 48 or att_mtu > 517:
            raise ValueError(f"BLE ATT MTU {att_mtu} outside 48..517")
        self._backend = backend
        self._att_mtu = att_mtu
        # ATT payload = MTU - 3; subtract our 3-byte frame header for application payload ceiling.
        self._caps = RadioCapabilities(
            link_type="ble",
            max_payload_bytes=(att_mtu - 3) - _BLE_HDR.size,
            max_in_flight_chunks=1,
            supports_notifications=True,
            supports_delta=True,
        )

    @property
    def link_type(self) -> RadioLinkType:
        return "ble"

    @property
    def capabilities(self) -> RadioCapabilities:
        return self._caps

    async def send_frame(self, device_id: str, frame: RadioEnvelope) -> None:
        clean_id = validate_device_id(device_id)
        if len(frame.payload) > self._caps.max_payload_bytes:
            raise RadioTransportError(
                f"BLE frame {len(frame.payload)} B exceeds {self._caps.max_payload_bytes} B"
            )
        wire = _BLE_HDR.pack(int(frame.kind), frame.seq & 0xFFFF) + frame.payload
        try:
            await self._backend.write_gatt_char(clean_id, BLE_CHAR_TX_UUID, wire)
        except (OSError, ValueError, RuntimeError) as exc:
            raise RadioTransportError(f"BLE GATT write failed for {clean_id}: {exc}") from exc

    async def poll_inbound(self) -> list[RadioEnvelope]:
        try:
            items = await self._backend.drain_notifications()
        except (OSError, RuntimeError) as exc:
            raise RadioTransportError(f"BLE GATT notify poll failed: {exc}") from exc
        envelopes: list[RadioEnvelope] = []
        for dev_id, char_uuid, raw, rssi in items:
            if char_uuid != BLE_CHAR_RX_UUID or len(raw) < _BLE_HDR.size:
                raise RadioTransportError("malformed BLE GATT RX notification")
            raw_kind, seq = _BLE_HDR.unpack(raw[: _BLE_HDR.size])
            try:
                kind = RadioFrameKind(raw_kind)
            except ValueError as exc:
                raise RadioTransportError(f"unknown BLE frame kind 0x{raw_kind:02x}") from exc
            envelopes.append(
                RadioEnvelope(
                    device_id=dev_id,
                    kind=kind,
                    seq=seq,
                    payload=raw[_BLE_HDR.size :],
                    rssi_dbm=rssi,
                )
            )
        return envelopes

    async def close(self) -> None:
        await self._backend.close()
