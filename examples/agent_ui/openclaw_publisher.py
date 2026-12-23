"""Outbound-only OpenClaw A2UI `v0.8` JSONL reference adapter (`UI-8`).

Tracks per-surface `beginRendering`, latest `surfaceUpdate`, and merged `dataModelUpdate` state
across incremental OpenClaw frames so `dataModelUpdate`-only frames coalesce cleanly onto stateless
`PUT /v1/devices/{id}/surface?format=a2ui` without wiping components.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from examples.agent_ui.common import OutboundSurfaceClient, parse_a2ui_v08_jsonl

from fleetforge.a2ui_bindings import apply_v08_data_model_update


def format_openclaw_user_action_jsonl(
    action: Mapping[str, Any],
    *,
    surface_id: str = "main",
) -> str:
    """Format one drained `/surface/inbox` action as an OpenClaw `userAction` v0.8 JSONL line."""
    envelope = {
        "userAction": {
            "name": str(action.get("verb") or ""),
            "surfaceId": surface_id,
            "sourceComponentId": str(action.get("target") or ""),
            "timestamp": str(action.get("created_at") or ""),
            "context": {
                "actionId": str(action.get("id") or ""),
                "deviceId": str(action.get("device_id") or ""),
                "idemKey": str(action.get("idem_key") or ""),
                "gen": int(action.get("gen") or 0),
                "params": (
                    dict(action["params"]) if isinstance(action.get("params"), Mapping) else {}
                ),
            },
        }
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=True)


@dataclass
class _OpenClawSurfaceState:
    surface_id: str = "main"
    begin_rendering: dict[str, Any] = field(default_factory=dict)
    components: list[dict[str, Any]] = field(default_factory=list)
    data_model: dict[str, Any] = field(default_factory=dict)


class OpenClawSurfaceAdapter:
    """Stateful incremental A2UI `v0.8` JSONL coalescer and outbound HTTPS publisher."""

    def __init__(
        self,
        client: OutboundSurfaceClient,
        *,
        max_surfaces: int = 128,
    ) -> None:
        if max_surfaces < 1:
            raise ValueError("max_surfaces must be positive")
        self._client = client
        self._max_surfaces = max_surfaces
        self._states: dict[tuple[str, str], _OpenClawSurfaceState] = {}

    def _state_for(self, device_id: str, surface_id: str) -> _OpenClawSurfaceState:
        key = (device_id, surface_id)
        existing = self._states.pop(key, None)
        if existing is None:
            existing = _OpenClawSurfaceState(surface_id=surface_id)
        self._states[key] = existing
        while len(self._states) > self._max_surfaces:
            oldest = next(iter(self._states))
            del self._states[oldest]
        return existing

    @staticmethod
    def _surface_id_from_messages(messages: Sequence[Mapping[str, Any]]) -> str:
        for msg in messages:
            for key in ("beginRendering", "surfaceUpdate", "dataModelUpdate", "deleteSurface"):
                body = msg.get(key)
                if isinstance(body, Mapping):
                    raw_sid = body.get("surfaceId")
                    if isinstance(raw_sid, str) and raw_sid.strip():
                        return raw_sid.strip()
        return "main"

    def ingest_v08_jsonl(
        self,
        device_id: str,
        jsonl: str | bytes | Sequence[str],
    ) -> str:
        """Ingest one OpenClaw A2UI `v0.8` JSONL frame and return a full coalesced JSONL stream."""
        messages = parse_a2ui_v08_jsonl(jsonl)
        surface_id = self._surface_id_from_messages(messages)
        state = self._state_for(device_id, surface_id)

        for msg in messages:
            if "deleteSurface" in msg:
                state = _OpenClawSurfaceState(surface_id=surface_id)
                self._states[(device_id, surface_id)] = state
                continue
            if "beginRendering" in msg:
                state.begin_rendering = copy.deepcopy(dict(msg["beginRendering"]))
                state.begin_rendering.setdefault("surfaceId", surface_id)
            if "surfaceUpdate" in msg:
                raw_comps = msg["surfaceUpdate"].get("components")
                if isinstance(raw_comps, list):
                    state.components = [
                        copy.deepcopy(dict(c)) for c in raw_comps if isinstance(c, Mapping)
                    ]
            if "dataModelUpdate" in msg:
                state.data_model = apply_v08_data_model_update(
                    state.data_model,
                    msg["dataModelUpdate"],
                )

        out_messages: list[dict[str, Any]] = []
        if state.begin_rendering:
            out_messages.append({"beginRendering": copy.deepcopy(state.begin_rendering)})
        else:
            out_messages.append({"beginRendering": {"surfaceId": surface_id}})

        if state.data_model:
            out_messages.append(
                {
                    "dataModelUpdate": {
                        "surfaceId": surface_id,
                        "contents": copy.deepcopy(state.data_model),
                    }
                }
            )
        if state.components:
            out_messages.append(
                {
                    "surfaceUpdate": {
                        "surfaceId": surface_id,
                        "components": copy.deepcopy(state.components),
                    }
                }
            )

        return "\n".join(
            json.dumps(m, separators=(",", ":"), ensure_ascii=True) for m in out_messages
        )

    async def push_jsonl(
        self,
        device_id: str,
        jsonl: str | bytes | Sequence[str],
        *,
        ui_readonly: bool | None = None,
    ) -> dict[str, Any]:
        """Coalesce an OpenClaw `v0.8` JSONL frame with prior surface state and `PUT /surface`."""
        prior_states = copy.deepcopy(self._states)
        try:
            coalesced = self.ingest_v08_jsonl(device_id, jsonl)
            return await self._client.put_a2ui_v08_jsonl(
                device_id,
                coalesced,
                ui_readonly=ui_readonly,
            )
        except BaseException:
            self._states = prior_states
            raise

    async def drain_user_actions_jsonl(
        self,
        device_id: str,
        handler: Callable[[dict[str, Any]], Awaitable[Any] | Any] | None = None,
        *,
        surface_id: str = "main",
        limit: int = 50,
    ) -> list[str]:
        """Drain `/surface/inbox`, emit OpenClaw `userAction` JSONL lines, and ack handled IDs."""
        lines: list[str] = []

        async def _handle(action: dict[str, Any]) -> None:
            if handler is not None:
                res = handler(action)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    await res
            lines.append(format_openclaw_user_action_jsonl(action, surface_id=surface_id))

        await self._client.drain_inbox(device_id, _handle, limit=limit)
        return lines


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Outbound-only OpenClaw A2UI v0.8 adapter")
    parser.add_argument("--base-url", required=True, help="Fleetforge API base URL (https://)")
    parser.add_argument("--device-id", required=True, help="Target MicroSurface device_id")
    parser.add_argument(
        "--token-env",
        default="FLEETFORGE_UI_TOKEN",
        help="Env var holding ui:write ffa_ token",
    )
    parser.add_argument("--jsonl-file", default=None, help="A2UI v0.8 JSONL stream file to push")
    parser.add_argument("--drain", action="store_true", help="Drain and ack pending inbox actions")
    parser.add_argument("--surface-id", default="main", help="OpenClaw surfaceId for userAction")
    parser.add_argument("--allow-insecure-loopback", action="store_true")
    parser.add_argument("--ca-cert", default=None)
    return parser


async def _run_cli(args: argparse.Namespace) -> int:
    token = os.environ.get(args.token_env, "")
    if not token:
        print("Token env var must be set and non-empty.", file=sys.stderr)
        return 2

    async with OutboundSurfaceClient(
        args.base_url,
        token,
        allow_insecure_loopback=args.allow_insecure_loopback,
        ca_cert_path=args.ca_cert,
    ) as client:
        adapter = OpenClawSurfaceAdapter(client)
        if args.jsonl_file:
            jsonl = Path(args.jsonl_file).read_text(encoding="utf-8")
            resp = await adapter.push_jsonl(args.device_id, jsonl)
            print(json.dumps(resp))

        if args.drain:
            lines = await adapter.drain_user_actions_jsonl(
                args.device_id,
                surface_id=args.surface_id,
            )
            if lines:
                print("\n".join(lines))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
