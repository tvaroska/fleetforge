"""Outbound-only Hermes reference adapter (`UI-8`).

Converts Hermes task/briefing/metric envelopes OR raw A2UI `v0.8` JSONL into `beginRendering` +
`surfaceUpdate` + `dataModelUpdate` JSONL, pushes outbound via `HTTPS PUT`, and drains/acks
`/v1/devices/{id}/surface/inbox` into normalized Hermes action events.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from examples.agent_ui.common import OutboundSurfaceClient, parse_a2ui_v08_jsonl


def normalize_hermes_action_event(action: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one `/surface/inbox` action item into a Hermes outbound event dict."""
    return {
        "source": "fleetforge_surface",
        "type": "surface_action",
        "action_id": str(action.get("id") or ""),
        "device_id": str(action.get("device_id") or ""),
        "idem_key": str(action.get("idem_key") or ""),
        "gen": int(action.get("gen") or 0),
        "verb": str(action.get("verb") or ""),
        "target": str(action.get("target") or ""),
        "params": dict(action["params"]) if isinstance(action.get("params"), Mapping) else {},
        "created_at": str(action.get("created_at") or ""),
    }


def format_hermes_events_jsonl(events: Sequence[Mapping[str, Any]]) -> str:
    """Serialize normalized Hermes action events as newline-delimited JSON."""
    return "\n".join(
        json.dumps(dict(ev), separators=(",", ":"), ensure_ascii=True) for ev in events
    )


