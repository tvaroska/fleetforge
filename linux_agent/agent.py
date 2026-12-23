"""Linux / Raspberry Pi A/B OTA state machine, command handler, and HTTPS enroll helper."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from linux_agent.config import LinuxAgentConfig, build_announce_identity
from linux_agent.crypto import sha256_file, verify_digest
from linux_agent.downloader import DownloadError, download_with_range_resume, enroll_device
from linux_agent.mqtt_transport import MqttTransport
from linux_agent.protocol_helpers import (
    CRASH_RESET_REASONS as _CRASH_RESET_REASONS,
)
from linux_agent.protocol_helpers import (
    MAX_SAME_BOOT_VERIFY_ATTEMPTS as _MAX_SAME_BOOT_VERIFY_ATTEMPTS,
)
from linux_agent.protocol_helpers import (
    PRE_REBOOT_BUSY_PHASES as _PRE_REBOOT_BUSY_PHASES,
)
from linux_agent.protocol_helpers import (
    STAGING_CANCEL_PHASES as _STAGING_CANCEL_PHASES,
)
from linux_agent.protocol_helpers import (
    bounded_detail as _bounded_detail,
)
from linux_agent.protocol_helpers import (
    encode_json as _encode,
)
from linux_agent.protocol_helpers import (
    format_rollback_detail as _format_rollback_detail,
)
from linux_agent.protocol_helpers import (
    is_valid_cmd_id as _is_valid_cmd_id,
)
from linux_agent.protocol_helpers import (
    read_boot_id as _read_boot_id,
)
from linux_agent.protocol_helpers import (
    read_mem_available_bytes as _read_mem_available_bytes,
)
from linux_agent.protocol_helpers import (
    sanitize_reason as _sanitize_reason,
)
from linux_agent.protocol_helpers import (
    validate_stage_artifact,
)
from linux_agent.slots import SlotBackend
from linux_agent.state import OtaTransaction, StateStore

__all__ = ["LinuxOtaAgent", "enroll_device"]

logger = logging.getLogger(__name__)

SelftestCallback = Callable[[], Any]
SafeWindowCallback = Callable[[], Any]


class LinuxOtaAgent:
    """Fleetforge `proto: 1` OTA lifecycle agent for generic Linux and Raspberry Pi A/B systems."""

    def __init__(
        self,
        config: LinuxAgentConfig,
        *,
        slots: SlotBackend,
        transport: MqttTransport,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
        boot_id_fn: Callable[[], str | None] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self.slots = slots
        self.transport = transport
        self.clock = clock or time.monotonic
        # Persist wall-clock timestamps so CrashTracker never compares monotonic uptimes across reboots.
        self.wall_clock = wall_clock or (clock if clock is not None else time.time)
        self.boot_id_fn = boot_id_fn or _read_boot_id
        self.sleep_fn = sleep_fn or time.sleep
        self.store = StateStore(config.state_dir)
        self.state = self.store.load_state(default_fw_version=config.fw_version)
        self._boot_monotonic = self.clock()
        self._min_free_heap: int | None = None
        self._selftest_cb: SelftestCallback | None = None
        self._safe_window_cb: SafeWindowCallback | None = None

    def ff_set_selftest(self, cb: SelftestCallback) -> None:
        """Register a sync or async self-test callback returning `bool` or `(bool, reason)`."""
        self._selftest_cb = cb

    def ff_set_safe_window_cb(self, cb: SafeWindowCallback) -> None:
        """Register a sync or async safe-window predicate (`True` = safe to reboot)."""
        self._safe_window_cb = cb

    def _topic(self, channel: str) -> str:
        return f"ff/v1/d/{self.config.device_id}/{channel}"

    def _download_path(self, cmd_id: str) -> Path:
        if not _is_valid_cmd_id(cmd_id):
            raise ValueError(f"invalid command id: {cmd_id!r}")
        state_root = self.config.state_dir.resolve()
        candidate = (state_root / f"download_{cmd_id}.bin").resolve()
        if candidate.parent != state_root or not candidate.is_relative_to(state_root):
            raise ValueError(f"command id escapes state_dir: {cmd_id!r}")
        return candidate

    def capabilities(self) -> list[str]:
        caps = ["ota", "apply", "cancel", "rollback", "reboot"]
        if self._selftest_cb is not None:
            caps.append("selftest")
        if self._safe_window_cb is not None:
            caps.append("safe_window")
        if self.config.require_signature:
            caps.append("sig")
        return caps

    def announce_payload(self, *, reset_reason: str = "poweron") -> dict[str, Any]:
        return build_announce_identity(
            self.config,
            fw_version=self.state.fw_version,
            rollback_capable=self.state.rollback_capable,
            capabilities=self.capabilities(),
            reset_reason=reset_reason,
            safe_mode=self.state.crash_tracker.safe_mode,
            secrets_rev=self.state.secrets_rev,
        )

    def heartbeat_payload(self) -> dict[str, Any]:
        free_heap = _read_mem_available_bytes()
        if free_heap is not None:
            if self._min_free_heap is None or free_heap < self._min_free_heap:
                self._min_free_heap = free_heap
        txn = self.state.transaction
        boot_ok = txn is None or txn.phase != "pending_verify"
        return {
            "fw_version": self.state.fw_version,
            "uptime_s": int(max(0.0, self.clock() - self._boot_monotonic)),
            "rssi": None,
            "free_heap": free_heap,
            "min_free_heap": self._min_free_heap,
            "largest_free_block": None,
            "boot_ok": boot_ok,
        }

    async def _publish(
        self,
        channel: str,
        payload: dict[str, Any],
        *,
        qos: int = 1,
        retain: bool = False,
    ) -> None:
        await self.transport.publish(self._topic(channel), _encode(payload), qos=qos, retain=retain)

    async def _publish_announce_and_presence(self, *, reset_reason: str = "poweron") -> None:
        await self._publish(
            "up/announce", self.announce_payload(reset_reason=reset_reason), retain=True
        )
        await self._publish("up/presence", {"proto": 1, "online": True}, retain=True)

    async def publish_heartbeat(self) -> None:
        await self._publish("up/hb", self.heartbeat_payload(), qos=1, retain=False)

    async def _publish_status(
        self,
        cmd_id: str,
        state: str,
        *,
        pct: int | None = None,
        detail: str | None = None,
        returned_to_slot: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "cmd_id": cmd_id,
            "state": state,
            "pct": pct,
            "detail": _bounded_detail(detail),
        }
        if returned_to_slot is not None:
            payload["returned_to_slot"] = returned_to_slot
        await self._publish("up/status", payload, qos=1, retain=True)

    async def _publish_ack(
        self,
        command_id: str,
        cmd_type: str | None,
        result: str,
        cmd_id: str | None,
        detail: str | None,
    ) -> None:
        payload: dict[str, Any] = {
            "id": command_id,
            "type": cmd_type,
            "result": result,
            "cmd_id": cmd_id,
            "detail": _bounded_detail(detail),
        }
        await self._publish("up/ack", payload, qos=1, retain=False)

    async def _is_safe_window(self) -> bool:
        if self._safe_window_cb is None:
            return True
        if inspect.iscoroutinefunction(self._safe_window_cb):
            return bool(await self._safe_window_cb())
        res = self._safe_window_cb()
        if inspect.isawaitable(res):
            return bool(await res)
        return bool(res)

    async def _run_selftest(self, timeout_s: float) -> tuple[bool, str | None]:
        cb = self._selftest_cb
        if cb is None:
            return True, None
        try:
            if inspect.iscoroutinefunction(cb):
                raw = await asyncio.wait_for(cb(), timeout=timeout_s)
            else:
                raw = await asyncio.wait_for(asyncio.to_thread(cb), timeout=timeout_s)
                if inspect.isawaitable(raw):
                    raw = await asyncio.wait_for(raw, timeout=timeout_s)
        except TimeoutError:
            return False, "selftest timed out"
        except Exception as exc:  # noqa: BLE001 - isolate user selftest callback exceptions
            return False, f"selftest failed: {type(exc).__name__}"

        if isinstance(raw, tuple) and len(raw) == 2:
            passed, reason = bool(raw[0]), raw[1]
            if passed:
                return True, None
            msg = str(reason) if reason else "callback returned false"
            return False, f"selftest failed: {_sanitize_reason(msg)}"
        if bool(raw):
            return True, None
        return False, "selftest failed: callback returned false"

    async def _latch_rollback(
        self,
        txn: OtaTransaction,
        *,
        reason: str,
        detail_head: str,
        publish_rolling_back: bool,
        reboot: bool,
        record_crash: bool,
    ) -> None:
        self.slots.rollback_to(txn.from_slot)
        self.state.fw_version = txn.from_version
        self.state.returnable_slot = None
        self.state.returnable_version = None
        txn.phase = "rolled_back"
        txn.reason = reason
        txn.returned_to_slot = txn.from_slot
        if record_crash:
            self.state.crash_tracker.record_crash(
                self.wall_clock(),
                threshold=self.config.safe_mode_crash_threshold,
                window_s=self.config.safe_mode_window_s,
            )
        self.store.save_state(self.state)

        if publish_rolling_back:
            await self._publish_status(txn.cmd_id, "rolling_back")
        await self._publish_status(
            txn.cmd_id,
            "rolled_back",
            detail=_format_rollback_detail(detail_head, txn.from_slot),
            returned_to_slot=txn.from_slot,
        )
        if reboot:
            if await self._is_safe_window():
                self.slots.request_reboot(tryboot=False)
            else:
                self.state.deferred_reboot = True
                self.state.deferred_reboot_clear_safe_mode = False
                self.store.save_state(self.state)

    async def on_boot(self, *, reset_reason: str = "poweron") -> None:
        """Run boot-time verification, crash-loop detection, announce, and self-test confirm."""
        txn = self.state.transaction
        if txn is not None and txn.phase == "rolling_back":
            target_slot = txn.returned_to_slot or txn.from_slot
            active = self.slots.active_slot()
            if active == target_slot:
                if txn.returned_to_version is not None:
                    self.state.fw_version = txn.returned_to_version
                txn.phase = "rolled_back"
                self.store.save_state(self.state)
                await self._publish_announce_and_presence(reset_reason=reset_reason)
                await self._publish_status(
                    txn.cmd_id,
                    "rolled_back",
                    detail=_format_rollback_detail(
                        txn.reason or "rolled back by command", target_slot
                    ),
                    returned_to_slot=target_slot,
                )
                return
            await self._publish_announce_and_presence(reset_reason=reset_reason)
            if await self._is_safe_window():
                self.slots.request_reboot(tryboot=False)
            return
        if txn is not None and txn.phase == "pending_verify":
            active = self.slots.active_slot()
            if active == txn.from_slot:
                await self._publish_announce_and_presence(reset_reason=reset_reason)
                await self._latch_rollback(
                    txn,
                    reason="bootloader_fallback",
                    detail_head="bootloader fallback",
                    publish_rolling_back=False,
                    reboot=False,
                    record_crash=True,
                )
                return
            current_boot_id = self.boot_id_fn()
            same_healthy_boot = (
                txn.pending_boot_id is not None
                and current_boot_id is not None
                and txn.pending_boot_id == current_boot_id
                and reset_reason not in _CRASH_RESET_REASONS
                and txn.pending_boot_attempts < _MAX_SAME_BOOT_VERIFY_ATTEMPTS
            )
            if txn.pending_boot_attempts >= 1 and not same_healthy_boot:
                await self._publish_announce_and_presence(reset_reason=reset_reason)
                await self._latch_rollback(
                    txn,
                    reason="boot_aborted",
                    detail_head="boot aborted",
                    publish_rolling_back=True,
                    reboot=True,
                    record_crash=True,
                )
                return

            now_wall = self.wall_clock()
            if txn.deadline_epoch is None or not same_healthy_boot:
                txn.deadline_epoch = now_wall + txn.confirm_timeout_s
            txn.pending_boot_attempts += 1
            txn.pending_boot_id = current_boot_id
            self.state.rollback_capable = True
            self.state.fw_version = txn.to_version
            self.store.save_state(self.state)

            await self._publish_announce_and_presence(reset_reason=reset_reason)
            await self._publish_status(txn.cmd_id, "confirming")

            remaining = max(0.001, min(txn.confirm_timeout_s, txn.deadline_epoch - now_wall))
            mono_deadline = self.clock() + remaining
            has_selftest = self._selftest_cb is not None
            passed, failure_head = await self._run_selftest(remaining)
            if passed and self.clock() > mono_deadline:
                passed = False
                failure_head = "selftest timed out" if has_selftest else "confirm timed out"

            if not passed:
                head = failure_head or "selftest failed"
                await self._latch_rollback(
                    txn,
                    reason=_sanitize_reason(head),
                    detail_head=head,
                    publish_rolling_back=True,
                    reboot=True,
                    record_crash=True,
                )
                return

            self.slots.mark_valid(txn.to_slot)
            self.state.fw_version = txn.to_version
            self.state.returnable_slot = txn.from_slot
            self.state.returnable_version = txn.from_version
            self.state.crash_tracker.clear_safe_mode()
            txn.phase = "confirmed"
            txn.reason = "selftest passed" if has_selftest else None
            self.store.save_state(self.state)
            await self._publish_status(
                txn.cmd_id,
                "confirmed",
                pct=100,
                detail="selftest passed" if has_selftest else None,
            )
            return

        if reset_reason in _CRASH_RESET_REASONS:
            self.state.crash_tracker.record_crash(
                self.wall_clock(),
                threshold=self.config.safe_mode_crash_threshold,
                window_s=self.config.safe_mode_window_s,
            )
            self.store.save_state(self.state)
        await self._publish_announce_and_presence(reset_reason=reset_reason)

    async def handle_message(self, topic: str, raw_payload: bytes) -> None:
        """Dispatch an inbound MQTT message (`dn/cmd` or `dn/cfg`)."""
        if topic == self._topic("dn/cfg"):
            self._handle_cfg(raw_payload)
            return
        if topic == self._topic("dn/cmd"):
            await self.handle_command(raw_payload)

    def _handle_cfg(self, raw_payload: bytes) -> None:
        try:
            body = json.loads(raw_payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(body, dict):
            return
        changed = False
        if isinstance(body.get("stay_awake"), bool):
            self.state.stay_awake = body["stay_awake"]
            changed = True
        raw_rev = body.get("secrets_rev")
        if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) and raw_rev >= 0:
            # Do not claim secrets_rev in up/announce until /v1/device-secrets sync is implemented.
            logger.debug("ignoring dn/cfg secrets_rev=%d (secrets pull not implemented)", raw_rev)
        if changed:
            self.store.save_state(self.state)

    async def handle_command(self, raw_payload: bytes) -> None:
        """Decode, deduplicate, and execute a `dn/cmd` command safely."""
        try:
            body = json.loads(raw_payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.info("ignoring undecodable dn/cmd payload (%d bytes)", len(raw_payload))
            return
        if not isinstance(body, dict):
            return
        command_id = body.get("id")
        if not isinstance(command_id, str) or not _is_valid_cmd_id(command_id):
            logger.warning("ignoring dn/cmd with invalid id")
            return
        if self.state.has_seen(command_id):
            return
        self.state.remember_cmd_id(command_id)
        self.store.save_state(self.state)

        kind = body.get("type")
        if kind == "stage":
            await self._handle_stage(command_id, body)
        elif kind == "apply":
            await self._handle_apply(command_id, body)
        elif kind == "cancel":
            await self._handle_cancel(command_id, body)
        elif kind == "rollback":
            await self._handle_rollback(command_id)
        elif kind == "reboot":
            await self._handle_reboot(command_id)
        else:
            await self._publish_ack(
                command_id,
                kind if isinstance(kind, str) else None,
                "refused",
                None,
                "not implemented",
            )

    async def _handle_stage(self, cmd_id: str, body: dict[str, Any]) -> None:
        current_txn = self.state.transaction
        if current_txn is not None and current_txn.is_in_flight:
            await self._publish_status(
                cmd_id,
                "failed",
                detail="an update transaction is already in progress",
            )
            return

        validated = validate_stage_artifact(self.config, body)
        if len(validated) == 2:
            await self._publish_status(cmd_id, "failed", detail=validated[1])
            return

        url, expected_sha, size, version, sig, apply_mode, timeout_s = validated
        from_slot = self.slots.active_slot()
        to_slot = self.slots.inactive_slot()
        txn = OtaTransaction(
            cmd_id=cmd_id,
            from_slot=from_slot,
            to_slot=to_slot,
            from_version=self.state.fw_version,
            to_version=version,
            sha256=expected_sha,
            phase="staging",
            confirm_timeout_s=timeout_s,
            apply_mode=apply_mode,
        )
        self.state.transaction = txn
        self.store.save_state(self.state)
        await self._publish_status(cmd_id, "staging")

        txn.phase = "downloading"
        self.store.save_state(self.state)
        await self._publish_status(cmd_id, "downloading", pct=0)

        download_path = self._download_path(cmd_id)
        try:
            await asyncio.to_thread(
                download_with_range_resume,
                url,
                download_path,
                expected_size=size,
                expected_sha256=expected_sha,
                ca_cert_path=self.config.ca_cert_path,
                client_cert_path=self.config.client_cert_path,
                client_key_path=self.config.client_key_path,
                timeout_s=self.config.download_timeout_s,
                max_retries=self.config.download_max_retries,
                backoff_base_s=self.config.backoff_base_s,
                allow_http=self.config.allow_http,
                sleep_fn=self.sleep_fn,
            )
        except DownloadError as exc:
            download_path.unlink(missing_ok=True)
            txn.phase = "failed"
            txn.reason = str(exc)
            self.store.save_state(self.state)
            await self._publish_status(cmd_id, "failed", detail=str(exc))
            return

        txn.phase = "verifying"
        self.store.save_state(self.state)
        await self._publish_status(cmd_id, "verifying")

        disk_sha = sha256_file(download_path)
        sig_ok, sig_err = verify_digest(
            disk_sha,
            sig,
            self.config.signing_pubkeys_pem,
            require_signature=self.config.require_signature,
        )
        if disk_sha != expected_sha or not sig_ok:
            download_path.unlink(missing_ok=True)
            reason = (
                "sha256 mismatch" if disk_sha != expected_sha else (sig_err or "signature invalid")
            )
            txn.phase = "failed"
            txn.reason = reason
            self.store.save_state(self.state)
            await self._publish_status(cmd_id, "failed", detail=reason)
            return

        self.slots.write_slot(to_slot, download_path)
        download_path.unlink(missing_ok=True)
        slot_sha = self.slots.read_slot_sha256(to_slot)
        if slot_sha != expected_sha:
            txn.phase = "failed"
            txn.reason = "slot readback sha256 mismatch"
            self.store.save_state(self.state)
            await self._publish_status(cmd_id, "failed", detail=txn.reason)
            return

        txn.phase = "staged"
        self.store.save_state(self.state)
        await self._publish_status(cmd_id, "staged", pct=100)

        if apply_mode == "on_command":
            return
        if not await self._is_safe_window():
            txn.phase = "awaiting_safe_window"
            self.store.save_state(self.state)
            await self._publish_status(
                cmd_id,
                "awaiting_safe_window",
                pct=100,
                detail="apply waits for a safe window",
            )
            return
        await self._apply_transaction(txn, reboot_cmd_id=cmd_id)

    async def _apply_transaction(self, txn: OtaTransaction, *, reboot_cmd_id: str) -> None:
        txn.phase = "applying"
        self.store.save_state(self.state)
        await self._publish_status(txn.cmd_id, "applying")

        self.slots.stage_pending_boot(txn.to_slot, version=txn.to_version, sha256=txn.sha256)
        txn.phase = "rebooting"
        self.state.last_reboot_cmd_id = reboot_cmd_id
        self.store.save_state(self.state)
        await self._publish_status(txn.cmd_id, "rebooting")

        txn.phase = "pending_verify"
        txn.pending_boot_attempts = 0
        self.store.save_state(self.state)
        self.slots.request_reboot(tryboot=True)

    async def _handle_apply(self, command_id: str, body: dict[str, Any]) -> None:
        target_cmd_id = body.get("cmd_id")
        if not isinstance(target_cmd_id, str) or not target_cmd_id:
            await self._publish_ack(command_id, "apply", "refused", None, "cmd_id missing")
            return
        txn = self.state.transaction
        if txn is not None and txn.cmd_id == target_cmd_id:
            if txn.phase in {"staged", "awaiting_safe_window"}:
                if not await self._is_safe_window():
                    txn.phase = "awaiting_safe_window"
                    self.store.save_state(self.state)
                    await self._publish_ack(command_id, "apply", "deferred", target_cmd_id, None)
                    await self._publish_status(
                        target_cmd_id,
                        "awaiting_safe_window",
                        pct=100,
                        detail="apply waits for a safe window",
                    )
                    return
                await self._publish_ack(command_id, "apply", "accepted", target_cmd_id, None)
                await self._apply_transaction(txn, reboot_cmd_id=command_id)
                return
            if txn.phase == "pending_verify":
                await self._publish_ack(command_id, "apply", "accepted", target_cmd_id, None)
                return
        await self._publish_ack(
            command_id, "apply", "refused", None, "nothing staged for this cmd_id"
        )

    async def _handle_cancel(self, command_id: str, body: dict[str, Any]) -> None:
        target_cmd_id = body.get("cmd_id")
        if not isinstance(target_cmd_id, str) or not _is_valid_cmd_id(target_cmd_id):
            await self._publish_ack(command_id, "cancel", "refused", None, "cmd_id invalid")
            return
        txn = self.state.transaction
        if txn is None or txn.cmd_id != target_cmd_id or txn.phase not in _STAGING_CANCEL_PHASES:
            await self._publish_ack(
                command_id, "cancel", "refused", None, "nothing to cancel for this cmd_id"
            )
            return
        txn.phase = "cancelled"
        txn.reason = "cancelled by command"
        self.store.save_state(self.state)
        self._download_path(target_cmd_id).unlink(missing_ok=True)
        await self._publish_ack(command_id, "cancel", "accepted", target_cmd_id, None)
        await self._publish_status(target_cmd_id, "cancelled")

    async def _execute_command_rollback(
        self,
        *,
        txn_id: str,
        target_slot: str,
        target_version: str,
        reboot_cmd_id: str,
    ) -> None:
        prev_slot = self.slots.active_slot()
        prev_version = self.state.fw_version
        self.slots.rollback_to(target_slot)
        self.state.returnable_slot = None
        self.state.returnable_version = None
        self.state.last_reboot_cmd_id = reboot_cmd_id
        self.state.deferred_rollback_cmd_id = None
        if self.state.transaction is not None and self.state.transaction.cmd_id == txn_id:
            txn = self.state.transaction
            txn.phase = "rolling_back"
            txn.reason = "rolled back by command"
            txn.returned_to_slot = target_slot
            txn.returned_to_version = target_version
        else:
            self.state.transaction = OtaTransaction(
                cmd_id=txn_id,
                from_slot=prev_slot,
                to_slot=target_slot,
                from_version=prev_version,
                to_version=target_version,
                sha256="",
                phase="rolling_back",
                reason="rolled back by command",
                returned_to_slot=target_slot,
                returned_to_version=target_version,
            )
        self.store.save_state(self.state)
        await self._publish_status(txn_id, "rolling_back")
        self.slots.request_reboot(tryboot=False)

    async def _handle_rollback(self, command_id: str) -> None:
        txn = self.state.transaction
        if txn is not None and txn.phase in (_PRE_REBOOT_BUSY_PHASES | {"rolling_back"}):
            detail = (
                "cancel first"
                if txn.phase in _STAGING_CANCEL_PHASES
                else "an update is in progress"
            )
            await self._publish_ack(command_id, "rollback", "refused", txn.cmd_id, detail)
            return
        if txn is not None and txn.phase == "pending_verify":
            target_slot, target_version, rb_txn_id = txn.from_slot, txn.from_version, txn.cmd_id
        elif self.state.returnable_slot is not None and self.state.returnable_version is not None:
            target_slot = self.state.returnable_slot
            target_version = self.state.returnable_version
            rb_txn_id = command_id
        else:
            await self._publish_ack(
                command_id, "rollback", "refused", None, "no confirmed image to return to"
            )
            return

        if not await self._is_safe_window():
            self.state.deferred_rollback_cmd_id = rb_txn_id
            self.store.save_state(self.state)
            await self._publish_ack(command_id, "rollback", "deferred", rb_txn_id, None)
            await self._publish_status(
                rb_txn_id,
                "awaiting_safe_window",
                detail="rollback waits for a safe window",
            )
            return

        await self._publish_ack(command_id, "rollback", "accepted", rb_txn_id, None)
        await self._execute_command_rollback(
            txn_id=rb_txn_id,
            target_slot=target_slot,
            target_version=target_version,
            reboot_cmd_id=command_id,
        )

    async def _handle_reboot(self, command_id: str) -> None:
        txn = self.state.transaction
        if txn is not None and txn.phase in _PRE_REBOOT_BUSY_PHASES:
            await self._publish_ack(
                command_id, "reboot", "refused", txn.cmd_id, "an update is in progress"
            )
            return
        if txn is not None and txn.phase == "pending_verify":
            await self._publish_ack(
                command_id,
                "reboot",
                "refused",
                txn.cmd_id,
                "the running image is not confirmed yet",
            )
            return
        if not await self._is_safe_window():
            self.state.last_reboot_cmd_id = command_id
            self.state.deferred_reboot = True
            self.state.deferred_reboot_clear_safe_mode = True
            self.store.save_state(self.state)
            await self._publish_ack(command_id, "reboot", "deferred", None, None)
            return
        self.state.crash_tracker.clear_safe_mode()
        self.state.last_reboot_cmd_id = command_id
        self.state.deferred_reboot = False
        self.state.deferred_reboot_clear_safe_mode = False
        self.store.save_state(self.state)
        await self._publish_ack(command_id, "reboot", "accepted", None, None)
        self.slots.request_reboot(tryboot=False)

    async def release_if_safe(self) -> None:
        """Advance deferred `apply`, `rollback`, or `reboot` once safe window opens."""
        if not await self._is_safe_window():
            return
        txn = self.state.transaction
        if txn is not None and txn.phase == "awaiting_safe_window":
            await self._apply_transaction(txn, reboot_cmd_id=txn.cmd_id)
            return
        if self.state.deferred_rollback_cmd_id is not None:
            rb_id = self.state.deferred_rollback_cmd_id
            if txn is not None and txn.phase == "pending_verify":
                await self._execute_command_rollback(
                    txn_id=rb_id,
                    target_slot=txn.from_slot,
                    target_version=txn.from_version,
                    reboot_cmd_id=rb_id,
                )
            elif self.state.returnable_slot and self.state.returnable_version:
                await self._execute_command_rollback(
                    txn_id=rb_id,
                    target_slot=self.state.returnable_slot,
                    target_version=self.state.returnable_version,
                    reboot_cmd_id=rb_id,
                )
            return
        if self.state.deferred_reboot:
            clear_safe = self.state.deferred_reboot_clear_safe_mode
            self.state.deferred_reboot = False
            self.state.deferred_reboot_clear_safe_mode = False
            if clear_safe:
                self.state.crash_tracker.clear_safe_mode()
            self.store.save_state(self.state)
            self.slots.request_reboot(tryboot=False)

    async def run(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        reset_reason: str = "poweron",
        reconnect_base_s: float = 1.0,
        reconnect_max_s: float = 30.0,
    ) -> None:
        """Connect to MQTT with in-process reconnect, run boot verify once, and loop until stop."""
        stop = stop_event or asyncio.Event()
        boot_handled = False
        backoff_s = max(0.001, reconnect_base_s)

        while not stop.is_set():
            connected = False
            try:
                await self.transport.connect()
                connected = True
                backoff_s = max(0.001, reconnect_base_s)
                await self.transport.subscribe(self._topic("dn/#"), qos=1)
                if not boot_handled:
                    await self.on_boot(reset_reason=reset_reason)
                    boot_handled = True
                else:
                    await self._publish_announce_and_presence(reset_reason=reset_reason)
                await self.publish_heartbeat()

                async def _ticker() -> None:
                    while not stop.is_set():
                        await asyncio.sleep(float(self.config.hb_s))
                        if stop.is_set():
                            break
                        await self.release_if_safe()
                        await self.publish_heartbeat()

                ticker_task = asyncio.create_task(_ticker())
                try:
                    async for msg in self.transport.messages():
                        if stop.is_set():
                            break
                        await self.handle_message(msg.topic, msg.payload)
                finally:
                    ticker_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await ticker_task
                # Clean stream exhaustion (or stop requested) exits without looping.
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect on transient broker/socket errors without restarting process
                if stop.is_set():
                    break
                logger.warning(
                    "MQTT session lost (%s); reconnecting in %.2fs", type(exc).__name__, backoff_s
                )
            finally:
                if connected:
                    if stop.is_set():
                        with contextlib.suppress(Exception):
                            await self._publish(
                                "up/presence", {"proto": 1, "online": False}, retain=True
                            )
                    with contextlib.suppress(Exception):
                        await self.transport.disconnect()
            if stop.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=backoff_s)
            backoff_s = min(reconnect_max_s, backoff_s * 2.0)
