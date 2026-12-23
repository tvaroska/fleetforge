"""Pure wire-encoding, validation, and `/proc` probe helpers for `linux_agent`."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from linux_agent.config import LinuxAgentConfig
from linux_agent.crypto import verify_digest

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CMD_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,63}$")
CRASH_RESET_REASONS = frozenset({"panic", "int_wdt", "task_wdt", "wdt", "crash"})
MAX_SAME_BOOT_VERIFY_ATTEMPTS = 3
MAX_DETAIL_BYTES = 63
STAGING_CANCEL_PHASES = frozenset(
    {"staging", "downloading", "verifying", "staged", "awaiting_safe_window"}
)
PRE_REBOOT_BUSY_PHASES = frozenset(
    {
        "staging",
        "downloading",
        "verifying",
        "staged",
        "awaiting_safe_window",
        "applying",
        "rebooting",
    }
)


def encode_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sanitize_reason(text: str | None) -> str:
    if not text:
        return "unspecified"
    cleaned = "".join(ch if 0x20 <= ord(ch) <= 0x7E and ch != ";" else " " for ch in text)
    compact = " ".join(cleaned.split())
    return compact or "unspecified"


def bounded_detail(text: str | None) -> str | None:
    if text is None:
        return None
    cleaned = "".join(ch if 0x20 <= ord(ch) <= 0x7E else " " for ch in text).strip()
    if not cleaned:
        return None
    encoded = cleaned.encode("ascii", errors="ignore")
    if len(encoded) <= MAX_DETAIL_BYTES:
        return encoded.decode("ascii")
    return encoded[:MAX_DETAIL_BYTES].decode("ascii").rstrip()


def format_rollback_detail(head: str, returned_to_slot: str) -> str:
    suffix = f"; returned to {returned_to_slot}"
    max_head = max(0, MAX_DETAIL_BYTES - len(suffix))
    clean_head = sanitize_reason(head)
    if len(clean_head) > max_head:
        clean_head = clean_head[:max_head].rstrip()
    return f"{clean_head}{suffix}"


def read_mem_available_bytes() -> int | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    try:
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) * 1024
    except OSError:
        return None
    return None


def read_boot_id() -> str | None:
    boot_id_path = Path("/proc/sys/kernel/random/boot_id")
    if not boot_id_path.is_file():
        return None
    try:
        value = boot_id_path.read_text(encoding="ascii", errors="ignore").strip()
        return value or None
    except OSError:
        return None


def is_valid_cmd_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and value not in {".", ".."}
        and CMD_ID_RE.fullmatch(value) is not None
    )


def validate_stage_artifact(
    config: LinuxAgentConfig, body: dict[str, Any]
) -> tuple[str, str, int, str, str | None, str, float] | tuple[None, str]:
    """Validate a `stage` command's `artifact` block and signature before downloading."""
    artifact = body.get("artifact")
    if not isinstance(artifact, dict):
        return None, "no artifact in command"
    url = artifact.get("url")
    expected_sha = artifact.get("sha256")
    size = artifact.get("size")
    version = artifact.get("version")
    sig = artifact.get("sig")
    if not isinstance(url, str) or not isinstance(expected_sha, str):
        return None, "artifact url/sha256 missing"
    if not SHA256_RE.fullmatch(expected_sha):
        return None, "artifact sha256 malformed"
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return None, "artifact size invalid"
    max_bytes = min(config.ota_slot_size, config.max_artifact_bytes)
    if size > max_bytes:
        return None, "artifact larger than the ota slot"
    if not isinstance(version, str) or not version:
        return None, "artifact version missing"
    if sig is not None and not isinstance(sig, str):
        return None, "artifact sig malformed"

    sig_ok, sig_err = verify_digest(
        expected_sha,
        sig,
        config.signing_pubkeys_pem,
        require_signature=config.require_signature,
    )
    if not sig_ok:
        return None, sig_err or "signature invalid"

    apply_mode = body.get("apply", "auto")
    if apply_mode not in {"auto", "on_command"}:
        apply_mode = "auto"
    raw_timeout = body.get("confirm_timeout_s")
    timeout_s = float(config.confirm_timeout_s)
    if isinstance(raw_timeout, int | float) and not isinstance(raw_timeout, bool):
        if raw_timeout > 0:
            timeout_s = min(float(raw_timeout), 3600.0)
    return (url, expected_sha, size, version, sig, apply_mode, timeout_s)
