"""Ports and wire-framing contracts for non-IP radio proxy adapters (`V3-3`)."""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Literal, Protocol

RadioLinkType = Literal["ble", "zigbee", "lora"]

# Binary chunk envelope: transfer_id(u32), chunk_index(u16), total_chunks(u16),
# byte_offset(u32), data_len(u16), crc32(u32) = 18 bytes.
CHUNK_HEADER_STRUCT = struct.Struct(">IHHIIH")
CHUNK_HEADER_BYTES = CHUNK_HEADER_STRUCT.size


class RadioFrameKind(IntEnum):
    """Compact frame discriminators carried across BLE GATT, Zigbee ZCL, and LoRa."""

    ANNOUNCE = 0x01
    STAGE_META = 0x02
    STAGE_CHUNK = 0x03
    STAGE_ACK = 0x04
    STATUS = 0x05
    CMD = 0x06
    ACK = 0x07
    ANNOUNCE_CHUNK = 0x08


class RadioTransportError(RuntimeError):
    """Raised when a radio backend fails to transmit, receive, or violates MTU/CRC contracts."""


@dataclass(frozen=True, slots=True)
class RadioCapabilities:
    """Link-layer framing limits advertised by a `RadioProxyPort` adapter."""

    link_type: RadioLinkType
    max_payload_bytes: int
    max_in_flight_chunks: int = 1
    supports_notifications: bool = True
    supports_delta: bool = True

    def __post_init__(self) -> None:
        if self.max_payload_bytes <= CHUNK_HEADER_BYTES:
            raise ValueError(
                f"max_payload_bytes ({self.max_payload_bytes}) must exceed {CHUNK_HEADER_BYTES}"
            )
        if self.max_in_flight_chunks < 1:
            raise ValueError("max_in_flight_chunks must be >= 1")

    @property
    def max_chunk_data_bytes(self) -> int:
        return self.max_payload_bytes - CHUNK_HEADER_BYTES


@dataclass(frozen=True, slots=True)
class RadioEnvelope:
    """One framed message exchanged between `RadioWaistTranslator` and a non-IP child node."""

    device_id: str
    kind: RadioFrameKind
    seq: int
    payload: bytes
    rssi_dbm: int | None = None


@dataclass(frozen=True, slots=True)
class RadioChunk:
    """One CRC32-protected binary chunk of a staged `ffdelta-v1` patch or full image."""

    transfer_id: int
    chunk_index: int
    total_chunks: int
    offset: int
    data: bytes
    crc32: int


def encode_chunk(chunk: RadioChunk) -> bytes:
    """Encode `RadioChunk` into a compact big-endian binary payload with IEEE CRC32."""
    if not 0 <= chunk.chunk_index < chunk.total_chunks:
        raise ValueError("chunk_index out of range")
    if len(chunk.data) > 0xFFFF:
        raise ValueError("chunk data exceeds uint16 length ceiling")
    actual_crc = zlib.crc32(chunk.data) & 0xFFFFFFFF
    if actual_crc != chunk.crc32:
        raise ValueError("chunk crc32 disagrees with data")
    header = CHUNK_HEADER_STRUCT.pack(
        chunk.transfer_id & 0xFFFFFFFF,
        chunk.chunk_index,
        chunk.total_chunks,
        chunk.offset & 0xFFFFFFFF,
        actual_crc,
        len(chunk.data),
    )
    return header + chunk.data


def decode_chunk(raw: bytes) -> RadioChunk:
    """Decode and CRC32-verify one binary `STAGE_CHUNK` frame payload."""
    if len(raw) < CHUNK_HEADER_BYTES:
        raise RadioTransportError("chunk shorter than header")
    transfer_id, chunk_index, total_chunks, offset, crc32_val, data_len = (
        CHUNK_HEADER_STRUCT.unpack(raw[:CHUNK_HEADER_BYTES])
    )
    if total_chunks == 0 or chunk_index >= total_chunks:
        raise RadioTransportError("invalid chunk index or total_chunks")
    data = raw[CHUNK_HEADER_BYTES:]
    if len(data) != data_len:
        raise RadioTransportError(f"chunk length mismatch: {len(data)} != {data_len}")
    actual_crc = zlib.crc32(data) & 0xFFFFFFFF
    if actual_crc != crc32_val:
        raise RadioTransportError("chunk CRC32 mismatch")
    return RadioChunk(
        transfer_id=transfer_id,
        chunk_index=chunk_index,
        total_chunks=total_chunks,
        offset=offset,
        data=data,
        crc32=crc32_val,
    )


