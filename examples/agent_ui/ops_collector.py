"""Read-only Ops metrics collector and ADK incident bridge CLI (`UI-7`).

Polls `GET /v1/devices`, `GET /v1/devices/kpis`, and optional `GET /v1/devices/{id}/telemetry`
using a `read`-scoped `ffa_` token (`0` LLM tokens on steady polls), invokes an optional ADK
incident explainer only on transitions into `OPENED`, and publishes `ui_readonly=True` Ops
boards via `PUT /v1/devices/{id}/surface` using a `ui:write`-scoped `ffa_` token.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import math
import os
import sys
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from examples.agent_ui.common import (
    OutboundSurfaceClient,
    validate_outbound_base_url,
    validate_publisher_token,
)

from fleetforge.ops_surface import (
    AlertEvent,
    GoogleAdkIncidentExplainer,
    IncidentExplainer,
    MetricSample,
    OpsSnapshot,
    OpsSurfaceBridge,
)


def _fault_total(device: dict[str, Any]) -> int:
    resets = device.get("fault_resets")
    if not isinstance(resets, dict):
        return 0
    return (
        int(resets.get("panic") or 0)
        + int(resets.get("task_wdt") or 0)
        + int(resets.get("brownout") or 0)
    )


def _extract_alerts(devices: list[dict[str, Any]], *, observed_at: str) -> tuple[AlertEvent, ...]:
    alerts: list[AlertEvent] = []
    for dev in devices:
        dev_id = str(dev.get("device_id") or "")
        if not dev_id:
            continue
        label = str(dev.get("name") or dev_id)
        if dev.get("online") is False:
            alerts.append(
                AlertEvent(
                    alert_id=f"offline_{dev_id}",
                    state="OPENED",
                    title=f"{label} offline",
                    severity="crit",
                    metric="online",
                    value="false",
                    threshold="true",
                    occurred_at=str(dev.get("last_seen") or observed_at),
                    summary=f"Device {dev_id} missed heartbeat window",
                )
            )
        faults = _fault_total(dev)
        if faults > 0:
            alerts.append(
                AlertEvent(
                    alert_id=f"faults_{dev_id}",
                    state="OPENED",
                    title=f"{label} fault resets",
                    severity="warn",
                    metric="fault_resets",
                    value=str(faults),
                    threshold="0",
                    occurred_at=observed_at,
                    summary=f"Recent panic/wdt/brownout resets={faults}",
                )
            )
    return tuple(alerts)


class FleetforgeHttpOpsSource:
    """`OpsMetricsSource` polling Fleetforge `read` endpoints with zero LLM tokens."""

    def __init__(
        self,
        base_url: str,
        read_token: str,
        *,
        project: str | None = None,
        telemetry_device_id: str | None = None,
        telemetry_metric: str | None = None,
        title: str = "Fleetforge Ops",
        refresh_s: int = 60,
        allow_insecure_loopback: bool = False,
        timeout_s: float = 10.0,
        ca_cert_path: str | Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = validate_outbound_base_url(
            base_url,
            allow_insecure_loopback=allow_insecure_loopback,
        )
        self._read_token = validate_publisher_token(read_token)
        self._project = project
        self._telemetry_device_id = telemetry_device_id
        self._telemetry_metric = telemetry_metric
        self._title = title
        self._refresh_s = refresh_s

        parsed = urllib.parse.urlsplit(self._base_url)
        is_loopback = (parsed.hostname or "").strip("[]").lower() in {
            "127.0.0.1",
            "localhost",
            "::1",
        }
        verify: bool | str = str(ca_cert_path) if ca_cert_path is not None else True
        kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": timeout_s,
            "trust_env": not is_loopback,
            "verify": verify,
        }
        if transport is not None:
            kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> FleetforgeHttpOpsSource:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def _get_json(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = await self._client.get(
            path,
            params=params,
            headers={"Authorization": f"Bearer {self._read_token}"},
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def poll(self) -> OpsSnapshot:
        """Fetch devices, KPIs, and optional telemetry series without calling any LLM."""
        proj_params = {"project": self._project} if self._project else None
        devices_data = await self._get_json("/v1/devices", params=proj_params)
        kpis_data = await self._get_json("/v1/devices/kpis", params=proj_params)

        devices = devices_data.get("devices", [])
        if not isinstance(devices, list):
            devices = []

        total_devices = len(devices)
        online_devices = sum(1 for d in devices if d.get("online") is True)
        total_faults = sum(_fault_total(d) for d in devices if isinstance(d, dict))

        metrics: list[MetricSample] = [
            MetricSample(
                id="fleet_online",
                label="Online Boards",
                value=f"{online_devices}/{total_devices}",
                meta="live" if total_devices else "empty",
            ),
            MetricSample(
                id="fleet_faults",
                label="Fault Resets",
                value=str(total_faults),
                meta="ok" if total_faults == 0 else "check logs",
            ),
        ]

        if self._telemetry_device_id and self._telemetry_metric:
            quoted_id = urllib.parse.quote(self._telemetry_device_id, safe="")
            series = await self._get_json(
                f"/v1/devices/{quoted_id}/telemetry",
                params={"name": self._telemetry_metric, "limit": 24},
            )
            raw_samples = series.get("samples", [])
            if isinstance(raw_samples, list) and raw_samples:
                # API returns newest first; reverse for left-to-right sparkline progression.
                ordered = list(reversed(raw_samples[:24]))
                valid_vals: list[float] = []
                latest_val: Any = None
                for item in ordered:
                    if not isinstance(item, dict):
                        continue
                    raw_val = item.get("value")
                    if isinstance(raw_val, bool) or raw_val is None:
                        continue
                    try:
                        fval = float(raw_val)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if not math.isfinite(fval):
                        continue
                    valid_vals.append(fval)
                    latest_val = raw_val
                if valid_vals:
                    spark_pts = tuple(round(v) for v in valid_vals)
                    metrics.append(
                        MetricSample(
                            id=f"tel_{self._telemetry_metric}",
                            label=self._telemetry_metric,
                            value=str(latest_val),
                            meta=self._telemetry_device_id,
                            spark=spark_pts,
                        )
                    )

        now_iso = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%MZ")
        alerts = _extract_alerts(
            [d for d in devices if isinstance(d, dict)],
            observed_at=now_iso,
        )
        subtitle = f"Project {self._project} - {now_iso}" if self._project else now_iso
        return OpsSnapshot(
            title=self._title,
            subtitle=subtitle,
            metrics=tuple(metrics),
            alerts=alerts,
            kpis=kpis_data,
            refresh_s=self._refresh_s,
        )


class HttpSurfacePublisher:
    """`SurfacePublisher` pushing `ui_readonly=True` surfaces over outbound HTTPS `PUT`."""

    def __init__(self, client: OutboundSurfaceClient) -> None:
        self._client = client

    async def publish(self, device_id: str, document: dict[str, Any]) -> dict[str, Any]:
        return await self._client.put_surface(
            device_id,
            document,
            fmt="micro",
            ui_readonly=True,
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Fleetforge Ops metrics collector & ADK incident card bridge"
    )
    parser.add_argument("--base-url", required=True, help="Fleetforge API base URL (https://)")
    parser.add_argument("--device-id", required=True, help="Target MicroSurface device_id")
    parser.add_argument("--project", default=None, help="Optional project slug")
    parser.add_argument("--telemetry-device-id", default=None, help="Optional device for sparkline")
    parser.add_argument("--telemetry-metric", default=None, help="Optional metric name")
    parser.add_argument(
        "--read-token-env",
        default="FLEETFORGE_READ_TOKEN",
        help="Env var holding read-scoped ffa_ token",
    )
    parser.add_argument(
        "--write-token-env",
        default="FLEETFORGE_WRITE_TOKEN",
        help="Env var holding ui:write-scoped ffa_ token",
    )
    parser.add_argument("--adk-model", default=None, help="Optional ADK model ID for transitions")
    parser.add_argument("--interval-s", type=float, default=60.0, help="Poll interval seconds")
    parser.add_argument("--once", action="store_true", help="Run a single poll+publish cycle")
    parser.add_argument(
        "--allow-insecure-loopback",
        action="store_true",
        help="Allow http:// only for localhost/127.0.0.1/::1",
    )
    parser.add_argument("--ca-cert", default=None, help="Optional local-CA PEM bundle path")
    return parser


async def _run_cli(args: argparse.Namespace) -> int:
    read_token = os.environ.get(args.read_token_env, "")
    write_token = os.environ.get(args.write_token_env, "")
    if not read_token or not write_token:
        print(
            "Both read and ui:write token env vars must be set and non-empty.",
            file=sys.stderr,
        )
        return 2

    explainer: IncidentExplainer | None = None
    if args.adk_model:
        explainer = GoogleAdkIncidentExplainer(model=args.adk_model)

    async with (
        FleetforgeHttpOpsSource(
            args.base_url,
            read_token,
            project=args.project,
            telemetry_device_id=args.telemetry_device_id,
            telemetry_metric=args.telemetry_metric,
            refresh_s=max(10, int(args.interval_s)),
            allow_insecure_loopback=args.allow_insecure_loopback,
            ca_cert_path=args.ca_cert,
        ) as source,
        OutboundSurfaceClient(
            args.base_url,
            write_token,
            allow_insecure_loopback=args.allow_insecure_loopback,
            ca_cert_path=args.ca_cert,
        ) as client,
    ):
        bridge = OpsSurfaceBridge(
            source=source,
            publisher=HttpSurfacePublisher(client),
            explainer=explainer,
        )
        while True:
            result = await bridge.step(args.device_id)
            print(
                f"published device={result.device_id} blocks={len(result.document.blocks)} "
                f"explainer_calls={result.explainer_calls} opened={len(result.opened_alert_ids)}"
            )
            if args.once:
                return 0
            await asyncio.sleep(max(1.0, float(args.interval_s)))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
