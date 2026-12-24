"""In-memory `RadioProxyPort` test double held to exact parity with BLE/Zigbee/LoRa adapters."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from edge_relay.config import validate_device_id
from edge_relay.radios.port import (
    RadioCapabilities,
    RadioEnvelope,
    RadioLinkType,
    RadioTransportError,
)


@dataclass
class InMemoryRadioAdapter:
    """Fast in-memory `RadioProxyPort` double honoring MTU, ordering, and error contracts."""

    _link_type: RadioLinkType = "ble"
    max_payload_bytes: int = 128
    sent: list[tuple[str, RadioEnvelope]] = field(default_factory=list)
    inbound: deque[RadioEnvelope] = field(default_factory=deque)
    fail_with: Exception | None = None
    closed: bool = False

    @property
    def link_type(self) -> RadioLinkType:
        return self._link_type

    @property
    def capabilities(self) -> RadioCapabilities:
        return RadioCapabilities(
            link_type=self._link_type,
            max_payload_bytes=self.max_payload_bytes,
            max_in_flight_chunks=1,
            supports_notifications=True,
            supports_delta=True,
        )

    async def send_frame(self, device_id: str, frame: RadioEnvelope) -> None:
        clean_id = validate_device_id(device_id)
        if self.closed:
            raise RadioTransportError("in-memory radio adapter is closed")
        if self.fail_with is not None:
            raise RadioTransportError(str(self.fail_with)) from self.fail_with
        if len(frame.payload) > self.max_payload_bytes:
            raise RadioTransportError(
                f"frame {len(frame.payload)} B exceeds max_payload_bytes {self.max_payload_bytes}"
            )
        self.sent.append((clean_id, frame))

    async def poll_inbound(self) -> list[RadioEnvelope]:
        if self.fail_with is not None:
            raise RadioTransportError(str(self.fail_with)) from self.fail_with
        out: list[RadioEnvelope] = []
        while self.inbound:
            out.append(self.inbound.popleft())
        return out

    async def close(self) -> None:
        self.closed = True

    def inject_inbound(self, frame: RadioEnvelope) -> None:
        self.inbound.append(frame)