class HermesSurfaceAdapter:
    """Stateless Hermes -> A2UI `v0.8` JSONL publisher and inbox event normalizer."""

    def __init__(self, client: OutboundSurfaceClient) -> None:
        self._client = client

    def envelope_to_v08_jsonl(
        self,
        envelope: Mapping[str, Any],
        *,
        surface_id: str = "hermes-main",
    ) -> str:
        """Convert a Hermes status/task/metric envelope dict into A2UI `v0.8` JSONL."""
        title = str(envelope.get("title") or "Hermes Desk")
        subtitle = str(envelope.get("subtitle") or "")
        refresh_s = envelope.get("refresh_s")
        ui_readonly = bool(envelope.get("ui_readonly", False))

        begin_body: dict[str, Any] = {
            "surfaceId": surface_id,
            "root": "root",
            "title": title,
            "ui_readonly": ui_readonly,
        }
        if subtitle:
            begin_body["subtitle"] = subtitle
        if isinstance(refresh_s, int) and not isinstance(refresh_s, bool):
            begin_body["refresh_s"] = refresh_s

        contents: list[dict[str, Any]] = []
        children: list[str] = []
        components: list[dict[str, Any]] = []

        if subtitle:
            contents.append({"key": "subtitle", "valueString": subtitle})
            children.append("sub_txt")
            components.append(
                {
                    "id": "sub_txt",
                    "component": {"Text": {"text": {"path": "/subtitle"}, "usageHint": "subtitle"}},
                }
            )

        metrics = envelope.get("metrics")
        if isinstance(metrics, Sequence) and not isinstance(metrics, (str, bytes)):
            for idx, raw_m in enumerate(metrics, start=1):
                if not isinstance(raw_m, Mapping):
                    continue
                mid = str(raw_m.get("id") or f"m_{idx}")
                val_key = f"mv_{idx}"
                spark_key = f"ms_{idx}"
                contents.append({"key": val_key, "valueString": str(raw_m.get("value") or "")})
                tile: dict[str, Any] = {
                    "label": {"literalString": str(raw_m.get("label") or mid)},
                    "value": {"path": f"/{val_key}"},
                }
                if raw_m.get("meta"):
                    tile["meta"] = {"literalString": str(raw_m["meta"])}
                spark = raw_m.get("spark")
                if isinstance(spark, Sequence) and not isinstance(spark, (str, bytes)):
                    contents.append(
                        {
                            "key": spark_key,
                            "valueList": [{"valueNumber": x} for x in spark],
                        }
                    )
                    tile["spark"] = {"path": f"/{spark_key}"}
                children.append(mid)
                components.append({"id": mid, "component": {"MetricTile": tile}})

        tasks = envelope.get("tasks") or envelope.get("rows")
        if isinstance(tasks, Sequence) and not isinstance(tasks, (str, bytes)):
            for idx, raw_t in enumerate(tasks, start=1):
                if not isinstance(raw_t, Mapping):
                    continue
                tid = str(raw_t.get("id") or f"t_{idx}")
                lbl_key = f"tl_{idx}"
                done_key = f"td_{idx}"
                contents.append({"key": lbl_key, "valueString": str(raw_t.get("label") or tid)})
                contents.append(
                    {"key": done_key, "valueBoolean": bool(raw_t.get("checked", False))}
                )
                box: dict[str, Any] = {
                    "itemId": {"literalString": tid},
                    "label": {"path": f"/{lbl_key}"},
                    "value": {"path": f"/{done_key}"},
                }
                if raw_t.get("meta"):
                    box["due"] = {"literalString": str(raw_t["meta"])}
                raw_verbs = raw_t.get("verbs")
                if isinstance(raw_verbs, Sequence) and not isinstance(raw_verbs, (str, bytes)):
                    box["verbs"] = [str(v) for v in raw_verbs]
                children.append(tid)
                components.append({"id": tid, "component": {"CheckBox": box}})

        cards = envelope.get("cards") or envelope.get("briefings")
        if isinstance(cards, Sequence) and not isinstance(cards, (str, bytes)):
            for idx, raw_c in enumerate(cards, start=1):
                if not isinstance(raw_c, Mapping):
                    continue
                cid = str(raw_c.get("id") or f"c_{idx}")
                body_key = f"cb_{idx}"
                contents.append({"key": body_key, "valueString": str(raw_c.get("body") or "")})
                card_props: dict[str, Any] = {
                    "title": {"literalString": str(raw_c.get("title") or cid)},
                    "body": {"path": f"/{body_key}"},
                }
                if raw_c.get("meta"):
                    card_props["meta"] = {"literalString": str(raw_c["meta"])}
                raw_verbs = raw_c.get("verbs")
                if isinstance(raw_verbs, Sequence) and not isinstance(raw_verbs, (str, bytes)):
                    card_props["verbs"] = [str(v) for v in raw_verbs]
                children.append(cid)
                components.append({"id": cid, "component": {"Card": card_props}})

        components.insert(
            0,
            {
                "id": "root",
                "component": {"Column": {"children": {"explicitList": children}}},
            },
        )

        lines = [
            json.dumps({"beginRendering": begin_body}, separators=(",", ":"), ensure_ascii=True),
            json.dumps(
                {"dataModelUpdate": {"surfaceId": surface_id, "contents": contents}},
                separators=(",", ":"),
                ensure_ascii=True,
            ),
            json.dumps(
                {"surfaceUpdate": {"surfaceId": surface_id, "components": components}},
                separators=(",", ":"),
                ensure_ascii=True,
            ),
        ]
        return "\n".join(lines)

    async def push(
        self,
        device_id: str,
        payload: Mapping[str, Any] | str | bytes,
        *,
        ui_readonly: bool | None = None,
    ) -> dict[str, Any]:
        """Publish a Hermes envelope dict or raw A2UI `v0.8` JSONL stream to `device_id`."""
        jsonl = self.envelope_to_v08_jsonl(payload) if isinstance(payload, Mapping) else payload
        parse_a2ui_v08_jsonl(jsonl)
        return await self._client.put_a2ui_v08_jsonl(
            device_id,
            jsonl,
            ui_readonly=ui_readonly,
        )

    async def drain_to_hermes_events(
        self,
        device_id: str,
        handler: Callable[[dict[str, Any]], Awaitable[Any] | Any] | None = None,
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Drain `/surface/inbox`, normalize actions to Hermes events, and ack handled IDs."""
        events: list[dict[str, Any]] = []

        async def _handle(action: dict[str, Any]) -> None:
            event = normalize_hermes_action_event(action)
            if handler is not None:
                res = handler(event)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    await res
            events.append(event)

        await self._client.drain_inbox(device_id, _handle, limit=limit)
        return events


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Outbound-only Hermes A2UI v0.8 surface adapter")
    parser.add_argument("--base-url", required=True, help="Fleetforge API base URL (https://)")
    parser.add_argument("--device-id", required=True, help="Target MicroSurface device_id")
    parser.add_argument(
        "--token-env",
        default="FLEETFORGE_UI_TOKEN",
        help="Env var holding ui:write ffa_ token",
    )
    parser.add_argument("--envelope-file", default=None, help="JSON Hermes envelope file to push")
    parser.add_argument("--jsonl-file", default=None, help="Raw A2UI v0.8 JSONL file to push")
    parser.add_argument("--drain", action="store_true", help="Drain and ack pending inbox actions")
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
        adapter = HermesSurfaceAdapter(client)
        if args.envelope_file:
            envelope = json.loads(Path(args.envelope_file).read_text(encoding="utf-8"))
            resp = await adapter.push(args.device_id, envelope)
            print(json.dumps(resp))
        elif args.jsonl_file:
            jsonl = Path(args.jsonl_file).read_text(encoding="utf-8")
            resp = await adapter.push(args.device_id, jsonl)
            print(json.dumps(resp))

        if args.drain:
            events = await adapter.drain_to_hermes_events(args.device_id)
            if events:
                print(format_hermes_events_jsonl(events))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
