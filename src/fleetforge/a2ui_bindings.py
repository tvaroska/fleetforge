"""A2UI `v0.8`/`v1.0` JSON/JSONL decoding, JSON Pointer bindings, and `FoldASCII` helpers (`UI-2`)."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from fleetforge.surfaces import (
    ALLOWED_SURFACE_VERBS,
    INT32_MAX,
    INT32_MIN,
    MAX_ID_LEN,
    MAX_SPARK_POINTS,
    SurfaceValidationError,
)

V08_KEYS: frozenset[str] = frozenset({"beginRendering", "surfaceUpdate", "dataModelUpdate"})
V10_KEYS: frozenset[str] = frozenset({"createSurface", "updateComponents", "updateDataModel"})
ALL_A2UI_KEYS: frozenset[str] = V08_KEYS | V10_KEYS | frozenset({"deleteSurface"})

_FOLD_MAP: dict[str, str] = {
    "ł": "l",
    "Ł": "L",
    "đ": "d",
    "Đ": "D",
    "ø": "o",
    "Ø": "O",
    "ß": "ss",
    "æ": "ae",
    "Æ": "AE",
    "œ": "oe",
    "Œ": "OE",
    "þ": "th",
    "Þ": "TH",
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u201e": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u2212": "-",
    "\u2026": "...",
    "\u2022": "*",
    "\u00b0": " deg",
    "\u20ac": "EUR",
    "\u00a3": "GBP",
    "\u00d7": "x",
    "\u2192": "->",
    "\u2190": "<-",
    "\u2713": "[x]",
    "\u2714": "[x]",
    "\u2717": "[!]",
    "\u2718": "[!]",
}

_SAFE_ID_CHARS_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_WS_RE = re.compile(r"\s+")


def fold_ascii(text: str) -> str:
    """Fold Unicode diacritics and common punctuation into printable 7-bit ASCII."""
    mapped = "".join(_FOLD_MAP.get(ch, ch) for ch in text)
    decomposed = unicodedata.normalize("NFKD", mapped)
    chars: list[str] = []
    for ch in decomposed:
        if unicodedata.category(ch) == "Mn":
            continue
        code = ord(ch)
        if ch in ("\t", "\r", "\n"):
            chars.append(" ")
        elif 0x20 <= code <= 0x7E:
            chars.append(ch)
    return _WS_RE.sub(" ", "".join(chars)).strip()


FoldASCII = fold_ascii


def clamp_ascii(text: str, max_len: int) -> str:
    """Fold `text` to ASCII and clamp to `max_len` characters."""
    folded = fold_ascii(text)
    if len(folded) <= max_len:
        return folded
    return folded[:max_len].rstrip()


def sanitize_block_id(raw_id: str, fallback_idx: int, seen: set[str]) -> str:
    """Produce a unique, contract-valid block identifier within `MAX_ID_LEN`."""
    base = _SAFE_ID_CHARS_RE.sub("_", fold_ascii(raw_id)).strip("._:-")
    if not base or not base[0].isalnum():
        base = f"b{fallback_idx}"
    base = base[:MAX_ID_LEN]
    candidate = base
    suffix = 2
    while candidate in seen:
        tag = f"_{suffix}"
        candidate = f"{base[: MAX_ID_LEN - len(tag)]}{tag}"
        suffix += 1
    seen.add(candidate)
    return candidate


def _coerce_messages(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, Mapping):
        nested = parsed.get("messages")
        if isinstance(nested, list):
            if not nested or not all(isinstance(m, Mapping) for m in nested):
                raise SurfaceValidationError("A2UI messages must be a non-empty list of objects")
            return [dict(m) for m in nested]
        return [dict(parsed)]
    if isinstance(parsed, Sequence) and not isinstance(parsed, (str, bytes, bytearray)):
        if not parsed or not all(isinstance(m, Mapping) for m in parsed):
            raise SurfaceValidationError("A2UI payload list must contain JSON objects")
        return [dict(m) for m in parsed]
    raise SurfaceValidationError("A2UI payload must be a JSON object, array, or JSONL stream")


def _reject_json_constant(token: str) -> Any:
    raise SurfaceValidationError(f"non-finite JSON constant {token!r} is not allowed")


def _decode_json_stream(raw: str) -> list[dict[str, Any]]:
    stripped = raw.strip()
    if not stripped:
        raise SurfaceValidationError("empty A2UI payload")
    try:
        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise SurfaceValidationError("A2UI JSON exceeds maximum nesting depth") from exc
    except json.JSONDecodeError:
        messages: list[dict[str, Any]] = []
        for idx, line in enumerate(stripped.splitlines(), start=1):
            item = line.strip()
            if not item:
                continue
            try:
                obj = json.loads(item, parse_constant=_reject_json_constant)
            except RecursionError as exc:
                raise SurfaceValidationError(
                    f"A2UI JSONL line {idx} exceeds maximum nesting depth"
                ) from exc
            except json.JSONDecodeError as exc:
                raise SurfaceValidationError(f"invalid A2UI JSONL on line {idx}") from exc
            if not isinstance(obj, dict):
                raise SurfaceValidationError(
                    f"A2UI JSONL line {idx} must be a JSON object"
                ) from None
            messages.append(obj)
        if not messages:
            raise SurfaceValidationError("empty A2UI JSONL payload") from None
        return messages
    return _coerce_messages(parsed)


def parse_a2ui_messages(
    raw: str | bytes | Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Parse a JSON object, JSON array, or JSONL string into A2UI message dicts."""
    if isinstance(raw, bytes):
        try:
            text_val = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SurfaceValidationError("A2UI payload must be valid UTF-8") from exc
        return _decode_json_stream(text_val)
    if isinstance(raw, str):
        return _decode_json_stream(raw)
    return _coerce_messages(raw)


