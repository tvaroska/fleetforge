"""A/B slot storage Ports, Adapters and Contracts for generic Linux and Raspberry Pi tryboot."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from linux_agent.crypto import sha256_file
from linux_agent.state import atomic_write_bytes, atomic_write_json

SLOTS: tuple[str, str] = ("a", "b")


def _validate_slot(slot: str) -> str:
    if slot not in SLOTS:
        raise ValueError(f"slot must be one of {SLOTS}, got {slot!r}")
    return slot


def _other_slot(slot: str) -> str:
    _validate_slot(slot)
    return "b" if slot == "a" else "a"


def _stream_copy_atomic(src_path: Path, dest_path: Path, *, chunk_size: int = 65536) -> None:
    if dest_path.exists() and stat.S_ISBLK(dest_path.stat().st_mode):
        # Never os.replace() a block-device node; stream directly and fsync.
        with dest_path.open("r+b") as dst, src_path.open("rb") as src:
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        return
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_path.name}.", dir=str(dest_path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as dst, src_path.open("rb") as src:
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp_path, dest_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _swap_symlink(link_path: Path, target_path: Path) -> None:
    target_str = (
        target_path.name
        if target_path.parent.resolve() == link_path.parent.resolve()
        else str(target_path.resolve())
    )
    tmp_link = link_path.with_name(f".{link_path.name}.{os.getpid()}.tmp")
    tmp_link.unlink(missing_ok=True)
    os.symlink(target_str, tmp_link)
    os.replace(tmp_link, link_path)


class SlotBackend(Protocol):
    """Port for A/B slot image storage, boot state transitions, and reboot invocation."""

    slots: tuple[str, str]

    def active_slot(self) -> str: ...

    def inactive_slot(self) -> str: ...

    def slot_path(self, slot: str) -> Path: ...

    def write_slot(self, slot: str, image_path: Path) -> None: ...

    def read_slot_sha256(self, slot: str) -> str | None: ...

    def stage_pending_boot(self, slot: str, *, version: str, sha256: str) -> None: ...

    def boot_state(self) -> dict[str, Any]: ...

    def mark_valid(self, slot: str) -> None: ...

    def rollback_to(self, slot: str) -> None: ...

    def request_reboot(self, *, tryboot: bool) -> None: ...


class DirectorySlotBackend:
    """Generic Linux A/B file-backed slot adapter with atomic `current` symlink & `boot_state.json`."""

    slots: tuple[str, str] = SLOTS

    def __init__(
        self,
        base_dir: Path,
        *,
        slot_a_path: Path | None = None,
        slot_b_path: Path | None = None,
        reboot_fn: Callable[[bool], None] | None = None,
        initial_version: str = "0.1.0",
    ) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._slot_paths = {
            "a": slot_a_path or (self.base_dir / "slot_a.img"),
            "b": slot_b_path or (self.base_dir / "slot_b.img"),
        }
        self._boot_state_path = self.base_dir / "boot_state.json"
        self._current_link = self.base_dir / "current"
        self._reboot_fn = reboot_fn
        if not self._boot_state_path.exists():
            atomic_write_json(
                self._boot_state_path,
                {
                    "committed_slot": "a",
                    "booted_slot": "a",
                    "pending_slot": None,
                    "pending_version": None,
                    "pending_sha256": None,
                    "tryboot": False,
                    "confirmed_slots": {"a": {"version": initial_version, "sha256": None}},
                },
            )
            if not self._current_link.exists() and not self._current_link.is_symlink():
                _swap_symlink(self._current_link, self._slot_paths["a"])

    def _load(self) -> dict[str, Any]:
        raw = json.loads(self._boot_state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"corrupt boot state: {self._boot_state_path}")
        return raw

    def _save(self, data: dict[str, Any]) -> None:
        atomic_write_json(self._boot_state_path, data)

    def boot_state(self) -> dict[str, Any]:
        return self._load()

    def active_slot(self) -> str:
        return _validate_slot(str(self._load()["booted_slot"]))

    def inactive_slot(self) -> str:
        return _other_slot(self.active_slot())

    def slot_path(self, slot: str) -> Path:
        return self._slot_paths[_validate_slot(slot)]

    def write_slot(self, slot: str, image_path: Path) -> None:
        _stream_copy_atomic(image_path, self.slot_path(slot))

    def read_slot_sha256(self, slot: str) -> str | None:
        path = self.slot_path(slot)
        if not path.is_file():
            return None
        return sha256_file(path)

    def stage_pending_boot(self, slot: str, *, version: str, sha256: str) -> None:
        _validate_slot(slot)
        data = self._load()
        data["pending_slot"] = slot
        data["pending_version"] = version
        data["pending_sha256"] = sha256
        data["tryboot"] = True
        self._save(data)

    def mark_valid(self, slot: str) -> None:
        _validate_slot(slot)
        data = self._load()
        confirmed = data.get("confirmed_slots")
        if not isinstance(confirmed, dict):
            confirmed = {}
        confirmed[slot] = {
            "version": data.get("pending_version"),
            "sha256": data.get("pending_sha256") or self.read_slot_sha256(slot),
        }
        data["committed_slot"] = slot
        data["booted_slot"] = slot
        data["pending_slot"] = None
        data["pending_version"] = None
        data["pending_sha256"] = None
        data["tryboot"] = False
        data["confirmed_slots"] = confirmed
        self._save(data)
        _swap_symlink(self._current_link, self._slot_paths[slot])

    def rollback_to(self, slot: str) -> None:
        _validate_slot(slot)
        data = self._load()
        data["committed_slot"] = slot
        data["booted_slot"] = slot
        data["pending_slot"] = None
        data["pending_version"] = None
        data["pending_sha256"] = None
        data["tryboot"] = False
        self._save(data)
        _swap_symlink(self._current_link, self._slot_paths[slot])

    def simulate_hardware_fallback(self) -> str:
        """Simulate bootloader fallback to `committed_slot` when tryboot fails to confirm."""
        data = self._load()
        committed = _validate_slot(str(data["committed_slot"]))
        data["booted_slot"] = committed
        data["tryboot"] = False
        self._save(data)
        _swap_symlink(self._current_link, self._slot_paths[committed])
        return committed

    def request_reboot(self, *, tryboot: bool) -> None:
        data = self._load()
        if tryboot and data.get("tryboot") and data.get("pending_slot") in SLOTS:
            target = str(data["pending_slot"])
            data["booted_slot"] = target
            data["tryboot"] = False
            self._save(data)
            _swap_symlink(self._current_link, self._slot_paths[target])
        if self._reboot_fn is not None:
            self._reboot_fn(tryboot)


def _default_cmd_runner(argv: list[str]) -> int:
    completed = subprocess.run(argv, check=False)  # noqa: S603
    return completed.returncode


class RpiTrybootSlotBackend:
    """Raspberry Pi `tryboot` A/B slot adapter managing `autoboot.txt` and `reboot 0 tryboot`."""

    slots: tuple[str, str] = SLOTS

    def __init__(
        self,
        boot_dir: Path,
        *,
        slot_a_path: Path | None = None,
        slot_b_path: Path | None = None,
        slot_a_partition: int = 2,
        slot_b_partition: int = 3,
        cmd_runner: Callable[[list[str]], int] | None = None,
        active_slot_fn: Callable[[], str] | None = None,
        cmdline_path: Path = Path("/proc/cmdline"),
    ) -> None:
        self.boot_dir = boot_dir
        self.boot_dir.mkdir(parents=True, exist_ok=True)
        self.autoboot_path = self.boot_dir / "autoboot.txt"
        self._boot_state_path = self.boot_dir / "boot_state.json"
        self._slot_paths = {
            "a": slot_a_path or (self.boot_dir / "slot_a.img"),
            "b": slot_b_path or (self.boot_dir / "slot_b.img"),
        }
        if slot_a_partition == slot_b_partition or slot_a_partition < 1 or slot_b_partition < 1:
            raise ValueError("slot partitions must be distinct positive integers")
        self._partitions = {"a": slot_a_partition, "b": slot_b_partition}
        self._cmd_runner = cmd_runner or _default_cmd_runner
        self._active_slot_fn = active_slot_fn
        self._cmdline_path = cmdline_path
        if not self._boot_state_path.exists():
            atomic_write_json(
                self._boot_state_path,
                {
                    "committed_slot": "a",
                    "pending_slot": None,
                    "pending_version": None,
                    "pending_sha256": None,
                    "tryboot": False,
                },
            )
        if not self.autoboot_path.exists():
            self._write_autoboot(committed_slot="a", tryboot_slot=None)

    def _load(self) -> dict[str, Any]:
        raw = json.loads(self._boot_state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"corrupt boot state: {self._boot_state_path}")
        return raw

    def _save(self, data: dict[str, Any]) -> None:
        atomic_write_json(self._boot_state_path, data)

    def _write_autoboot(self, *, committed_slot: str, tryboot_slot: str | None) -> None:
        committed_part = self._partitions[_validate_slot(committed_slot)]
        lines = ["[all]", "tryboot_a_b=1", f"boot_partition={committed_part}"]
        if tryboot_slot is not None:
            tryboot_part = self._partitions[_validate_slot(tryboot_slot)]
            lines.extend(["", "[tryboot]", f"boot_partition={tryboot_part}"])
        content = "\n".join(lines) + "\n"
        atomic_write_bytes(self.autoboot_path, content.encode("ascii"), mode=0o644)

    def boot_state(self) -> dict[str, Any]:
        return self._load()

    @staticmethod
    def _partition_number_from_device(device: str) -> int | None:
        name = Path(device).name
        # mmcblk0p2, nvme0n1p3, loop0p2 use a 'p' separator; sda2/vda3 end in letter + digits.
        match = re.search(r"(?:p|[a-z])(\d+)$", name)
        return int(match.group(1)) if match else None

    def _resolve_root_device(self, root_arg: str) -> str | None:
        if root_arg.startswith("PARTUUID="):
            partuuid = root_arg.split("=", 1)[1].strip()
            if re.fullmatch(r"[A-Za-z0-9-]+", partuuid):
                by_uuid = Path("/dev/disk/by-partuuid") / partuuid
                if by_uuid.exists():
                    return str(by_uuid.resolve())
            if self._cmdline_path == Path("/proc/cmdline"):
                try:
                    proc = subprocess.run(
                        ["findmnt", "-n", "-o", "SOURCE", "/"],  # noqa: S607
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                    )
                    if proc.returncode == 0 and proc.stdout.strip():
                        return proc.stdout.strip().split("[", 1)[0]
                except (OSError, subprocess.TimeoutExpired):
                    return None
            return None
        if root_arg.startswith("/dev/"):
            return root_arg
        return None

    def active_slot(self) -> str:
        if self._active_slot_fn is not None:
            return _validate_slot(self._active_slot_fn())
        if self._cmdline_path.is_file():
            cmdline = self._cmdline_path.read_text(encoding="utf-8", errors="ignore")
            match = re.search(r"\broot=(\S+)", cmdline)
            if match:
                dev = self._resolve_root_device(match.group(1))
                part = self._partition_number_from_device(dev) if dev else None
                if part is not None:
                    for slot, configured_part in self._partitions.items():
                        if configured_part == part:
                            return slot
        data = self._load()
        if data.get("pending_slot") is not None:
            raise RuntimeError("cannot determine active root partition during pending tryboot")
        return _validate_slot(str(data["committed_slot"]))

    def inactive_slot(self) -> str:
        return _other_slot(self.active_slot())

    def slot_path(self, slot: str) -> Path:
        return self._slot_paths[_validate_slot(slot)]

    def write_slot(self, slot: str, image_path: Path) -> None:
        _stream_copy_atomic(image_path, self.slot_path(slot))

    def read_slot_sha256(self, slot: str) -> str | None:
        path = self.slot_path(slot)
        if not path.is_file():
            return None
        return sha256_file(path)

    def stage_pending_boot(self, slot: str, *, version: str, sha256: str) -> None:
        _validate_slot(slot)
        data = self._load()
        committed = _validate_slot(str(data["committed_slot"]))
        data["pending_slot"] = slot
        data["pending_version"] = version
        data["pending_sha256"] = sha256
        data["tryboot"] = True
        self._save(data)
        self._write_autoboot(committed_slot=committed, tryboot_slot=slot)

    def mark_valid(self, slot: str) -> None:
        _validate_slot(slot)
        data = self._load()
        data["committed_slot"] = slot
        data["pending_slot"] = None
        data["pending_version"] = None
        data["pending_sha256"] = None
        data["tryboot"] = False
        self._save(data)
        self._write_autoboot(committed_slot=slot, tryboot_slot=None)

    def rollback_to(self, slot: str) -> None:
        _validate_slot(slot)
        data = self._load()
        data["committed_slot"] = slot
        data["pending_slot"] = None
        data["pending_version"] = None
        data["pending_sha256"] = None
        data["tryboot"] = False
        self._save(data)
        self._write_autoboot(committed_slot=slot, tryboot_slot=None)

    def request_reboot(self, *, tryboot: bool) -> None:
        argv = ["reboot", "0 tryboot"] if tryboot else ["systemctl", "reboot"]
        rc = self._cmd_runner(argv)
        if rc != 0:
            raise RuntimeError(f"reboot command {argv!r} failed with exit code {rc}")
