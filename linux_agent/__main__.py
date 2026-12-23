"""CLI entrypoint for `python -m linux_agent` (`enroll`, `run`, `status`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from linux_agent.agent import LinuxOtaAgent, enroll_device
from linux_agent.config import LinuxAgentConfig, load_config
from linux_agent.mqtt_transport import AiomqttTransport
from linux_agent.slots import DirectorySlotBackend, RpiTrybootSlotBackend, SlotBackend
from linux_agent.state import StateStore


def _build_slot_backend(cfg: LinuxAgentConfig) -> SlotBackend:
    if cfg.slot_backend == "rpi_tryboot":
        return RpiTrybootSlotBackend(
            boot_dir=cfg.boot_dir or Path("/boot/firmware"),
            slot_a_path=cfg.slot_a_path,
            slot_b_path=cfg.slot_b_path,
            slot_a_partition=cfg.slot_a_partition,
            slot_b_partition=cfg.slot_b_partition,
        )
    return DirectorySlotBackend(
        base_dir=cfg.state_dir / "slots",
        slot_a_path=cfg.slot_a_path,
        slot_b_path=cfg.slot_b_path,
        initial_version=cfg.fw_version,
    )


def _make_selftest_runner(
    argv: tuple[str, ...], *, timeout_s: float
) -> Callable[[], tuple[bool, str | None]]:
    def _run_selftest() -> tuple[bool, str | None]:
        try:
            proc = subprocess.run(  # noqa: S603
                list(argv),
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return False, "selftest timed out"
        if proc.returncode == 0:
            return True, None
        reason = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return False, reason

    return _run_selftest


def _cmd_status(cfg: LinuxAgentConfig) -> int:
    store = StateStore(cfg.state_dir)
    state = store.load_state(default_fw_version=cfg.fw_version)
    creds = store.load_credentials()
    slots = _build_slot_backend(cfg)
    summary = {
        "device_id": cfg.device_id,
        "enrolled": creds is not None,
        "mqtt_username": creds.mqtt_username if creds else None,
        "active_slot": slots.active_slot(),
        "fw_version": state.fw_version,
        "safe_mode": state.crash_tracker.safe_mode,
        "rollback_capable": state.rollback_capable,
        "partition_layout": cfg.partition_layout,
        "partition_table_sha256": cfg.partition_table_sha256,
        "transaction": (
            {
                "cmd_id": state.transaction.cmd_id,
                "phase": state.transaction.phase,
                "to_version": state.transaction.to_version,
            }
            if state.transaction
            else None
        ),
    }
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    return 0


def _cmd_run(cfg: LinuxAgentConfig, selftest_cmd_raw: str | None) -> int:
    store = StateStore(cfg.state_dir)
    creds = store.load_credentials()
    if creds is None:
        sys.stderr.write("agent is not enrolled; run `python -m linux_agent enroll` first\n")
        return 1
    transport = AiomqttTransport(
        host=cfg.mqtt_host,
        port=cfg.mqtt_port,
        device_id=cfg.device_id,
        username=creds.mqtt_username,
        password=creds.mqtt_password,
        tls=cfg.mqtt_tls,
        ca_cert_path=cfg.ca_cert_path,
        client_cert_path=cfg.client_cert_path,
        client_key_path=cfg.client_key_path,
    )
    agent = LinuxOtaAgent(cfg, slots=_build_slot_backend(cfg), transport=transport)
    argv: tuple[str, ...] | None = None
    if selftest_cmd_raw:
        argv = tuple(shlex.split(selftest_cmd_raw))
    elif cfg.selftest_cmd:
        argv = cfg.selftest_cmd
    if argv:
        agent.ff_set_selftest(
            _make_selftest_runner(argv, timeout_s=max(1.0, float(cfg.confirm_timeout_s)))
        )
    asyncio.run(agent.run())
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="linux_agent", description="Fleetforge Linux OTA agent")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_enroll = sub.add_parser("enroll", help="Enroll device using a single-use ffe_ token")
    p_enroll.add_argument("--config", type=Path, required=True)
    p_enroll.add_argument("--token", default=None)
    p_enroll.add_argument("--token-env", default="FF_ENROLL_TOKEN")

    p_run = sub.add_parser("run", help="Run the MQTT OTA agent daemon")
    p_run.add_argument("--config", type=Path, required=True)
    p_run.add_argument("--selftest-cmd", default=None)

    p_status = sub.add_parser("status", help="Inspect local enrollment and slot state")
    p_status.add_argument("--config", type=Path, required=True)

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if args.cmd == "enroll":
        token = args.token or os.environ.get(args.token_env, "")
        creds = enroll_device(cfg, token)
        sys.stdout.write(f"enrolled device_id={creds.device_id}\n")
        return 0
    if args.cmd == "status":
        return _cmd_status(cfg)
    if args.cmd == "run":
        return _cmd_run(cfg, args.selftest_cmd)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