def chunk_payload(blob: bytes, *, transfer_id: int, max_chunk_data_bytes: int) -> list[RadioChunk]:
    """Slice `blob` into CRC32-protected `RadioChunk`s bounded by `max_chunk_data_bytes`."""
    if not blob:
        raise ValueError("cannot chunk an empty artifact blob")
    if max_chunk_data_bytes <= 0:
        raise ValueError("max_chunk_data_bytes must be positive")
    total_chunks = (len(blob) + max_chunk_data_bytes - 1) // max_chunk_data_bytes
    if total_chunks > 0xFFFF:
        raise ValueError(f"blob requires {total_chunks} chunks, exceeding uint16 ceiling")
    chunks: list[RadioChunk] = []
    for idx in range(total_chunks):
        start = idx * max_chunk_data_bytes
        piece = blob[start : start + max_chunk_data_bytes]
        chunks.append(
            RadioChunk(
                transfer_id=transfer_id & 0xFFFFFFFF,
                chunk_index=idx,
                total_chunks=total_chunks,
                offset=start,
                data=piece,
                crc32=zlib.crc32(piece) & 0xFFFFFFFF,
            )
        )
    return chunks


def reassemble_chunks(chunks: list[RadioChunk]) -> bytes:
    """Reassemble deduplicated `RadioChunk`s into contiguous bytes after validating offsets."""
    if not chunks:
        raise RadioTransportError("no chunks to reassemble")
    transfer_id = chunks[0].transfer_id
    total = chunks[0].total_chunks
    by_idx: dict[int, RadioChunk] = {}
    for ch in chunks:
        if ch.transfer_id != transfer_id or ch.total_chunks != total:
            raise RadioTransportError("mismatched transfer_id or total_chunks")
        if ch.chunk_index in by_idx and by_idx[ch.chunk_index].data != ch.data:
            raise RadioTransportError(f"conflicting duplicate chunk {ch.chunk_index}")
        by_idx[ch.chunk_index] = ch
    if len(by_idx) != total:
        missing = sorted(set(range(total)) - set(by_idx))
        raise RadioTransportError(f"missing chunks: {missing[:5]}")
    out = bytearray()
    for idx in range(total):
        ch = by_idx[idx]
        if ch.offset != len(out):
            raise RadioTransportError(f"non-contiguous chunk offset {ch.offset} != {len(out)}")
        out.extend(ch.data)
    return bytes(out)


def encode_json_payload(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def decode_json_payload(raw: bytes) -> dict[str, Any]:
    try:
        parsed: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RadioTransportError(f"malformed radio JSON frame: {type(exc).__name__}") from exc
    if not isinstance(parsed, dict):
        raise RadioTransportError("radio JSON frame must decode to an object")
    return parsed


class RadioProxyPort(Protocol):
    """Transport-agnostic Port implemented by BLE GATT, Zigbee, LoRa, and test adapters."""

    @property
    def link_type(self) -> RadioLinkType: ...

    @property
    def capabilities(self) -> RadioCapabilities: ...

    async def send_frame(self, device_id: str, frame: RadioEnvelope) -> None:
        """Deliver one framed message to `device_id`, respecting `capabilities.max_payload_bytes`."""
        ...

    async def poll_inbound(self) -> list[RadioEnvelope]:
        """Drain available inbound frames (`ANNOUNCE`, `STATUS`, `ACK`, `STAGE_ACK`) from nodes."""
        ...

    async def close(self) -> None:
        """Release underlying radio hardware or transport handles cleanly."""
        ...
