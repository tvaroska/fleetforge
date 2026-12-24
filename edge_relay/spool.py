"""Persistent offline JSONL spool & `relay-sync` batching for UGV edge relays (`V3-1`)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from edge_relay.config import validate_device_id

SPOOL_CHANNELS = frozenset({"announce", "status", "telemetry", "log"})
MAX_ITEMS_PER_CHILD_BATCH = 64


@dataclass(frozen=True, slots=True)
class SpoolEntry:
    """One buffered child `up/*` payload awaiting upstream `relay-sync` replay."""

    device_id: str
    channel: str
    payload: dict[str, Any]


class OfflineSpool:
    """Crash-safe JSONL spool of offline child `up/*` envelopes.

    Groups buffered records into `POST /v1/devices/{gateway_id}/relay-sync` request bodies
    respecting the server's `<= 64` per-child cap (`GatewayChildSyncBundle`) and truncates
    the persisted spool only after an acknowledged flush.
    """

    def __init__(self, spool_dir: Path, *, max_entries: int = 4096) -> None:
        self._dir = spool_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "spool.jsonl"
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: list[SpoolEntry] = []
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        loaded: list[SpoolEntry] = []
        for line in self._path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
                dev_id = validate_device_id(str(raw["device_id"]))
                channel = str(raw["channel"])
                payload = raw["payload"]
                if channel in SPOOL_CHANNELS and isinstance(payload, dict):
                    loaded.append(SpoolEntry(device_id=dev_id, channel=channel, payload=payload))
            except (KeyError, ValueError, TypeError):
                continue
        self._entries = loaded[-self._max_entries :]

    def _rewrite(self) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=".spool-", suffix=".tmp", dir=self._dir)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for entry in self._entries:
                    handle.write(
                        json.dumps(
                            {
                                "device_id": entry.device_id,
                                "channel": entry.channel,
                                "payload": entry.payload,
                            },
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self._path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise

    def append(self, device_id: str, channel: str, payload: dict[str, Any]) -> bool:
        """Append one child envelope to the spool; returns False for non-spoolable channels."""
        if channel not in SPOOL_CHANNELS:
            return False
        clean_id = validate_device_id(device_id)
        entry = SpoolEntry(device_id=clean_id, channel=channel, payload=dict(payload))
        with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries = self._entries[-self._max_entries :]
                self._rewrite()
            else:
                with self._path.open("a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "device_id": entry.device_id,
                                "channel": entry.channel,
                                "payload": entry.payload,
                            },
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
                    handle.flush()
                    os.fsync(handle.fileno())
        return True

    def pending_count(self) -> int:
        with self._lock:
            return len(self._entries)

    def peek_sync_batch(
        self, *, cached_artifacts: list[str] | None = None
    ) -> tuple[dict[str, Any], int]:
        """Build one `GatewayRelaySyncRequest` payload and return `(body, consumed_count)`."""
        with self._lock:
            children: dict[str, dict[str, Any]] = {}
            consumed = 0
            for entry in self._entries:
                bundle = children.setdefault(
                    entry.device_id,
                    {"announce": None, "statuses": [], "telemetry": [], "logs": []},
                )
                if entry.channel == "announce":
                    bundle["announce"] = entry.payload
                elif entry.channel == "status":
                    if len(bundle["statuses"]) >= MAX_ITEMS_PER_CHILD_BATCH:
                        break
                    bundle["statuses"].append(entry.payload)
                elif entry.channel == "telemetry":
                    if len(bundle["telemetry"]) >= MAX_ITEMS_PER_CHILD_BATCH:
                        break
                    bundle["telemetry"].append(entry.payload)
                elif entry.channel == "log":
                    if len(bundle["logs"]) >= MAX_ITEMS_PER_CHILD_BATCH:
                        break
                    bundle["logs"].append(entry.payload)
                consumed += 1

            cleaned_children: dict[str, dict[str, Any]] = {}
            for dev_id, bundle in children.items():
                compact: dict[str, Any] = {}
                if bundle["announce"] is not None:
                    compact["announce"] = bundle["announce"]
                if bundle["statuses"]:
                    compact["statuses"] = bundle["statuses"]
                if bundle["telemetry"]:
                    compact["telemetry"] = bundle["telemetry"]
                if bundle["logs"]:
                    compact["logs"] = bundle["logs"]
                cleaned_children[dev_id] = compact

            body: dict[str, Any] = {"children": cleaned_children}
            if cached_artifacts is not None:
                body["cached_artifacts"] = list(cached_artifacts)
            return body, consumed

    def commit_consumed(self, count: int) -> None:
        """Drop the first `count` spooled entries after upstream HTTP 200 confirmation."""
        if count <= 0:
            return
        with self._lock:
            self._entries = self._entries[count:]
            self._rewrite()
