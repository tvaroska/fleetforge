"""Opt-in MicroSurface v1 core contract, visual ETag hashing, and memory budget guard (`UI-1`, `UI-3`).

Pure domain module: never imports `fastapi` or `fleetforge.api`. Persistence Port and Adapters
live in `fleetforge.surface_store` (re-exported here for callers).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fleetforge.config import Settings

MICRO_SURFACE_VERSION = 1
ALLOWED_BLOCK_KINDS: frozenset[str] = frozenset({"row", "metric", "card"})
ALLOWED_SURFACE_VERBS: frozenset[str] = frozenset({"refresh", "done", "snooze", "ack", "view"})
SURFACE_LEVEL_VERBS: frozenset[str] = frozenset({"refresh", "view"})
ALLOWED_SOURCE_PROTOCOLS: frozenset[str] = frozenset({"micro_surface", "a2ui_v08", "a2ui_v10"})

MAX_BLOCKS = 24
MAX_SPARK_POINTS = 24
MIN_REFRESH_S = 10
MAX_REFRESH_S = 86_400
DEFAULT_REFRESH_S = 900
INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1

MAX_TITLE_LEN = 47
MAX_SUBTITLE_LEN = 47
MAX_ID_LEN = 36
MAX_LABEL_LEN = 95
MAX_VALUE_LEN = 127
MAX_META_LEN = 31
MAX_IDEM_KEY_LEN = 64

SURFACE_PUT_MAX_BYTES = 65_536
SURFACE_ACTION_MAX_BYTES = 16_384
MIN_SURFACES_API_MEMORY_MIB = 384
_MIB = 1024 * 1024
_CGROUP_UNBOUNDED_THRESHOLD = 1 << 50

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,35}$")
_IDEM_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


class SurfaceValidationError(ValueError):
    """Malformed MicroSurface payload or action arguments."""


class SurfaceNotFoundError(LookupError):
    """Requested device has no published surface."""


class SurfaceReadOnlyError(PermissionError):
    """Action attempted on a `ui_readonly=true` surface."""


class SurfaceStaleGenerationError(RuntimeError):
    """Action generation does not match the current surface generation."""

    def __init__(self, *, current_gen: int, current_etag: str) -> None:
        super().__init__(f"stale surface generation (current_gen={current_gen})")
        self.current_gen = current_gen
        self.current_etag = current_etag


class SurfaceActionDisallowedError(ValueError):
    """Action verb or target is not permitted on the current surface."""


@dataclass(frozen=True, slots=True)
class SurfaceBlock:
    """One semantic MicroSurface v1 block (`row`, `metric`, or `card`)."""

    kind: str
    id: str
    label: str
    value: str = ""
    meta: str = ""
    checked: bool = False
    verbs: tuple[str, ...] = ()
    spark: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SurfaceDocument:
    """Canonical MicroSurface v1 document independent of `gen` and `etag`."""

    title: str
    blocks: tuple[SurfaceBlock, ...]
    subtitle: str = ""
    refresh_s: int = DEFAULT_REFRESH_S
    ui_readonly: bool = False
    v: int = MICRO_SURFACE_VERSION


@dataclass(frozen=True, slots=True)
class SurfaceRecord:
    """Persisted device surface paired with generation and visual ETag."""

    device_id: str
    project_id: uuid.UUID
    gen: int
    etag: str
    document: SurfaceDocument
    source_protocol: str
    updated_by: str | None
    created_at: dt.datetime
    updated_at: dt.datetime
    changed: bool = False


@dataclass(frozen=True, slots=True)
class SurfaceActionRecord:
    """One device-originated action in the inbox."""

    id: uuid.UUID
    device_id: str
    project_id: uuid.UUID
    idem_key: str
    gen: int
    verb: str
    target: str
    params: dict[str, Any] | None
    created_at: dt.datetime
    acked_at: dt.datetime | None
    acked_by: str | None


@dataclass(frozen=True, slots=True)
class ActionSubmitResult:
    """Outcome of submitting a device action (`deduplicated=True` -> HTTP 200)."""

    action: SurfaceActionRecord
    deduplicated: bool


def _reject_controls(value: str, field_name: str) -> str:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise SurfaceValidationError(f"{field_name} must not contain control characters")
    return value


def _bounded_str(raw: Any, field_name: str, *, max_len: int, required: bool = False) -> str:
    if raw is None:
        if required:
            raise SurfaceValidationError(f"{field_name} is required")
        return ""
    if not isinstance(raw, str):
        raise SurfaceValidationError(f"{field_name} must be a string")
    cleaned = _reject_controls(raw.strip(), field_name)
    if required and not cleaned:
        raise SurfaceValidationError(f"{field_name} must not be empty")
    if len(cleaned) > max_len:
        raise SurfaceValidationError(f"{field_name} exceeds {max_len} characters")
    return cleaned


def _parse_block_verbs(raw: Any, block_id: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SurfaceValidationError(f"block {block_id!r} verbs must be a list")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or item not in ALLOWED_SURFACE_VERBS:
            raise SurfaceValidationError(f"unsupported verb {item!r} on block {block_id!r}")
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _parse_spark(raw: Any, block_id: str) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SurfaceValidationError(f"block {block_id!r} spark must be a list")
    if len(raw) > MAX_SPARK_POINTS:
        raise SurfaceValidationError(f"block {block_id!r} spark exceeds {MAX_SPARK_POINTS} samples")
    points: list[int] = []
    for sample in raw:
        if isinstance(sample, bool) or not isinstance(sample, (int, float)):
            raise SurfaceValidationError(f"block {block_id!r} spark sample must be numeric")
        if isinstance(sample, float) and not math.isfinite(sample):
            raise SurfaceValidationError(f"block {block_id!r} spark sample must be finite")
        rounded = round(sample)
        if rounded < INT32_MIN or rounded > INT32_MAX:
            raise SurfaceValidationError(f"block {block_id!r} spark sample out of int32 range")
        points.append(rounded)
    return tuple(points)


def _parse_block(raw: Any, seen_ids: set[str]) -> SurfaceBlock:
    if not isinstance(raw, Mapping):
        raise SurfaceValidationError("each block must be a JSON object")
    kind = _bounded_str(raw.get("kind"), "block.kind", max_len=16, required=True)
    if kind not in ALLOWED_BLOCK_KINDS:
        raise SurfaceValidationError(f"unsupported block kind {kind!r}")
    block_id = _bounded_str(raw.get("id"), "block.id", max_len=MAX_ID_LEN, required=True)
    if not _ID_PATTERN.fullmatch(block_id):
        raise SurfaceValidationError(f"invalid block id {block_id!r}")
    if block_id in seen_ids:
        raise SurfaceValidationError(f"duplicate block id {block_id!r}")
    seen_ids.add(block_id)

    label = _bounded_str(raw.get("label"), "block.label", max_len=MAX_LABEL_LEN, required=True)
    value = _bounded_str(raw.get("value"), "block.value", max_len=MAX_VALUE_LEN)
    meta = _bounded_str(raw.get("meta"), "block.meta", max_len=MAX_META_LEN)
    raw_checked = raw.get("checked", False)
    if not isinstance(raw_checked, bool):
        raise SurfaceValidationError(f"block {block_id!r} checked must be a boolean")
    verbs = _parse_block_verbs(raw.get("verbs"), block_id)
    spark = _parse_spark(raw.get("spark"), block_id)
    if spark and kind != "metric":
        raise SurfaceValidationError(f"only metric blocks may carry spark samples ({block_id!r})")
    return SurfaceBlock(
        kind=kind,
        id=block_id,
        label=label,
        value=value,
        meta=meta,
        checked=raw_checked,
        verbs=verbs,
        spark=spark,
    )


def validate_surface_document(raw: Mapping[str, Any]) -> SurfaceDocument:
    """Validate and normalize a MicroSurface v1 document mapping."""
    version = raw.get("v", MICRO_SURFACE_VERSION)
    if isinstance(version, bool) or version != MICRO_SURFACE_VERSION:
        raise SurfaceValidationError(f"unsupported MicroSurface version {version!r}")

    title = _bounded_str(raw.get("title"), "title", max_len=MAX_TITLE_LEN, required=True)
    subtitle = _bounded_str(raw.get("subtitle"), "subtitle", max_len=MAX_SUBTITLE_LEN)

    refresh_raw = raw.get("refresh_s", DEFAULT_REFRESH_S)
    if isinstance(refresh_raw, bool) or not isinstance(refresh_raw, int):
        raise SurfaceValidationError("refresh_s must be an integer")
    if refresh_raw < MIN_REFRESH_S or refresh_raw > MAX_REFRESH_S:
        raise SurfaceValidationError(
            f"refresh_s must be between {MIN_REFRESH_S} and {MAX_REFRESH_S}"
        )

    readonly_raw = raw.get("ui_readonly", False)
    if not isinstance(readonly_raw, bool):
        raise SurfaceValidationError("ui_readonly must be a boolean")

    blocks_raw = raw.get("blocks")
    if not isinstance(blocks_raw, list):
        raise SurfaceValidationError("blocks must be a list")
    if len(blocks_raw) > MAX_BLOCKS:
        raise SurfaceValidationError(f"blocks exceeds maximum of {MAX_BLOCKS}")

    seen_ids: set[str] = set()
    blocks = tuple(_parse_block(item, seen_ids) for item in blocks_raw)
    return SurfaceDocument(
        title=title,
        subtitle=subtitle,
        refresh_s=refresh_raw,
        ui_readonly=readonly_raw,
        blocks=blocks,
        v=MICRO_SURFACE_VERSION,
    )


def _block_to_dict(block: SurfaceBlock) -> dict[str, Any]:
    out: dict[str, Any] = {
        "kind": block.kind,
        "id": block.id,
        "label": block.label,
    }
    if block.value:
        out["value"] = block.value
    if block.meta:
        out["meta"] = block.meta
    if block.kind == "row" or block.checked:
        out["checked"] = block.checked
    if block.verbs:
        out["verbs"] = list(block.verbs)
    if block.spark:
        out["spark"] = list(block.spark)
    return out


def document_to_storage_payload(doc: SurfaceDocument) -> dict[str, Any]:
    """Serialize a canonical `SurfaceDocument` for PostgreSQL JSONB storage."""
    return {
        "v": doc.v,
        "title": doc.title,
        "subtitle": doc.subtitle,
        "refresh_s": doc.refresh_s,
        "ui_readonly": doc.ui_readonly,
        "blocks": [_block_to_dict(b) for b in doc.blocks],
    }


def document_from_storage_payload(payload: Mapping[str, Any]) -> SurfaceDocument:
    """Rehydrate a `SurfaceDocument` from stored JSONB."""
    return validate_surface_document(payload)


def surface_document_to_wire_dict(
    doc: SurfaceDocument,
    *,
    gen: int,
    etag: str,
) -> dict[str, Any]:
    """Build the compact MicroSurface v1 wire JSON served to embedded devices."""
    wire: dict[str, Any] = {
        "v": doc.v,
        "gen": gen,
        "etag": etag,
        "title": doc.title,
        "refresh_s": doc.refresh_s,
        "ui_readonly": doc.ui_readonly,
        "blocks": [_block_to_dict(b) for b in doc.blocks],
    }
    if doc.subtitle:
        wire["subtitle"] = doc.subtitle
    return wire


def compute_visual_etag(doc: SurfaceDocument) -> str:
    """Compute a deterministic SHA-256 visual-content digest (excludes `gen`, `etag`, `refresh_s`)."""
    visual = {
        "v": doc.v,
        "title": doc.title,
        "subtitle": doc.subtitle,
        "ui_readonly": doc.ui_readonly,
        "blocks": [_block_to_dict(b) for b in doc.blocks],
    }
    canonical = json.dumps(visual, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def etag_matches(if_none_match: str | None, current_etag: str) -> bool:
    """Return True if an `If-None-Match` header matches `current_etag` (strong, weak, or `*`)."""
    if not if_none_match:
        return False
    for raw_part in if_none_match.split(","):
        candidate = raw_part.strip()
        if not candidate:
            continue
        if candidate == "*":
            return True
        if candidate.startswith(("W/", "w/")):
            candidate = candidate[2:].strip()
        if len(candidate) >= 2 and candidate[0] == '"' and candidate[-1] == '"':
            candidate = candidate[1:-1]
        if candidate == current_etag:
            return True
    return False


def validate_action_inputs(
    *,
    idem_key: str,
    gen: int,
    verb: str,
    target: str,
    params: dict[str, Any] | None,
) -> tuple[str, int, str, str, dict[str, Any] | None]:
    """Validate syntax of a device action before touching the store."""
    clean_idem = _bounded_str(idem_key, "idem_key", max_len=MAX_IDEM_KEY_LEN, required=True)
    if not _IDEM_PATTERN.fullmatch(clean_idem):
        raise SurfaceValidationError("idem_key contains invalid characters")
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 1:
        raise SurfaceValidationError("gen must be a positive integer")
    if not isinstance(verb, str) or verb not in ALLOWED_SURFACE_VERBS:
        raise SurfaceValidationError(f"verb {verb!r} is not allowlisted")
    clean_target = _bounded_str(target, "target", max_len=MAX_ID_LEN, required=False)
    if clean_target and not _ID_PATTERN.fullmatch(clean_target):
        raise SurfaceValidationError(f"invalid target {clean_target!r}")
    if params is not None:
        if not isinstance(params, dict):
            raise SurfaceValidationError("params must be a JSON object")
        if len(params) > 8:
            raise SurfaceValidationError("params exceeds 8 entries")
        try:
            encoded_params = json.dumps(params, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise SurfaceValidationError("params must be finite JSON values") from exc
        if "\\u0000" in encoded_params or "\x00" in encoded_params:
            raise SurfaceValidationError("params must not contain NUL bytes")
        if len(encoded_params.encode("utf-8")) > 4096:
            raise SurfaceValidationError("params exceeds 4096 serialized bytes")
    return clean_idem, gen, verb, clean_target, params


def validate_action_against_surface(doc: SurfaceDocument, *, verb: str, target: str) -> None:
    """Enforce `ui_readonly` and per-block verb/target allowlists against `doc`."""
    if doc.ui_readonly:
        raise SurfaceReadOnlyError("surface is read-only")
    if not target:
        if verb not in SURFACE_LEVEL_VERBS:
            raise SurfaceActionDisallowedError(f"verb {verb!r} requires a non-empty target")
        return
    block = next((b for b in doc.blocks if b.id == target), None)
    if block is None:
        raise SurfaceActionDisallowedError(f"unknown surface target {target!r}")
    if block.verbs:
        if verb not in block.verbs:
            raise SurfaceActionDisallowedError(f"verb {verb!r} is not allowed on target {target!r}")
    elif verb not in SURFACE_LEVEL_VERBS:
        raise SurfaceActionDisallowedError(f"target {target!r} does not permit verb {verb!r}")


def read_cgroup_memory_limit_bytes(
    *,
    v2_path: Path = Path("/sys/fs/cgroup/memory.max"),
    v1_path: Path = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
) -> int | None:
    """Read the container's finite memory limit in bytes, or `None` when unbounded/host."""
    for path in (v2_path, v1_path):
        try:
            raw = path.read_text(encoding="ascii").strip()
        except OSError:
            continue
        if not raw or raw == "max":
            return None
        try:
            limit = int(raw)
        except ValueError:
            continue
        if limit <= 0 or limit >= _CGROUP_UNBOUNDED_THRESHOLD:
            return None
        return limit
    return None


def surface_memory_budget_gap(
    settings: Settings,
    *,
    cgroup_limit_bytes: int | None = None,
) -> str | None:
    """Return a readiness/startup gap string when `FF_SURFACES_ENABLED=true` runs in `<=256 MiB`."""
    if not settings.ff_surfaces_enabled:
        return None
    if settings.api_memory_limit_mib is not None:
        limit_mib = settings.api_memory_limit_mib
    else:
        limit_bytes = (
            cgroup_limit_bytes
            if cgroup_limit_bytes is not None
            else read_cgroup_memory_limit_bytes()
        )
        if limit_bytes is None:
            return None
        limit_mib = limit_bytes // _MIB
    if limit_mib <= 256:
        return (
            f"API memory limit ({limit_mib} MiB) must exceed 256 MiB "
            f"(>= {MIN_SURFACES_API_MEMORY_MIB} MiB) when FF_SURFACES_ENABLED=true"
        )
    return None
