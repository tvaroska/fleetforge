"""Parameterized `@pytest.mark.port` conformance suite for non-IP radio proxies (`V3-3`).

Holds `InMemoryRadioAdapter`, `BleGattRadioAdapter`, `ZigbeeRadioAdapter`, and
`LoraRadioAdapter` to the exact same `RadioProxyPort` + `RadioWaistTranslator` contracts:
- `announce` (`ANNOUNCE` & chunked `ANNOUNCE_CHUNK`) -> `proto: 1` `up/announce` with exact
  `link_type` and `parent_device_id`
- Chunked `ffdelta-v1` `stage` strictly obeying each radio's MTU on EVERY frame, surviving
  injected CRC32 corruption / NACK retransmissions, reconstructing target bytes + SHA-256 +
  ECDSA P-256 verification, and automatically falling back to full image when child refuses delta
- Non-`stage` `cmd` (`apply`, `cancel`, `rollback`, `reboot`) + `up/ack` + mid-transfer `cancel`
- Backend transport failures mapped to `RadioTransportError` and zero `isinstance` adapter branches
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from edge_relay.cache import DiskArtifactCache
from edge_relay.mqtt_bridge import MqttMessage
from edge_relay.radios import (
    BleGattRadioAdapter,
    InMemoryRadioAdapter,
    LoraRadioAdapter,
    RadioEnvelope,
    RadioFrameKind,
    RadioProxyPort,
    RadioTransportError,
    RadioWaistTranslator,
    SimulatedBleGattBackend,
    SimulatedLoraBackend,
    SimulatedZigbeeBackend,
    ZigbeeRadioAdapter,
    chunk_payload,
    decode_chunk,
    encode_chunk,
    reassemble_chunks,
)
from edge_relay.radios.port import encode_json_payload

from fleetforge.delta_ota import apply_delta_patch, create_delta_patch
from fleetforge.ingestor.protocol import AnnouncePayload, decode
from fleetforge.signing import generate_keypair, sign_digest, verify_digest

pytestmark = pytest.mark.port

GATEWAY_ID = "a4cf12b30001"
CHILD_ID = "a4cf12b30901"

_PRIV, _PUB = generate_keypair()


@dataclass
class _RadioHarness:
    adapter: RadioProxyPort
    inject_inbound: Callable[[str, RadioFrameKind, int, bytes], None]
    set_failure: Callable[[Exception | None], None]
    sent_envelopes: Callable[[], list[RadioEnvelope]]
    on_frame_sent: Callable[[Callable[[RadioEnvelope], None] | None], None]


def _unwrap_ble(writes: list[tuple[str, str, bytes]]) -> list[RadioEnvelope]:
    hdr = struct.Struct(">BH")
    out: list[RadioEnvelope] = []
    for dev_id, _uuid, raw in writes:
        kind_raw, seq = hdr.unpack(raw[: hdr.size])
        out.append(
            RadioEnvelope(
                device_id=dev_id,
                kind=RadioFrameKind(kind_raw),
                seq=seq,
                payload=raw[hdr.size :],
            )
        )
    return out


def _unwrap_zigbee(sent: list[tuple[str, int, bytes]]) -> list[RadioEnvelope]:
    hdr = struct.Struct(">BH")
    out: list[RadioEnvelope] = []
    for dev_id, _cluster, raw in sent:
        kind_raw, seq = hdr.unpack(raw[: hdr.size])
        out.append(
            RadioEnvelope(
                device_id=dev_id,
                kind=RadioFrameKind(kind_raw),
                seq=seq,
                payload=raw[hdr.size :],
            )
        )
    return out


def _unwrap_lora(packets: list[tuple[str, bytes]]) -> list[RadioEnvelope]:
    hdr = struct.Struct(">2sBH")
    out: list[RadioEnvelope] = []
    for dev_id, raw in packets:
        _magic, kind_raw, seq = hdr.unpack(raw[: hdr.size])
        out.append(
            RadioEnvelope(
                device_id=dev_id,
                kind=RadioFrameKind(kind_raw),
                seq=seq,
                payload=raw[hdr.size :],
            )
        )
    return out


class _HookedProxyAdapter:
    """Thin decorator forwarding `RadioProxyPort` calls while firing a test hook after send."""

    def __init__(self, inner: RadioProxyPort) -> None:
        self._inner = inner
        self.hook: Callable[[RadioEnvelope], None] | None = None

    @property
    def link_type(self) -> Any:
        return self._inner.link_type

    @property
    def capabilities(self) -> Any:
        return self._inner.capabilities

    async def send_frame(self, device_id: str, frame: RadioEnvelope) -> None:
        await self._inner.send_frame(device_id, frame)
        if self.hook is not None:
            self.hook(frame)

    async def poll_inbound(self) -> list[RadioEnvelope]:
        return await self._inner.poll_inbound()

    async def close(self) -> None:
        await self._inner.close()


@pytest.fixture(params=["fake", "ble", "zigbee", "lora"])
def radio_harness(request: pytest.FixtureRequest) -> _RadioHarness:
    kind = str(request.param)
    if kind == "fake":
        inner = InMemoryRadioAdapter(_link_type="ble", max_payload_bytes=96)
        hooked = _HookedProxyAdapter(inner)
        return _RadioHarness(
            adapter=hooked,
            inject_inbound=lambda d, k, s, p: inner.inject_inbound(
                RadioEnvelope(device_id=d, kind=k, seq=s, payload=p)
            ),
            set_failure=lambda exc: setattr(inner, "fail_with", exc),
            sent_envelopes=lambda: [env for _, env in inner.sent],
            on_frame_sent=lambda fn: setattr(hooked, "hook", fn),
        )
    if kind == "ble":
        backend = SimulatedBleGattBackend()
        inner_ble = BleGattRadioAdapter(backend)
        hooked = _HookedProxyAdapter(inner_ble)
        return _RadioHarness(
            adapter=hooked,
            inject_inbound=lambda d, k, s, p: backend.inject_inbound(d, k, s, p),
            set_failure=lambda exc: setattr(backend, "fail_with", exc),
            sent_envelopes=lambda: _unwrap_ble(backend.writes),
            on_frame_sent=lambda fn: setattr(hooked, "hook", fn),
        )
    if kind == "zigbee":
        zb_backend = SimulatedZigbeeBackend()
        inner_zb = ZigbeeRadioAdapter(zb_backend)
        hooked = _HookedProxyAdapter(inner_zb)
        return _RadioHarness(
            adapter=hooked,
            inject_inbound=lambda d, k, s, p: zb_backend.inject_inbound(d, k, s, p),
            set_failure=lambda exc: setattr(zb_backend, "fail_with", exc),
            sent_envelopes=lambda: _unwrap_zigbee(zb_backend.sent),
            on_frame_sent=lambda fn: setattr(hooked, "hook", fn),
        )
    if kind == "lora":
        lora_backend = SimulatedLoraBackend()
        inner_lora = LoraRadioAdapter(lora_backend)
        hooked = _HookedProxyAdapter(inner_lora)
        return _RadioHarness(
            adapter=hooked,
            inject_inbound=lambda d, k, s, p: lora_backend.inject_inbound(d, k, s, p),
            set_failure=lambda exc: setattr(lora_backend, "fail_with", exc),
            sent_envelopes=lambda: _unwrap_lora(lora_backend.tx_packets),
            on_frame_sent=lambda fn: setattr(hooked, "hook", fn),
        )
    raise AssertionError(f"unexpected radio adapter kind {kind!r}")


def _make_translator(
    harness: _RadioHarness, tmp_path: Path
) -> tuple[RadioWaistTranslator, DiskArtifactCache, list[MqttMessage]]:
    cache = DiskArtifactCache(tmp_path / "cache")
    published: list[MqttMessage] = []

    async def _publish_up(msg: MqttMessage) -> bool:
        published.append(msg)
        return True

    translator = RadioWaistTranslator(
        gateway_id=GATEWAY_ID,
        adapter=harness.adapter,
        cache=cache,
        publish_up=_publish_up,
    )
    return translator, cache, published


async def test_radio_announce_translates_onto_proto1_waist_and_rejects_bad_ids(
    radio_harness: _RadioHarness, tmp_path: Path
) -> None:
    translator, _cache, published = _make_translator(radio_harness, tmp_path)
    announce_obj = {
        "platform_type": "esp32h2",
        "fw_version": "1.0.0",
        "agent_version": "1.0.0",
        "power_class": "sleepy",
        "expected_wake_interval_s": 60,
        "partition_layout": "ab-4m-v1",
        "ota_slot_size": 1966080,
        "rollback_capable": True,
        "capabilities": ["ota", "sig", "delta"],
        "reset_reason": "poweron",
    }
    raw_announce = encode_json_payload(announce_obj)
    chunks = chunk_payload(
        raw_announce,
        transfer_id=77,
        max_chunk_data_bytes=radio_harness.adapter.capabilities.max_chunk_data_bytes,
    )
    for idx, ch in enumerate(chunks):
        radio_harness.inject_inbound(
            CHILD_ID, RadioFrameKind.ANNOUNCE_CHUNK, idx + 1, encode_chunk(ch)
        )

    emitted = await translator.poll_and_forward_up()
    assert len(emitted) == 1
    assert emitted[0].topic == f"ff/v1/d/{CHILD_ID}/up/announce"
    assert emitted[0].retain is True
    assert published == emitted

    decoded = decode(AnnouncePayload, emitted[0].topic, emitted[0].payload)
    assert decoded is not None
    assert decoded.proto == 1
    assert decoded.device_id == CHILD_ID
    assert decoded.link_type == radio_harness.adapter.link_type
    assert decoded.capabilities == ["ota", "sig", "delta"]
    raw_wire = json.loads(emitted[0].payload.decode("utf-8"))
    assert raw_wire["parent_device_id"] == GATEWAY_ID

    # Invalid device_id is refused.
    radio_harness.inject_inbound(
        "not-a-device", RadioFrameKind.ANNOUNCE, 99, encode_json_payload({"fw_version": "1.0.0"})
    )
    with pytest.raises(ValueError, match="device_id"):
        await translator.poll_and_forward_up()


async def test_chunked_delta_stage_obeys_mtu_recovers_nack_and_verifies_signature(
    radio_harness: _RadioHarness, tmp_path: Path
) -> None:
    translator, cache, published = _make_translator(radio_harness, tmp_path)
    base_img = b"NONIP-SHARED-CODE-" * 60 + b"V=1.0.0" + b"CONST-TABLE-" * 40
    target_img = b"NONIP-SHARED-CODE-" * 60 + b"V=1.1.0" + b"CONST-TABLE-" * 40
    patch_bytes = create_delta_patch(base_img, target_img)
    base_sha = hashlib.sha256(base_img).hexdigest()
    target_sha = hashlib.sha256(target_img).hexdigest()
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()
    sig = sign_digest(target_sha, _PRIV)

    cache.put_verified(patch_sha, patch_bytes)
    cache.put_verified(target_sha, target_img)

    # Simulate a child radio node that NACKs chunk 0 once (CRC corruption) and ACKs the rest.
    nacked_once = False
    received_meta_chunks = []
    received_data_chunks = []

    def _on_tx(env: RadioEnvelope) -> None:
        nonlocal nacked_once
        assert len(env.payload) <= radio_harness.adapter.capabilities.max_payload_bytes
        if env.kind == RadioFrameKind.STAGE_META:
            received_meta_chunks.append(decode_chunk(env.payload))
        elif env.kind == RadioFrameKind.STAGE_CHUNK:
            ch = decode_chunk(env.payload)
            if ch.chunk_index == 0 and not nacked_once:
                nacked_once = True
                radio_harness.inject_inbound(
                    CHILD_ID,
                    RadioFrameKind.STAGE_ACK,
                    env.seq,
                    encode_json_payload({"transfer_id": ch.transfer_id, "nack": True}),
                )
            else:
                received_data_chunks.append(ch)
                radio_harness.inject_inbound(
                    CHILD_ID,
                    RadioFrameKind.STAGE_ACK,
                    env.seq,
                    encode_json_payload({"transfer_id": ch.transfer_id, "ok": True}),
                )

    radio_harness.on_frame_sent(_on_tx)

    stage_cmd = {
        "id": "cmd-radio-delta-1",
        "type": "stage",
        "apply": "auto",
        "confirm_timeout_s": 180,
        "artifact": {
            "url": f"https://relay.test/v1/artifact/{target_sha}/bin",
            "sha256": target_sha,
            "size": len(target_img),
            "sig": sig,
            "delta": {
                "format": "ffdelta-v1",
                "url": f"https://relay.test/v1/artifact/{patch_sha}/bin",
                "from_sha256": base_sha,
                "patch_sha256": patch_sha,
                "size": len(patch_bytes),
            },
        },
    }

    res = await translator.stage_artifact(CHILD_ID, stage_cmd)
    assert res.used_delta is True
    assert res.cancelled is False
    assert res.retransmissions == 1
    assert res.bytes_sent > len(patch_bytes)

    meta = json.loads(reassemble_chunks(received_meta_chunks).decode("utf-8"))
    assert meta["fmt"] == "ffdelta-v1"
    assert meta["sha"] == target_sha
    assert meta["sig"] == sig

    reassembled_patch = reassemble_chunks(received_data_chunks)
    assert reassembled_patch == patch_bytes
    reconstructed = apply_delta_patch(base_img, reassembled_patch, expected_to_sha256=target_sha)
    assert reconstructed == target_img
    assert verify_digest(hashlib.sha256(reconstructed).hexdigest(), sig, (_PUB,)) is True

    # Child reports `staged` over radio -> translated to retained `up/status`.
    radio_harness.inject_inbound(
        CHILD_ID,
        RadioFrameKind.STATUS,
        10,
        encode_json_payload({"cmd_id": "cmd-radio-delta-1", "state": "staged", "pct": 100}),
    )
    status_msgs = await translator.poll_and_forward_up()
    assert len(status_msgs) == 1
    assert status_msgs[0].topic == f"ff/v1/d/{CHILD_ID}/up/status"
    assert json.loads(status_msgs[0].payload)["state"] == "staged"
    assert published[-1] == status_msgs[0]


async def test_delta_refusal_triggers_automatic_full_image_fallback(
    radio_harness: _RadioHarness, tmp_path: Path
) -> None:
    translator, cache, _published = _make_translator(radio_harness, tmp_path)
    base_img = b"BASE-A-" * 40
    target_img = b"TARGET-B-" * 40
    patch_bytes = create_delta_patch(base_img, target_img)
    base_sha = hashlib.sha256(base_img).hexdigest()
    target_sha = hashlib.sha256(target_img).hexdigest()
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()
    cache.put_verified(patch_sha, patch_bytes)
    cache.put_verified(target_sha, target_img)

    seen_meta_by_tid: dict[int, list[Any]] = {}
    full_chunks: list[Any] = []
    refused_once = False

    def _on_tx(env: RadioEnvelope) -> None:
        nonlocal refused_once
        ch = decode_chunk(env.payload)
        if env.kind == RadioFrameKind.STAGE_META:
            bucket = seen_meta_by_tid.setdefault(ch.transfer_id, [])
            bucket.append(ch)
            if len(bucket) == ch.total_chunks:
                meta = json.loads(reassemble_chunks(bucket).decode("utf-8"))
                if meta["fmt"] == "ffdelta-v1" and not refused_once:
                    refused_once = True
                    radio_harness.inject_inbound(
                        CHILD_ID,
                        RadioFrameKind.STAGE_ACK,
                        env.seq,
                        encode_json_payload({"transfer_id": ch.transfer_id, "fallback": True}),
                    )
        elif env.kind == RadioFrameKind.STAGE_CHUNK:
            full_chunks.append(ch)

    radio_harness.on_frame_sent(_on_tx)

    res = await translator.stage_artifact(
        CHILD_ID,
        {
            "id": "cmd-fallback-1",
            "type": "stage",
            "artifact": {
                "url": f"https://relay.test/v1/artifact/{target_sha}/bin",
                "sha256": target_sha,
                "size": len(target_img),
                "delta": {
                    "format": "ffdelta-v1",
                    "url": f"https://relay.test/v1/artifact/{patch_sha}/bin",
                    "from_sha256": base_sha,
                    "patch_sha256": patch_sha,
                    "size": len(patch_bytes),
                },
            },
        },
    )
    assert refused_once is True
    assert res.used_delta is False
    assert reassemble_chunks(full_chunks) == target_img

    # If the child refuses delta AND full fallback blob is missing offline, raise `RadioTransportError` (not raw `ArtifactCacheError`).
    missing_full_sha = "1" * 64
    cache.upstream_online = False
    refused_once = False
    with pytest.raises(RadioTransportError, match="fallback full artifact"):
        await translator.stage_artifact(
            CHILD_ID,
            {
                "id": "cmd-fallback-missing",
                "type": "stage",
                "artifact": {
                    "url": f"https://relay.test/v1/artifact/{missing_full_sha}/bin",
                    "sha256": missing_full_sha,
                    "size": len(target_img),
                    "delta": {
                        "format": "ffdelta-v1",
                        "url": f"https://relay.test/v1/artifact/{patch_sha}/bin",
                        "from_sha256": base_sha,
                        "patch_sha256": patch_sha,
                        "size": len(patch_bytes),
                    },
                },
            },
        )


async def test_commands_ack_mid_transfer_cancel_and_transport_error_parity(
    radio_harness: _RadioHarness, tmp_path: Path
) -> None:
    translator, cache, _published = _make_translator(radio_harness, tmp_path)
    for verb in ("apply", "cancel", "rollback", "reboot"):
        await translator.send_command(
            CHILD_ID, {"id": f"v-{verb}", "type": verb, "cmd_id": "stage-001"}
        )

    cmd_frames = [f for f in radio_harness.sent_envelopes() if f.kind == RadioFrameKind.CMD]
    by_tid: dict[int, list[Any]] = {}
    for env in cmd_frames:
        assert len(env.payload) <= radio_harness.adapter.capabilities.max_payload_bytes
        ch = decode_chunk(env.payload)
        by_tid.setdefault(ch.transfer_id, []).append(ch)
    decoded_verbs = {
        json.loads(reassemble_chunks(chs).decode("utf-8"))["type"] for chs in by_tid.values()
    }
    assert decoded_verbs == {"apply", "cancel", "rollback", "reboot"}

    # Child ACK frame -> non-retained `up/ack`.
    radio_harness.inject_inbound(
        CHILD_ID,
        RadioFrameKind.ACK,
        5,
        encode_json_payload({"id": "v-apply", "result": "accepted"}),
    )
    acks = await translator.poll_and_forward_up()
    assert len(acks) == 1
    assert acks[0].topic == f"ff/v1/d/{CHILD_ID}/up/ack"
    assert acks[0].retain is False

    # Mid-transfer cancel halts remaining chunks cleanly.
    big_blob = b"X" * 1024
    big_sha = hashlib.sha256(big_blob).hexdigest()
    cache.put_verified(big_sha, big_blob)

    cancelled_triggered = False

    def _trigger_cancel(env: RadioEnvelope) -> None:
        nonlocal cancelled_triggered
        if env.kind == RadioFrameKind.STAGE_CHUNK and not cancelled_triggered:
            cancelled_triggered = True
            asyncio.get_running_loop().create_task(
                translator.send_command(
                    CHILD_ID, {"id": "cancel-now", "type": "cancel", "cmd_id": "cmd-big-1"}
                )
            )

    radio_harness.on_frame_sent(_trigger_cancel)
    res = await translator.stage_artifact(
        CHILD_ID,
        {
            "id": "cmd-big-1",
            "type": "stage",
            "artifact": {"url": f"https://relay.test/v1/artifact/{big_sha}/bin", "sha256": big_sha},
        },
        prefer_delta=False,
    )
    assert res.cancelled is True
    assert res.bytes_sent < len(big_blob)

    # Oversized frame directly on Port is refused with `RadioTransportError`.
    oversized = b"Z" * (radio_harness.adapter.capabilities.max_payload_bytes + 1)
    with pytest.raises(RadioTransportError):
        await radio_harness.adapter.send_frame(
            CHILD_ID,
            RadioEnvelope(
                device_id=CHILD_ID,
                kind=RadioFrameKind.CMD,
                seq=1,
                payload=oversized,
            ),
        )

    # Corrupted CRC32 byte in an encoded chunk is rejected by `decode_chunk`.
    sample_chunk = encode_chunk(
        chunk_payload(b"crc-check", transfer_id=9, max_chunk_data_bytes=16)[0]
    )
    tampered = bytearray(sample_chunk)
    tampered[-1] ^= 0x01
    with pytest.raises(RadioTransportError, match="CRC32"):
        decode_chunk(bytes(tampered))

    # Underlying transport failure maps to `RadioTransportError` across every adapter.
    radio_harness.set_failure(OSError("radio link lost"))
    with pytest.raises(RadioTransportError):
        await radio_harness.adapter.send_frame(
            CHILD_ID,
            RadioEnvelope(device_id=CHILD_ID, kind=RadioFrameKind.CMD, seq=2, payload=b"{}"),
        )
    with pytest.raises(RadioTransportError):
        await radio_harness.adapter.poll_inbound()
    radio_harness.set_failure(None)
    await radio_harness.adapter.close()


async def test_lora_duty_cycle_budget_enforced() -> None:
    backend = SimulatedLoraBackend()
    adapter = LoraRadioAdapter(backend, max_duty_airtime_ms=10.0)
    await adapter.send_frame(
        CHILD_ID, RadioEnvelope(device_id=CHILD_ID, kind=RadioFrameKind.CMD, seq=1, payload=b"{}")
    )
    assert adapter.airtime_used_ms > 10.0
    with pytest.raises(RadioTransportError, match="duty-cycle"):
        await adapter.send_frame(
            CHILD_ID,
            RadioEnvelope(device_id=CHILD_ID, kind=RadioFrameKind.CMD, seq=2, payload=b"{}"),
        )


def test_radio_bridge_speaks_port_only_with_no_isinstance_adapter_branches() -> None:
    """Port isolation guard: `bridge.py` must never branch on BLE/Zigbee/LoRa adapter classes."""
    bridge_path = Path(__file__).resolve().parents[2] / "edge_relay" / "radios" / "bridge.py"
    tree = ast.parse(bridge_path.read_text(encoding="utf-8"))
    concrete = {
        "BleGattRadioAdapter",
        "ZigbeeRadioAdapter",
        "LoraRadioAdapter",
        "InMemoryRadioAdapter",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in concrete:
            pytest.fail(
                f"bridge.py references concrete radio adapter {node.id} at line {node.lineno}"
            )