def is_a2ui_payload(raw: Any) -> bool:
    """Return True when a decoded JSON object/array looks like an A2UI `v0.8` or `v1.0` stream."""
    if isinstance(raw, Mapping):
        if any(k in raw for k in ALL_A2UI_KEYS):
            return True
        nested = raw.get("messages")
        if isinstance(nested, list) and nested and isinstance(nested[0], Mapping):
            return any(k in nested[0] for k in ALL_A2UI_KEYS)
        return False
    if isinstance(raw, list) and raw and isinstance(raw[0], Mapping):
        return any(k in raw[0] for k in ALL_A2UI_KEYS)
    return False


def _is_rfc6901_array_index(seg: str) -> bool:
    return seg == "0" or (seg.isascii() and seg.isdigit() and not seg.startswith("0"))


def _pointer_segments(path: str) -> list[str]:
    if not path or path == "/":
        return []
    body = path[1:] if path.startswith("/") else path
    return [seg.replace("~1", "/").replace("~0", "~") for seg in body.split("/")]


def get_pointer(model: Any, path: str, *, scope: Any = None) -> Any:
    """Resolve an RFC 6901 JSON Pointer (or scope-relative path) against `model`."""
    if not path:
        return scope if scope is not None else model
    cur = model if path.startswith("/") else (scope if scope is not None else model)
    for seg in _pointer_segments(path):
        if isinstance(cur, Mapping) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and _is_rfc6901_array_index(seg):
            idx = int(seg)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return None
        else:
            return None
    return cur


def set_pointer(model: dict[str, Any], path: str | None, value: Any) -> dict[str, Any]:
    """Return a copy of `model` with `value` written at JSON Pointer `path`."""
    segments = _pointer_segments(path or "")
    if not segments:
        if not isinstance(value, Mapping):
            raise SurfaceValidationError("root dataModel update value must be a JSON object")
        return dict(value)
    root = dict(model)
    cur: dict[str, Any] = root
    for seg in segments[:-1]:
        existing = cur.get(seg)
        if isinstance(existing, list):
            raise SurfaceValidationError(
                f"cannot traverse list segment {seg!r} in dataModel update"
            )
        nxt = dict(existing) if isinstance(existing, dict) else {}
        cur[seg] = nxt
        cur = nxt
    cur[segments[-1]] = value
    return root


MAX_V08_DECODE_DEPTH = 32


def _decode_v08_entry(entry: Mapping[str, Any], *, _depth: int = 0) -> Any:
    if _depth > MAX_V08_DECODE_DEPTH:
        raise SurfaceValidationError("A2UI v0.8 dataModelUpdate exceeds maximum nesting depth")
    if "valueString" in entry:
        return str(entry["valueString"])
    if "valueNumber" in entry:
        return entry["valueNumber"]
    if "valueBoolean" in entry:
        return bool(entry["valueBoolean"])
    if "valueMap" in entry and isinstance(entry["valueMap"], list):
        mapped: dict[str, Any] = {}
        for sub in entry["valueMap"]:
            if isinstance(sub, Mapping) and isinstance(sub.get("key"), str):
                mapped[sub["key"]] = _decode_v08_entry(sub, _depth=_depth + 1)
        return mapped
    if "valueList" in entry and isinstance(entry["valueList"], list):
        return [
            _decode_v08_entry(sub, _depth=_depth + 1) if isinstance(sub, Mapping) else sub
            for sub in entry["valueList"]
        ]
    return entry.get("value")


