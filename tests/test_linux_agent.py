"""Unit tests for the standalone `linux_agent` Raspberry Pi / Linux A/B OTA adapter."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import http.server
import json
import os
import stat
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from linux_agent import __main__ as linux_cli
from linux_agent.agent import LinuxOtaAgent, enroll_device
from linux_agent.config import (
    LinuxAgentConfig,
    compute_partition_table_sha256,
    load_config,
    read_mac_device_id,
)
from linux_agent.crypto import load_public_key, verify_digest
from linux_agent.downloader import NonRetryableDownloadError, download_with_range_resume
from linux_agent.mqtt_transport import MqttMessage
from linux_agent.slots import DirectorySlotBackend, RpiTrybootSlotBackend
from linux_agent.state import CrashTracker, OtaTransaction

from fleetforge.api.schemas import EnrollRequest
from fleetforge.ingest.protocol import (
    AckPayload,
    AnnouncePayload,
    HeartbeatPayload,
    PresencePayload,
    StatusPayload,
    parse_up_topic,
)
from fleetforge.signing import generate_keypair, sign_digest

pytestmark = pytest.mark.unit

DEVICE_ID = "aabbccddeeff"
LINUX_AGENT_DIR = Path(__file__).resolve().parent.parent / "linux_agent"


@dataclass
class PublishedRecord:
    topic: str
    payload: bytes
    qos: int
    retain: bool

    def json(self) -> dict[str, Any]:
        loaded = json.loads(self.payload.decode("utf-8"))
        assert isinstance(loaded, dict)
        return loaded


class FakeMqttTransport:
    """In-memory MQTT transport recording published messages and validating every up/ frame."""

    def __init__(self) -> None:
        self.connected = False
        self.subscriptions: list[tuple[str, int]] = []
        self.published: list[PublishedRecord] = []
        self._queue: list[MqttMessage] = []

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: int = 1,
        retain: bool = False,
    ) -> None:
        parsed_topic = parse_up_topic(topic)
        assert parsed_topic is not None, f"invalid up topic: {topic}"
        data = json.loads(payload.decode("utf-8"))
        if parsed_topic.channel == "announce":
            assert qos == 1 and retain is True
            model = AnnouncePayload.model_validate(data)
            assert model.device_id == parsed_topic.device_id
        elif parsed_topic.channel == "presence":
            assert qos == 1 and retain is True
            PresencePayload.model_validate(data)
        elif parsed_topic.channel == "hb":
            assert qos == 1 and retain is False
            HeartbeatPayload.model_validate(data)
        elif parsed_topic.channel == "status":
            assert qos == 1 and retain is True
            status_model = StatusPayload.model_validate(data)
            assert status_model.cmd_id is not None and status_model.state is not None
        elif parsed_topic.channel == "ack":
            assert qos == 1 and retain is False
            ack_model = AckPayload.model_validate(data)
            assert ack_model.id is not None and ack_model.result is not None

        self.published.append(PublishedRecord(topic=topic, payload=payload, qos=qos, retain=retain))

    async def subscribe(self, topic: str, *, qos: int = 1) -> None:
        self.subscriptions.append((topic, qos))

    async def messages(self) -> AsyncIterator[MqttMessage]:
        for item in self._queue:
            yield item

    def channel_events(self, channel: str) -> list[dict[str, Any]]:
        suffix = f"/up/{channel}"
        return [rec.json() for rec in self.published if rec.topic.endswith(suffix)]


@contextmanager
def _http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        raw_host, port = server.server_address[:2]
        host = raw_host.decode("ascii") if isinstance(raw_host, bytes) else raw_host
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _make_config(
    tmp_path: Path,
    pubkeys: tuple[str, ...],
    *,
    confirm_timeout_s: float = 5.0,
    require_signature: bool = True,
    ota_slot_size: int = 1024 * 1024,
) -> LinuxAgentConfig:
    return LinuxAgentConfig(
        device_id=DEVICE_ID,
        api_base="http://127.0.0.1:8000",
        mqtt_host="127.0.0.1",
        mqtt_port=1883,
        mqtt_tls=False,
        platform_type="rpi5",
        fw_version="1.0.0",
        signing_pubkeys_pem=pubkeys,
        require_signature=require_signature,
        confirm_timeout_s=confirm_timeout_s,
        state_dir=tmp_path / "state",
        ota_slot_size=ota_slot_size,
        max_artifact_bytes=ota_slot_size,
        backoff_base_s=0.001,
        download_max_retries=4,
    )


def _stage_cmd(
    cmd_id: str,
    *,
    url: str,
    data: bytes,
    version: str = "1.1.0",
    sig: str | None = None,
    apply: str = "auto",
    confirm_timeout_s: float | None = None,
    size: int | None = None,
) -> bytes:
    artifact: dict[str, Any] = {
        "url": url,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data) if size is None else size,
        "version": version,
    }
    if sig is not None:
        artifact["sig"] = sig
    payload: dict[str, Any] = {
        "id": cmd_id,
        "type": "stage",
        "artifact": artifact,
        "apply": apply,
    }
    if confirm_timeout_s is not None:
        payload["confirm_timeout_s"] = confirm_timeout_s
    return json.dumps(payload).encode("utf-8")


def _make_static_handler(blob: bytes) -> type[http.server.BaseHTTPRequestHandler]:
    class StaticHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, format: str, *args: object) -> None:
            return

    return StaticHandler


def test_ast_isolation_zero_fleetforge_imports() -> None:
    py_files = sorted(LINUX_AGENT_DIR.rglob("*.py"))
    assert len(py_files) >= 8
    violations: list[str] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "fleetforge" or alias.name.startswith("fleetforge."):
                        violations.append(f"{py_file.name}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "fleetforge" or mod.startswith("fleetforge."):
                    violations.append(f"{py_file.name}:{node.lineno}: from {mod}")
    assert violations == []


async def test_stage_auto_apply_boot_selftest_pass_confirms_and_flips_slot(tmp_path: Path) -> None:
    priv1, pub1 = generate_keypair()
    _, pub2 = generate_keypair()
    firmware = b"rpi5-image-v1.1.0-" + os.urandom(4096)
    sig = sign_digest(hashlib.sha256(firmware).hexdigest(), priv1)

    reboots: list[bool] = []
    slots = DirectorySlotBackend(
        tmp_path / "slots",
        reboot_fn=lambda tryboot: reboots.append(tryboot),
        initial_version="1.0.0",
    )
    cfg = _make_config(tmp_path, (pub1, pub2))
    transport1 = FakeMqttTransport()
    agent1 = LinuxOtaAgent(cfg, slots=slots, transport=transport1)
    await agent1.on_boot()
    await agent1.publish_heartbeat()

    with _http_server(_make_static_handler(firmware)) as base_url:
        await agent1.handle_command(
            _stage_cmd("cmd-auto-1", url=f"{base_url}/fw.bin", data=firmware, sig=sig)
        )

    assert reboots == [True]
    assert slots.active_slot() == "b"
    assert (tmp_path / "slots" / "current").readlink().name == "slot_b.img"
    assert agent1.state.transaction is not None
    assert agent1.state.transaction.phase == "pending_verify"

    # Reboot into slot b and run custom ff_set_selftest callback.
    transport2 = FakeMqttTransport()
    slots2 = DirectorySlotBackend(tmp_path / "slots")
    agent2 = LinuxOtaAgent(cfg, slots=slots2, transport=transport2)
    agent2.ff_set_selftest(lambda: (True, "ok"))
    await agent2.on_boot(reset_reason="sw")

    assert slots2.active_slot() == "b"
    assert agent2.state.fw_version == "1.1.0"
    assert agent2.state.rollback_capable is True
    assert agent2.state.transaction is not None
    assert agent2.state.transaction.phase == "confirmed"
    statuses = transport2.channel_events("status")
    assert [s["state"] for s in statuses] == ["confirming", "confirmed"]
    assert statuses[-1]["detail"] == "selftest passed"
    announces = transport2.channel_events("announce")
    assert announces[-1]["fw_version"] == "1.1.0"
    assert announces[-1]["rollback_capable"] is True
    assert "selftest" in announces[-1]["capabilities"]


async def test_on_command_and_safe_window_hold_then_release(tmp_path: Path) -> None:
    priv1, pub1 = generate_keypair()
    firmware = b"rpi5-image-v1.2.0-" + os.urandom(2048)
    sig = sign_digest(hashlib.sha256(firmware).hexdigest(), priv1)

    reboots: list[bool] = []
    safe = {"ok": False}
    slots = DirectorySlotBackend(
        tmp_path / "slots",
        reboot_fn=lambda tryboot: reboots.append(tryboot),
        initial_version="1.0.0",
    )
    cfg = _make_config(tmp_path, (pub1,))
    transport = FakeMqttTransport()
    agent = LinuxOtaAgent(cfg, slots=slots, transport=transport)
    agent.ff_set_safe_window_cb(lambda: safe["ok"])
    await agent.on_boot()

    with _http_server(_make_static_handler(firmware)) as base_url:
        await agent.handle_command(
            _stage_cmd(
                "cmd-oncmd-1",
                url=f"{base_url}/fw.bin",
                data=firmware,
                version="1.2.0",
                sig=sig,
                apply="on_command",
            )
        )

    assert agent.state.transaction is not None
    assert agent.state.transaction.phase == "staged"
    assert reboots == []

    await agent.handle_command(
        json.dumps({"id": "verb-apply-1", "type": "apply", "cmd_id": "cmd-oncmd-1"}).encode()
    )
    assert agent.state.transaction.phase == "awaiting_safe_window"
    assert reboots == []
    acks = transport.channel_events("ack")
    assert acks[-1]["result"] == "deferred"

    safe["ok"] = True
    await agent.release_if_safe()
    assert reboots == [True]
    assert slots.active_slot() == "b"

    agent2 = LinuxOtaAgent(cfg, slots=DirectorySlotBackend(tmp_path / "slots"), transport=transport)
    await agent2.on_boot(reset_reason="sw")
    assert agent2.state.fw_version == "1.2.0"
    assert agent2.state.transaction is not None
    assert agent2.state.transaction.phase == "confirmed"


async def test_selftest_fail_exception_and_timeout_rollback(tmp_path: Path) -> None:
    priv1, pub1 = generate_keypair()
    firmware = b"bad-firmware-" + os.urandom(1024)
    sig = sign_digest(hashlib.sha256(firmware).hexdigest(), priv1)
    cfg = _make_config(tmp_path, (pub1,), confirm_timeout_s=0.1)

    async def _stage_to_pending(tag: str) -> tuple[DirectorySlotBackend, FakeMqttTransport]:
        sub_cfg = _make_config(tmp_path / tag, (pub1,), confirm_timeout_s=0.1)
        reboots: list[bool] = []
        slots = DirectorySlotBackend(
            tmp_path / tag / "slots",
            reboot_fn=lambda tryboot: reboots.append(tryboot),
            initial_version="1.0.0",
        )
        t = FakeMqttTransport()
        a = LinuxOtaAgent(sub_cfg, slots=slots, transport=t)
        with _http_server(_make_static_handler(firmware)) as base_url:
            await a.handle_command(
                _stage_cmd(
                    f"cmd-{tag}",
                    url=f"{base_url}/fw.bin",
                    data=firmware,
                    version="1.9.0",
                    sig=sig,
                    confirm_timeout_s=0.05,
                )
            )
        assert slots.active_slot() == "b"
        return slots, t

    # 1) Self-test returns (False, reason)
    slots_fail, _ = await _stage_to_pending("fail")
    t_fail = FakeMqttTransport()
    reboots_fail: list[bool] = []
    agent_fail = LinuxOtaAgent(
        _make_config(tmp_path / "fail", (pub1,), confirm_timeout_s=0.1),
        slots=DirectorySlotBackend(
            tmp_path / "fail" / "slots", reboot_fn=lambda tb: reboots_fail.append(tb)
        ),
        transport=t_fail,
    )
    agent_fail.ff_set_selftest(lambda: (False, "gpu init failed"))
    await agent_fail.on_boot(reset_reason="sw")
    assert slots_fail.active_slot() == "a"
    assert agent_fail.state.fw_version == "1.0.0"
    assert reboots_fail == [False]
    rb_statuses = t_fail.channel_events("status")
    assert rb_statuses[-1]["state"] == "rolled_back"
    assert rb_statuses[-1]["returned_to_slot"] == "a"
    assert "selftest failed: gpu init failed; returned to a" == rb_statuses[-1]["detail"]

    # 2) Self-test raises exception
    await _stage_to_pending("exc")
    t_exc = FakeMqttTransport()
    agent_exc = LinuxOtaAgent(
        _make_config(tmp_path / "exc", (pub1,), confirm_timeout_s=0.1),
        slots=DirectorySlotBackend(tmp_path / "exc" / "slots"),
        transport=t_exc,
    )

    def _boom() -> bool:
        raise RuntimeError("boom")

    agent_exc.ff_set_selftest(_boom)
    await agent_exc.on_boot(reset_reason="sw")
    assert agent_exc.state.transaction is not None
    assert agent_exc.state.transaction.phase == "rolled_back"
    assert "RuntimeError" in (t_exc.channel_events("status")[-1]["detail"] or "")

    # 3) Self-test times out
    await _stage_to_pending("timeout")
    t_to = FakeMqttTransport()
    agent_to = LinuxOtaAgent(
        _make_config(tmp_path / "timeout", (pub1,), confirm_timeout_s=0.05),
        slots=DirectorySlotBackend(tmp_path / "timeout" / "slots"),
        transport=t_to,
    )

    async def _hang() -> bool:
        await asyncio_sleep(0.5)
        return True

    import asyncio

    async def asyncio_sleep(sec: float) -> None:
        await asyncio.sleep(sec)

    agent_to.ff_set_selftest(_hang)
    await agent_to.on_boot(reset_reason="sw")
    assert agent_to.state.transaction is not None
    assert agent_to.state.transaction.phase == "rolled_back"
    assert "selftest timed out; returned to a" == t_to.channel_events("status")[-1]["detail"]
    assert cfg.device_id == DEVICE_ID


async def test_crash_bootloop_and_tryboot_hardware_fallback(tmp_path: Path) -> None:
    priv1, pub1 = generate_keypair()
    firmware = b"crash-image-" + os.urandom(1024)
    sig = sign_digest(hashlib.sha256(firmware).hexdigest(), priv1)

    # Case A: crash mid-pending_verify (pending_boot_attempts == 1) -> next boot auto-rolls back
    cfg_a = _make_config(tmp_path / "crash", (pub1,))
    slots_a = DirectorySlotBackend(tmp_path / "crash" / "slots", initial_version="1.0.0")
    t_a = FakeMqttTransport()
    agent_a = LinuxOtaAgent(cfg_a, slots=slots_a, transport=t_a)
    with _http_server(_make_static_handler(firmware)) as base_url:
        await agent_a.handle_command(
            _stage_cmd("cmd-crash-1", url=f"{base_url}/fw.bin", data=firmware, sig=sig)
        )
    # Simulate process crashing right after persisting pending_boot_attempts = 1
    assert agent_a.state.transaction is not None
    agent_a.state.transaction.pending_boot_attempts = 1
    agent_a.store.save_state(agent_a.state)

    reboots_a: list[bool] = []
    t_a2 = FakeMqttTransport()
    slots_a2 = DirectorySlotBackend(
        tmp_path / "crash" / "slots", reboot_fn=lambda tb: reboots_a.append(tb)
    )
    agent_a2 = LinuxOtaAgent(cfg_a, slots=slots_a2, transport=t_a2)
    await agent_a2.on_boot(reset_reason="panic")
    assert slots_a2.active_slot() == "a"
    assert agent_a2.state.fw_version == "1.0.0"
    assert agent_a2.state.transaction is not None
    assert agent_a2.state.transaction.phase == "rolled_back"
    assert agent_a2.state.transaction.reason == "boot_aborted"
    assert reboots_a == [False]
    assert t_a2.channel_events("status")[-1]["returned_to_slot"] == "a"

    # Case B: RPi tryboot hardware fallback (booted back into slot a while txn is pending_verify)
    cfg_b = _make_config(tmp_path / "fallback", (pub1,))
    slots_b = DirectorySlotBackend(tmp_path / "fallback" / "slots", initial_version="1.0.0")
    agent_b = LinuxOtaAgent(cfg_b, slots=slots_b, transport=FakeMqttTransport())
    with _http_server(_make_static_handler(firmware)) as base_url:
        await agent_b.handle_command(
            _stage_cmd("cmd-fb-1", url=f"{base_url}/fw.bin", data=firmware, sig=sig)
        )
    assert slots_b.simulate_hardware_fallback() == "a"
    t_b2 = FakeMqttTransport()
    agent_b2 = LinuxOtaAgent(
        cfg_b, slots=DirectorySlotBackend(tmp_path / "fallback" / "slots"), transport=t_b2
    )
    await agent_b2.on_boot(reset_reason="wdt")
    assert agent_b2.state.transaction is not None
    assert agent_b2.state.transaction.phase == "rolled_back"
    assert agent_b2.state.transaction.reason == "bootloader_fallback"
    assert t_b2.channel_events("status")[-1]["returned_to_slot"] == "a"


async def test_crypto_key_rotation_and_rejection_cases(tmp_path: Path) -> None:
    priv1, pub1 = generate_keypair()
    priv2, pub2 = generate_keypair()
    wrong_priv, _ = generate_keypair()
    firmware = b"signed-payload-" + os.urandom(512)
    digest = hashlib.sha256(firmware).hexdigest()

    # Primary and secondary rotation keys both pass
    assert verify_digest(digest, sign_digest(digest, priv1), (pub1, pub2)) == (True, None)
    assert verify_digest(digest, sign_digest(digest, priv2), (pub1, pub2)) == (True, None)
    assert verify_digest(digest, sign_digest(digest, wrong_priv), (pub1, pub2)) == (
        False,
        "signature invalid",
    )
    assert verify_digest(digest, None, (pub1, pub2), require_signature=True) == (
        False,
        "signature missing",
    )
    assert verify_digest(digest, "ecdsa-p256-sha256:bad", (pub1, pub2)) == (
        False,
        "artifact sig malformed",
    )

    # Reject non-ASCII, trailing junk, and non-P-256 RSA public keys
    with pytest.raises(ValueError):
        load_public_key(pub1 + "Ω")
    with pytest.raises(ValueError):
        load_public_key(pub1 + "\nEXTRA_JUNK")
    rsa_pub = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    with pytest.raises(ValueError):
        load_public_key(rsa_pub)

    # Reject oversized, missing sig, bad sig, and sha256 mismatch without writing slot
    cfg = _make_config(tmp_path, (pub1, pub2), ota_slot_size=2048)
    slots = DirectorySlotBackend(tmp_path / "slots")
    transport = FakeMqttTransport()
    agent = LinuxOtaAgent(cfg, slots=slots, transport=transport)

    # Missing sig
    await agent.handle_command(_stage_cmd("c1", url="http://127.0.0.1:9/a", data=firmware))
    assert transport.channel_events("status")[-1]["detail"] == "signature missing"

    # Oversized
    sig_ok = sign_digest(digest, priv2)
    await agent.handle_command(
        _stage_cmd("c2", url="http://127.0.0.1:9/a", data=firmware, sig=sig_ok, size=4096)
    )
    assert transport.channel_events("status")[-1]["detail"] == "artifact larger than the ota slot"

    # Wrong data served -> sha256 mismatch
    tampered = b"X" * len(firmware)
    with _http_server(_make_static_handler(tampered)) as base_url:
        await agent.handle_command(
            _stage_cmd("c3", url=f"{base_url}/fw.bin", data=firmware, sig=sig_ok)
        )
    assert transport.channel_events("status")[-1]["state"] == "failed"
    assert "sha256 mismatch" in (transport.channel_events("status")[-1]["detail"] or "")
    assert slots.read_slot_sha256("b") is None


def test_http_range_resume_redirects_and_error_guards(tmp_path: Path) -> None:
    payload = os.urandom(1500)
    expected_sha = hashlib.sha256(payload).hexdigest()

    # 1) Flaky server: drops mid-stream after 500 bytes, resumes with Range: bytes=500-, zero HEAD
    methods: list[str] = []
    range_headers: list[str | None] = []
    call_idx = {"n": 0}

    class FlakyRangeHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            methods.append("HEAD")
            self.send_response(403)
            self.end_headers()

        def do_GET(self) -> None:
            methods.append("GET")
            rng = self.headers.get("Range")
            range_headers.append(rng)
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload[:500])
                self.wfile.flush()
                # Force early socket closure mid-stream
                self.connection.close()
                return
            assert rng == "bytes=500-"
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 500-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(payload) - 500))
            self.end_headers()
            self.wfile.write(payload[500:])

        def log_message(self, format: str, *args: object) -> None:
            return

    dest = tmp_path / "resumed.bin"
    with _http_server(FlakyRangeHandler) as base_url:
        download_with_range_resume(
            f"{base_url}/fw.bin",
            dest,
            expected_size=len(payload),
            expected_sha256=expected_sha,
            chunk_size=256,
            backoff_base_s=0.001,
            sleep_fn=lambda _: None,
        )
    assert dest.read_bytes() == payload
    assert "HEAD" not in methods
    assert range_headers == [None, "bytes=500-"]

    # 2) Unexpected 200 on resume restarts cleanly from 0
    restart_dest = tmp_path / "restart.bin"
    restart_dest.write_bytes(payload[:300])
    restart_ranges: list[str | None] = []

    class IgnoreRangeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            restart_ranges.append(self.headers.get("Range"))
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _http_server(IgnoreRangeHandler) as base_url:
        download_with_range_resume(
            f"{base_url}/fw.bin",
            restart_dest,
            expected_size=len(payload),
            expected_sha256=expected_sha,
            backoff_base_s=0.001,
        )
    assert restart_dest.read_bytes() == payload
    assert restart_ranges == ["bytes=300-"]

    # 3) Mismatched Content-Range rejected
    bad_range_dest = tmp_path / "bad_range.bin"
    bad_range_dest.write_bytes(payload[:100])

    class BadContentRangeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _http_server(BadContentRangeHandler) as base_url:
        with pytest.raises(NonRetryableDownloadError, match="Content-Range"):
            download_with_range_resume(
                f"{base_url}/fw.bin",
                bad_range_dest,
                expected_size=len(payload),
                expected_sha256=expected_sha,
                backoff_base_s=0.001,
            )

    # 4) 307 redirect preserves Range
    redir_dest = tmp_path / "redir.bin"
    redir_dest.write_bytes(payload[:400])
    seen_target_ranges: list[str | None] = []

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/start":
                self.send_response(307)
                self.send_header("Location", "/final")
                self.end_headers()
                return
            seen_target_ranges.append(self.headers.get("Range"))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 400-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(payload) - 400))
            self.end_headers()
            self.wfile.write(payload[400:])

        def log_message(self, format: str, *args: object) -> None:
            return

    with _http_server(RedirectHandler) as base_url:
        download_with_range_resume(
            f"{base_url}/start",
            redir_dest,
            expected_size=len(payload),
            expected_sha256=expected_sha,
            backoff_base_s=0.001,
        )
    assert redir_dest.read_bytes() == payload
    assert seen_target_ranges == ["bytes=400-"]

    # 5) Streaming overflow aborted immediately
    class OverflowHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload) + 128))
            self.end_headers()
            self.wfile.write(payload + b"Z" * 128)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _http_server(OverflowHandler) as base_url:
        with pytest.raises(NonRetryableDownloadError, match="overflow"):
            download_with_range_resume(
                f"{base_url}/fw.bin",
                tmp_path / "overflow.bin",
                expected_size=len(payload),
                expected_sha256=expected_sha,
                backoff_base_s=0.001,
            )

    # 6) 403 is never retried, and non-loopback http:// is refused unless allow_http=True
    calls_403 = {"n": 0}

    class ForbiddenHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            calls_403["n"] += 1
            self.send_response(403)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    with _http_server(ForbiddenHandler) as base_url:
        with pytest.raises(NonRetryableDownloadError, match="HTTP 403"):
            download_with_range_resume(
                f"{base_url}/fw.bin",
                tmp_path / "403.bin",
                expected_size=len(payload),
                expected_sha256=expected_sha,
                max_retries=5,
                backoff_base_s=0.001,
            )
    assert calls_403["n"] == 1

    with pytest.raises(NonRetryableDownloadError, match="insecure http://"):
        download_with_range_resume(
            "http://example.invalid/fw.bin",
            tmp_path / "insecure.bin",
            expected_size=len(payload),
            expected_sha256=expected_sha,
        )


async def test_cancel_rollback_reboot_dedup_and_safe_mode(tmp_path: Path) -> None:
    priv1, pub1 = generate_keypair()
    firmware = b"v2.0.0-" + os.urandom(512)
    sig = sign_digest(hashlib.sha256(firmware).hexdigest(), priv1)

    reboots: list[bool] = []
    slots = DirectorySlotBackend(
        tmp_path / "slots",
        reboot_fn=lambda tb: reboots.append(tb),
        initial_version="1.0.0",
    )
    cfg = _make_config(tmp_path, (pub1,))
    transport = FakeMqttTransport()
    agent = LinuxOtaAgent(cfg, slots=slots, transport=transport)

    # Cancel a staged on_command deploy
    with _http_server(_make_static_handler(firmware)) as base_url:
        await agent.handle_command(
            _stage_cmd(
                "cmd-cancel-1",
                url=f"{base_url}/fw.bin",
                data=firmware,
                version="2.0.0",
                sig=sig,
                apply="on_command",
            )
        )
    await agent.handle_command(
        json.dumps({"id": "verb-cancel-1", "type": "cancel", "cmd_id": "cmd-cancel-1"}).encode()
    )
    assert agent.state.transaction is not None
    assert agent.state.transaction.phase == "cancelled"
    assert transport.channel_events("status")[-1]["state"] == "cancelled"

    # Duplicate command id is deduplicated
    before_count = len(transport.published)
    await agent.handle_command(
        json.dumps({"id": "verb-cancel-1", "type": "cancel", "cmd_id": "cmd-cancel-1"}).encode()
    )
    assert len(transport.published) == before_count

    # Malformed command ignored cleanly
    await agent.handle_command(b"{not-json")

    # Apply + confirm, then command rollback to slot a
    with _http_server(_make_static_handler(firmware)) as base_url:
        await agent.handle_command(
            _stage_cmd(
                "cmd-ok-2", url=f"{base_url}/fw.bin", data=firmware, version="2.0.0", sig=sig
            )
        )
    await agent.on_boot(reset_reason="sw")
    assert agent.state.fw_version == "2.0.0"
    assert slots.active_slot() == "b"

    await agent.handle_command(json.dumps({"id": "verb-rb-1", "type": "rollback"}).encode())
    assert slots.active_slot() == "a"
    assert agent.state.transaction is not None
    assert agent.state.transaction.phase == "rolling_back"
    assert agent.state.fw_version == "2.0.0"
    assert transport.channel_events("status")[-1]["state"] == "rolling_back"
    await agent.on_boot(reset_reason="sw")
    assert agent.state.fw_version == "1.0.0"
    assert transport.channel_events("status")[-1]["state"] == "rolled_back"

    # Reboot command clears safe_mode and invokes request_reboot(tryboot=False)
    now = time.monotonic()
    agent.state.crash_tracker.record_crash(now)
    agent.state.crash_tracker.record_crash(now + 1)
    agent.state.crash_tracker.record_crash(now + 2)
    assert agent.state.crash_tracker.safe_mode is True
    assert agent.announce_payload(reset_reason="panic")["safe_mode"] is True

    reboots.clear()
    await agent.handle_command(json.dumps({"id": "verb-reboot-1", "type": "reboot"}).encode())
    assert reboots == [False]
    assert agent.state.crash_tracker.safe_mode is False


def test_rpi_tryboot_backend_mac_helper_and_enroll_cli(tmp_path: Path) -> None:
    # 1) read_mac_device_id validation
    sys_net = tmp_path / "sys_net"
    (sys_net / "eth0").mkdir(parents=True)
    (sys_net / "eth0" / "address").write_text("AA:BB:CC:DD:EE:FF\n", encoding="utf-8")
    assert read_mac_device_id("eth0", sys_net_root=sys_net) == "aabbccddeeff"

    (sys_net / "bad0").mkdir()
    (sys_net / "bad0" / "address").write_text("00:00:00:00:00:00\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unusable MAC"):
        read_mac_device_id("bad0", sys_net_root=sys_net)
    with pytest.raises(ValueError, match="invalid network interface"):
        read_mac_device_id("../eth0", sys_net_root=sys_net)

    # 2) RpiTrybootSlotBackend autoboot.txt & reboot argv
    boot_dir = tmp_path / "boot"
    invoked: list[list[str]] = []

    def _record_cmd(argv: list[str]) -> int:
        invoked.append(argv)
        return 0

    cmdline = tmp_path / "cmdline"
    cmdline.write_text("console=tty1 root=/dev/mmcblk0p2 rootwait\n", encoding="utf-8")
    rpi = RpiTrybootSlotBackend(
        boot_dir,
        cmd_runner=_record_cmd,
        cmdline_path=cmdline,
    )
    assert rpi.active_slot() == "a"
    assert rpi.inactive_slot() == "b"
    assert "boot_partition=2\n" in rpi.autoboot_path.read_text(encoding="ascii")

    img = tmp_path / "new.img"
    img.write_bytes(b"rpi-os-image")
    rpi.write_slot("b", img)
    assert rpi.read_slot_sha256("b") == hashlib.sha256(b"rpi-os-image").hexdigest()

    rpi.stage_pending_boot("b", version="1.1.0", sha256="0" * 64)
    autoboot = rpi.autoboot_path.read_text(encoding="ascii")
    assert "[all]\ntryboot_a_b=1\nboot_partition=2\n\n[tryboot]\nboot_partition=3\n" == autoboot
    rpi.request_reboot(tryboot=True)
    assert invoked == [["reboot", "0 tryboot"]]

    rpi.mark_valid("b")
    assert (
        rpi.autoboot_path.read_text(encoding="ascii") == "[all]\ntryboot_a_b=1\nboot_partition=3\n"
    )
    rpi.rollback_to("a")
    assert (
        rpi.autoboot_path.read_text(encoding="ascii") == "[all]\ntryboot_a_b=1\nboot_partition=2\n"
    )
    rpi.request_reboot(tryboot=False)
    assert invoked[-1] == ["systemctl", "reboot"]

    # 3) Enroll helper + server EnrollRequest schema validation + 0600/0700 perms + CLI status
    _, pub1 = generate_keypair()
    pub_path = tmp_path / "pub1.pem"
    pub_path.write_text(pub1, encoding="ascii")
    received_enroll: list[dict[str, Any]] = []

    class EnrollHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            assert self.path == "/v1/enroll"
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            EnrollRequest.model_validate(body)
            received_enroll.append(body)
            resp = json.dumps(
                {
                    "device_id": body["device_id"],
                    "mqtt_username": body["device_id"],
                    "mqtt_password": "secret-broker-password",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _http_server(EnrollHandler) as api_url:
        cfg_file = tmp_path / "agent.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "device_id": DEVICE_ID,
                    "api_base": api_url,
                    "mqtt_host": "127.0.0.1",
                    "mqtt_port": 1883,
                    "mqtt_tls": False,
                    "state_dir": str(tmp_path / "agent_state"),
                    "signing_pubkey_paths": [str(pub_path)],
                }
            ),
            encoding="utf-8",
        )
        cfg = load_config(cfg_file)
        assert cfg.partition_layout == "unknown"
        assert cfg.partition_table_sha256 == compute_partition_table_sha256(
            0, cfg.ota_slot_size, cfg.ota_slot_size
        )
        creds = enroll_device(cfg, "ffe_tok_secret")
        assert creds.device_id == DEVICE_ID
        assert len(received_enroll) == 1

        state_mode = stat.S_IMODE((tmp_path / "agent_state").stat().st_mode)
        creds_mode = stat.S_IMODE((tmp_path / "agent_state" / "credentials.json").stat().st_mode)
        assert state_mode == 0o700
        assert creds_mode == 0o600
        assert linux_cli.main(["status", "--config", str(cfg_file)]) == 0


async def test_linux_agent_hardening_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv1, pub1 = generate_keypair()
    firmware = b"v2.0.0-hardened-" + b"z" * 128
    fw_sha = hashlib.sha256(firmware).hexdigest()
    sig = sign_digest(fw_sha, priv1)

    # 1) cmd_id path traversal rejected on stage and cancel.
    trav_dir = tmp_path / "trav"
    reboots: list[bool] = []
    slots = DirectorySlotBackend(
        trav_dir / "slots", reboot_fn=lambda tb: reboots.append(tb), initial_version="1.0.0"
    )
    cfg = _make_config(trav_dir, (pub1,))
    transport = FakeMqttTransport()
    agent = LinuxOtaAgent(cfg, slots=slots, transport=transport)

    await agent.handle_command(
        _stage_cmd(
            "x/../../evil",
            url="http://127.0.0.1:1/fw.bin",
            data=firmware,
            version="2.0.0",
            sig=sig,
        )
    )
    assert agent.state.transaction is None
    assert transport.published == []
    assert not (tmp_path / "evil.bin").exists()
    assert not (trav_dir / "evil.bin").exists()

    await agent.handle_command(
        json.dumps({"id": "verb-bad-cancel", "type": "cancel", "cmd_id": "x/../../evil"}).encode()
    )
    cancel_ack = transport.channel_events("ack")[-1]
    assert cancel_ack["result"] == "refused"
    assert cancel_ack["detail"] == "cmd_id invalid"
    with pytest.raises(ValueError, match="invalid command id"):
        agent._download_path("..")

    # 2) dn/cfg updates stay_awake and ignores secrets_rev until secrets pull exists.
    await agent.handle_message(
        f"ff/v1/d/{DEVICE_ID}/dn/cfg",
        json.dumps({"stay_awake": True, "secrets_rev": 7}).encode("utf-8"),
    )
    assert agent.state.stay_awake is True
    assert agent.state.secrets_rev is None

    # 3) CrashTracker drops stale and future timestamps (e.g. backward clock step).
    tracker = CrashTracker(timestamps=[10.0, 9999.0, 10000.0])
    assert tracker.record_crash(100.0, threshold=3, window_s=60) is False
    assert tracker.timestamps == [100.0]

    # 4) Same boot_id non-crash restart finishes pending_verify; new boot_id latches boot_aborted.
    img_path = tmp_path / "fw.bin"
    img_path.write_bytes(firmware)
    for label, next_boot_id, expected_phase in (
        ("same_boot", "boot-1", "confirmed"),
        ("new_boot", "boot-2", "rolled_back"),
    ):
        case_dir = tmp_path / label
        case_slots = DirectorySlotBackend(
            case_dir / "slots", reboot_fn=lambda _tb: None, initial_version="1.0.0"
        )
        case_slots.write_slot("b", img_path)
        case_slots.stage_pending_boot("b", version="2.0.0", sha256=fw_sha)
        case_slots.request_reboot(tryboot=True)
        assert case_slots.active_slot() == "b"
        case_cfg = _make_config(case_dir, (pub1,))
        case_transport = FakeMqttTransport()

        def _boot_id(bid: str = next_boot_id) -> str:
            return bid

        case_agent = LinuxOtaAgent(
            case_cfg,
            slots=case_slots,
            transport=case_transport,
            clock=lambda: 1000.0,
            wall_clock=lambda: 1000.0,
            boot_id_fn=_boot_id,
        )
        case_agent.state.transaction = OtaTransaction(
            cmd_id=f"cmd-{label}",
            from_slot="a",
            to_slot="b",
            from_version="1.0.0",
            to_version="2.0.0",
            sha256=fw_sha,
            phase="pending_verify",
            confirm_timeout_s=300.0,
            pending_boot_attempts=1,
            pending_boot_id="boot-1",
            deadline_epoch=1300.0,
        )
        case_agent.store.save_state(case_agent.state)
        await case_agent.on_boot(reset_reason="sw")
        assert case_agent.state.transaction is not None
        assert case_agent.state.transaction.phase == expected_phase
        if expected_phase == "rolled_back":
            assert case_agent.state.transaction.reason == "boot_aborted"
            assert case_slots.active_slot() == "a"
        else:
            assert case_agent.state.fw_version == "2.0.0"

    # 5) run() reconnects in-process on transient broker error without re-running on_boot().
    stop = asyncio.Event()

    class FlakyTransport(FakeMqttTransport):
        def __init__(self) -> None:
            super().__init__()
            self.connect_calls = 0

        async def connect(self) -> None:
            self.connect_calls += 1
            self.connected = True

        async def messages(self) -> AsyncIterator[MqttMessage]:
            if self.connect_calls == 1:
                raise ConnectionError("transient broker drop")
            stop.set()
            if False:
                yield MqttMessage(topic="", payload=b"")

    run_dir = tmp_path / "run_reconnect"
    flaky = FlakyTransport()
    run_agent = LinuxOtaAgent(
        _make_config(run_dir, (pub1,)),
        slots=DirectorySlotBackend(
            run_dir / "slots", reboot_fn=lambda _tb: None, initial_version="1.0.0"
        ),
        transport=flaky,
    )
    boot_calls = 0
    orig_on_boot = run_agent.on_boot

    async def _counted_on_boot(*, reset_reason: str = "poweron") -> None:
        nonlocal boot_calls
        boot_calls += 1
        await orig_on_boot(reset_reason=reset_reason)

    monkeypatch.setattr(run_agent, "on_boot", _counted_on_boot)
    await run_agent.run(stop_event=stop, reconnect_base_s=0.001, reconnect_max_s=0.005)
    assert flaky.connect_calls == 2
    assert boot_calls == 1

    # 6) RpiTrybootSlotBackend parses /dev/sda3 and fails closed on unknown PARTUUID during tryboot.
    rpi_cmdline = tmp_path / "rpi_cmdline"
    rpi_cmdline.write_text("console=tty1 root=/dev/sda3 rootwait\n", encoding="utf-8")
    rpi = RpiTrybootSlotBackend(
        tmp_path / "rpi_boot", cmd_runner=lambda _argv: 0, cmdline_path=rpi_cmdline
    )
    assert rpi.active_slot() == "b"
    rpi_cmdline.write_text(
        "console=tty1 root=PARTUUID=deadbeef-0000-02 rootwait\n", encoding="utf-8"
    )
    rpi.stage_pending_boot("b", version="1.1.0", sha256=fw_sha)
    with pytest.raises(RuntimeError):
        rpi.active_slot()

    # 7) _latch_rollback defers reboot when safe_window is False (without clearing safe_mode).
    sw_open = False
    agent.ff_set_safe_window_cb(lambda: sw_open)
    agent.state.crash_tracker.safe_mode = True
    rb_txn = OtaTransaction(
        cmd_id="cmd-sw-rb",
        from_slot="a",
        to_slot="b",
        from_version="1.0.0",
        to_version="2.0.0",
        sha256=fw_sha,
        phase="pending_verify",
    )
    agent.state.transaction = rb_txn
    reboots.clear()
    await agent._latch_rollback(
        rb_txn,
        reason="selftest failed",
        detail_head="selftest failed",
        publish_rolling_back=True,
        reboot=True,
        record_crash=False,
    )
    assert reboots == []
    assert agent.state.deferred_reboot is True
    assert agent.state.deferred_reboot_clear_safe_mode is False
    sw_open = True
    await agent.release_if_safe()
    assert reboots == [False]
    assert agent.state.crash_tracker.safe_mode is True

    # 8) _handle_rollback refuses during applying and rolling_back.
    agent.state.returnable_slot = "a"
    agent.state.returnable_version = "1.0.0"
    for idx, busy_phase in enumerate(("applying", "rolling_back")):
        agent.state.transaction = OtaTransaction(
            cmd_id=f"cmd-busy-{idx}",
            from_slot="a",
            to_slot="b",
            from_version="1.0.0",
            to_version="2.0.0",
            sha256=fw_sha,
            phase=busy_phase,
        )
        await agent.handle_command(
            json.dumps({"id": f"verb-rb-busy-{idx}", "type": "rollback"}).encode()
        )
        ack = transport.channel_events("ack")[-1]
        assert ack["result"] == "refused"
        assert ack["detail"] == "an update is in progress"

    # 9) Deferred reboot stores last_reboot_cmd_id and clears safe_mode on release.
    agent.state.transaction = None
    sw_open = False
    reboots.clear()
    await agent.handle_command(json.dumps({"id": "verb-reboot-def", "type": "reboot"}).encode())
    assert transport.channel_events("ack")[-1]["result"] == "deferred"
    assert agent.state.last_reboot_cmd_id == "verb-reboot-def"
    assert agent.state.deferred_reboot is True
    assert reboots == []
    sw_open = True
    await agent.release_if_safe()
    assert reboots == [False]
    assert agent.state.crash_tracker.safe_mode is False

    # 10) enroll_device rejects mismatched device_id without writing credentials.json.
    class MismatchEnrollHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            _ = self.rfile.read(length)
            resp = json.dumps(
                {
                    "device_id": "112233445566",
                    "mqtt_username": "112233445566",
                    "mqtt_password": "wrong-device-password",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _http_server(MismatchEnrollHandler) as bad_api_url:
        bad_cfg = LinuxAgentConfig(
            device_id=DEVICE_ID,
            api_base=bad_api_url,
            mqtt_host="127.0.0.1",
            mqtt_port=1883,
            mqtt_tls=False,
            signing_pubkeys_pem=(pub1,),
            state_dir=tmp_path / "mismatch_state",
        )
        with pytest.raises(RuntimeError, match="mismatched device_id"):
            enroll_device(bad_cfg, "ffe_tok_secret")
        assert not (tmp_path / "mismatch_state" / "credentials.json").exists()
