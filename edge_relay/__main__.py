"""CLI entrypoint for `python3 -m edge_relay` (`V3-1`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from edge_relay.config import EdgeRelayConfigError, load_config
from edge_relay.daemon import EdgeRelayDaemon


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edge_relay",
        description="Fleetforge UGV edge-relay artifact cache and child MQTT/radio bridge.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("run", "Run the HTTP artifact cache and bidirectional MQTT relay daemon"),
        ("sync", "Register relay cache origin, prefetch needed artifacts, and flush offline spool"),
        ("status", "Print local cache digests and pending offline spool counts"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument(
            "--config", type=Path, required=True, help="Path to edge_relay JSON config"
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    args = _build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except EdgeRelayConfigError as exc:
        print(f"edge_relay: {exc}", file=sys.stderr)
        return 2

    daemon = EdgeRelayDaemon(config)
    if args.command == "status":
        print(
            json.dumps(
                {
                    "gateway_id": config.gateway_id,
                    "relay_public_base_url": config.relay_public_base_url,
                    "allowed_child_ids": list(config.allowed_child_ids),
                    "cached_artifacts": daemon.cache.cached_digests(),
                    "pending_spool_entries": daemon.spool.pending_count(),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "sync":
        try:
            summary = asyncio.run(_run_sync(daemon))
        except OSError as exc:
            print(f"edge_relay sync failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(summary, indent=2))
        return 0

    asyncio.run(_run_daemon(daemon))
    return 0


async def _run_sync(daemon: EdgeRelayDaemon) -> dict[str, object]:
    reg = await daemon.bridge.register_relay_and_prefetch()
    flushed = await daemon.bridge.flush_spool()
    return {
        "gateway_id": daemon.config.gateway_id,
        "cached_artifacts": daemon.cache.cached_digests(),
        "child_device_ids": reg.get("child_device_ids", []),
        "flushed_spool_entries": flushed,
    }


async def _run_daemon(daemon: EdgeRelayDaemon) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await daemon.run(stop)


if __name__ == "__main__":
    raise SystemExit(main())