def apply_v08_data_model_update(model: dict[str, Any], body: Mapping[str, Any]) -> dict[str, Any]:
    """Apply an A2UI `v0.8` `dataModelUpdate` payload onto `model`."""
    path = body.get("path") if isinstance(body.get("path"), str) else ""
    contents = body.get("contents")
    if isinstance(contents, list):
        patch: dict[str, Any] = {}
        for entry in contents:
            if isinstance(entry, Mapping) and isinstance(entry.get("key"), str):
                patch[entry["key"]] = _decode_v08_entry(entry)
        if not path or path == "/":
            merged = dict(model)
            merged.update(patch)
            return merged
        existing = get_pointer(model, path)
        combined = dict(existing) if isinstance(existing, Mapping) else {}
        combined.update(patch)
        return set_pointer(model, path, combined)
    if isinstance(contents, Mapping):
        return set_pointer(model, path, dict(contents))
    if "value" in body:
        return set_pointer(model, path, body["value"])
    return model


def resolve_bound(raw: Any, model: dict[str, Any], scope: Any = None) -> Any:
    """Resolve an A2UI v0.8 literal wrapper or v0.8/v1.0 `{path}` binding."""
    if isinstance(raw, Mapping):
        if "literalString" in raw:
            return raw["literalString"]
        if "literalNumber" in raw:
            return raw["literalNumber"]
        if "literalBoolean" in raw:
            return raw["literalBoolean"]
        if "literalArray" in raw:
            return raw["literalArray"]
        if "path" in raw and isinstance(raw["path"], str):
            return get_pointer(model, raw["path"], scope=scope)
    return raw


def as_str(raw: Any, model: dict[str, Any], scope: Any = None) -> str:
    val = resolve_bound(raw, model, scope)
    if val is None or isinstance(val, (dict, list)):
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def as_bool(raw: Any, model: dict[str, Any], scope: Any = None) -> bool:
    val = resolve_bound(raw, model, scope)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    if isinstance(val, (int, float)):
        return val != 0
    return False


def as_spark(raw: Any, model: dict[str, Any], scope: Any = None) -> tuple[int, ...]:
    val = resolve_bound(raw, model, scope)
    if not isinstance(val, list):
        return ()
    out: list[int] = []
    for sample in val[:MAX_SPARK_POINTS]:
        resolved = resolve_bound(sample, model, scope)
        if isinstance(resolved, bool):
            continue
        if isinstance(resolved, (int, float)):
            num = float(resolved)
        elif isinstance(resolved, str):
            try:
                num = float(resolved.strip())
            except ValueError:
                continue
        else:
            continue
        if not math.isfinite(num):
            raise SurfaceValidationError("A2UI sparkline contains non-finite number")
        out.append(max(INT32_MIN, min(INT32_MAX, round(num))))
    return tuple(out)


def extract_verb(props: Mapping[str, Any], model: dict[str, Any], scope: Any = None) -> str | None:
    action = props.get("action")
    raw_name: Any = None
    if isinstance(action, Mapping):
        raw_name = action.get("name") or action.get("verb") or action.get("event")
        if isinstance(raw_name, Mapping):
            raw_name = raw_name.get("name")
    elif isinstance(action, str):
        raw_name = action
    if raw_name is None:
        raw_name = props.get("verb")
    resolved = as_str(raw_name, model, scope).strip().lower()
    return resolved if resolved in ALLOWED_SURFACE_VERBS else None


def extract_verbs_list(
    props: Mapping[str, Any], model: dict[str, Any], scope: Any = None
) -> tuple[str, ...]:
    verbs: list[str] = []
    raw_verbs = props.get("verbs")
    if isinstance(raw_verbs, list):
        for item in raw_verbs:
            v = as_str(item, model, scope).strip().lower()
            if v in ALLOWED_SURFACE_VERBS and v not in verbs:
                verbs.append(v)
    single = extract_verb(props, model, scope)
    if single and single not in verbs:
        verbs.append(single)
    return tuple(verbs)
