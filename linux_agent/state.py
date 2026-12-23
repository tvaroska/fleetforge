"""Atomic `0600` JSON persistence for OTA transactions, crash windows, and credentials."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from linux_agent.config import ensure_private_dir

VALID_TXN_PHASES = frozenset(
    {
        "staging",
        "downloading",
        "verifying",
        "staged",
        "awaiting_safe_window",
        "applying",
        "rebooting",
        "pending_verify",
        "confirmed",
        "rolling_back",
        "rolled_back",
        "failed",
        "cancelled",
    }
)

IN_FLIGHT_PHASES = frozenset(
    {
        "staging",
        "downloading",
        "verifying",
        "staged",
        "awaiting_safe_window",
        "applying",
        "rebooting",
        "pending_verify",
        "rolling_back",
    }
)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Write `data` to `path` via temp file, `fsync`, and atomic `os.replace`."""
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    """Serialize `payload` as formatted JSON and atomically replace `path`."""
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(path, encoded, mode=mode)


@dataclass(slots=True)
class OtaTransaction:
    """Durable state for an active or completed OTA update transaction."""

    cmd_id: str
    from_slot: str
    to_slot: str
    from_version: str
    to_version: str
    sha256: str
    phase: str
    confirm_timeout_s: float = 300.0
    pending_boot_attempts: int = 0
    pending_boot_id: str | None = None
    deadline_epoch: float | None = None
    reason: str | None = None
    returned_to_slot: str | None = None
    returned_to_version: str | None = None
    apply_mode: str = "auto"

    def __post_init__(self) -> None:
        if self.phase not in VALID_TXN_PHASES:
            raise ValueError(f"invalid transaction phase: {self.phase!r}")

    @property
    def is_in_flight(self) -> bool:
        return self.phase in IN_FLIGHT_PHASES

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OtaTransaction:
        return cls(
            cmd_id=str(raw["cmd_id"]),
            from_slot=str(raw["from_slot"]),
            to_slot=str(raw["to_slot"]),
            from_version=str(raw["from_version"]),
            to_version=str(raw["to_version"]),
            sha256=str(raw["sha256"]),
            phase=str(raw["phase"]),
            confirm_timeout_s=float(raw.get("confirm_timeout_s", 300.0)),
            pending_boot_attempts=int(raw.get("pending_boot_attempts", 0)),
            pending_boot_id=(
                str(raw["pending_boot_id"]) if raw.get("pending_boot_id") is not None else None
            ),
            deadline_epoch=(
                float(raw["deadline_epoch"]) if raw.get("deadline_epoch") is not None else None
            ),
            reason=str(raw["reason"]) if raw.get("reason") is not None else None,
            returned_to_slot=(
                str(raw["returned_to_slot"]) if raw.get("returned_to_slot") is not None else None
            ),
            returned_to_version=(
                str(raw["returned_to_version"])
                if raw.get("returned_to_version") is not None
                else None
            ),
            apply_mode=str(raw.get("apply_mode", "auto")),
        )


@dataclass(slots=True)
class CrashTracker:
    """Tracks rapid crash/unconfirmed boots inside a sliding window for safe_mode."""

    timestamps: list[float] = field(default_factory=list)
    safe_mode: bool = False

    def record_crash(self, now: float, *, threshold: int = 3, window_s: int = 60) -> bool:
        """Record a crash timestamp and latch `safe_mode` when threshold is met."""
        cutoff = now - window_s
        # Also drop timestamps ahead of `now` (e.g. clock step backwards) so stale entries cannot latch.
        self.timestamps = [ts for ts in self.timestamps if cutoff <= ts <= now]
        self.timestamps.append(now)
        if len(self.timestamps) >= threshold:
            self.safe_mode = True
        return self.safe_mode

    def clear_safe_mode(self) -> None:
        self.timestamps.clear()
        self.safe_mode = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> CrashTracker:
        if not raw:
            return cls()
        raw_ts = raw.get("timestamps", [])
        timestamps = [float(item) for item in raw_ts if isinstance(item, int | float)]
        return cls(timestamps=timestamps, safe_mode=bool(raw.get("safe_mode", False)))


@dataclass(frozen=True, slots=True)
class AgentCredentials:
    """Per-device broker credential returned by `POST /v1/enroll`."""

    device_id: str
    mqtt_username: str
    mqtt_password: str = field(repr=False)

    def to_dict(self) -> dict[str, str]:
        return {
            "device_id": self.device_id,
            "mqtt_username": self.mqtt_username,
            "mqtt_password": self.mqtt_password,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AgentCredentials:
        return cls(
            device_id=str(raw["device_id"]),
            mqtt_username=str(raw["mqtt_username"]),
            mqtt_password=str(raw["mqtt_password"]),
        )


@dataclass(slots=True)
class AgentPersistentState:
    """Full persistent agent state across restarts and power cycles."""

    fw_version: str
    transaction: OtaTransaction | None = None
    seen_cmd_ids: list[str] = field(default_factory=list)
    last_reboot_cmd_id: str | None = None
    crash_tracker: CrashTracker = field(default_factory=CrashTracker)
    rollback_capable: bool | None = None
    returnable_slot: str | None = None
    returnable_version: str | None = None
    secrets_rev: int | None = None
    stay_awake: bool = False
    deferred_rollback_cmd_id: str | None = None
    deferred_reboot: bool = False
    deferred_reboot_clear_safe_mode: bool = False

    def remember_cmd_id(self, cmd_id: str, *, cap: int = 64) -> None:
        if cmd_id in self.seen_cmd_ids:
            return
        self.seen_cmd_ids.append(cmd_id)
        if len(self.seen_cmd_ids) > cap:
            self.seen_cmd_ids = self.seen_cmd_ids[-cap:]

    def has_seen(self, cmd_id: str) -> bool:
        return cmd_id in self.seen_cmd_ids or cmd_id == self.last_reboot_cmd_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "fw_version": self.fw_version,
            "transaction": asdict(self.transaction) if self.transaction is not None else None,
            "seen_cmd_ids": list(self.seen_cmd_ids),
            "last_reboot_cmd_id": self.last_reboot_cmd_id,
            "crash_tracker": {
                "timestamps": list(self.crash_tracker.timestamps),
                "safe_mode": self.crash_tracker.safe_mode,
            },
            "rollback_capable": self.rollback_capable,
            "returnable_slot": self.returnable_slot,
            "returnable_version": self.returnable_version,
            "secrets_rev": self.secrets_rev,
            "stay_awake": self.stay_awake,
            "deferred_rollback_cmd_id": self.deferred_rollback_cmd_id,
            "deferred_reboot": self.deferred_reboot,
            "deferred_reboot_clear_safe_mode": self.deferred_reboot_clear_safe_mode,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, default_fw_version: str) -> AgentPersistentState:
        raw_txn = raw.get("transaction")
        txn = OtaTransaction.from_dict(raw_txn) if isinstance(raw_txn, dict) else None
        raw_seen = raw.get("seen_cmd_ids", [])
        seen = [str(item) for item in raw_seen if isinstance(item, str)]
        raw_rc = raw.get("rollback_capable")
        rollback_capable = raw_rc if isinstance(raw_rc, bool) else None
        raw_sr = raw.get("secrets_rev")
        secrets_rev = raw_sr if isinstance(raw_sr, int) and not isinstance(raw_sr, bool) else None
        return cls(
            fw_version=str(raw.get("fw_version") or default_fw_version),
            transaction=txn,
            seen_cmd_ids=seen,
            last_reboot_cmd_id=(
                str(raw["last_reboot_cmd_id"])
                if raw.get("last_reboot_cmd_id") is not None
                else None
            ),
            crash_tracker=CrashTracker.from_dict(
                raw.get("crash_tracker") if isinstance(raw.get("crash_tracker"), dict) else None
            ),
            rollback_capable=rollback_capable,
            returnable_slot=(
                str(raw["returnable_slot"]) if raw.get("returnable_slot") is not None else None
            ),
            returnable_version=(
                str(raw["returnable_version"])
                if raw.get("returnable_version") is not None
                else None
            ),
            secrets_rev=secrets_rev,
            stay_awake=bool(raw.get("stay_awake", False)),
            deferred_rollback_cmd_id=(
                str(raw["deferred_rollback_cmd_id"])
                if raw.get("deferred_rollback_cmd_id") is not None
                else None
            ),
            deferred_reboot=bool(raw.get("deferred_reboot", False)),
            deferred_reboot_clear_safe_mode=bool(raw.get("deferred_reboot_clear_safe_mode", False)),
        )


class StateStore:
    """Atomic `0600` persistence manager rooted in `state_dir`."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = ensure_private_dir(state_dir)
        self.state_path = self.state_dir / "agent_state.json"
        self.credentials_path = self.state_dir / "credentials.json"

    def load_state(self, *, default_fw_version: str) -> AgentPersistentState:
        if not self.state_path.exists():
            return AgentPersistentState(fw_version=default_fw_version)
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"corrupt state file: {self.state_path}")
        return AgentPersistentState.from_dict(raw, default_fw_version=default_fw_version)

    def save_state(self, state: AgentPersistentState) -> None:
        atomic_write_json(self.state_path, state.to_dict(), mode=0o600)

    def load_credentials(self) -> AgentCredentials | None:
        if not self.credentials_path.exists():
            return None
        raw = json.loads(self.credentials_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"corrupt credentials file: {self.credentials_path}")
        return AgentCredentials.from_dict(raw)

    def save_credentials(self, creds: AgentCredentials) -> None:
        atomic_write_json(self.credentials_path, creds.to_dict(), mode=0o600)
