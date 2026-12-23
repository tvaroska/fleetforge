"""Pure Prometheus 0.0.4 exposition helpers, ingestor registry, and API fleet collector (`P-1`).

Transport-agnostic core: zero `fastapi`, `fleetforge.api`, or `fleetforge.ingestor` imports.
Enforces strict label escaping, finite numeric formatting, `[a-z][a-z0-9_]{0,30}`
telemetry key validation, and bounded series cardinality so malformed or high-cardinality
device input can never poison scrapes or exhaust memory.
"""

from __future__ import annotations

import datetime as dt
import hmac
import math
import re
import threading
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fleetforge.config import Settings
from fleetforge.db.models import Device, Project
from fleetforge.identity import is_valid_device_id
from fleetforge.presence import is_online
from fleetforge.retention import TELEMETRY_RETENTION

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

TELEMETRY_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")

WAVE_LATENCY_BUCKETS: tuple[float, ...] = (
    5.0,
    15.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    1800.0,
)
BROKER_LAG_BUCKETS: tuple[float, ...] = (
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    15.0,
    60.0,
)

INGEST_CHANNELS: frozenset[str] = frozenset(
    {"announce", "hb", "presence", "status", "ack", "telemetry", "log", "unknown"}
)
INGEST_OUTCOMES: frozenset[str] = frozenset({"ok", "dropped", "rate_limited", "error"})
DEPLOY_OUTCOMES: tuple[str, ...] = ("confirmed", "rolled_back", "failed", "cancelled")
DEVICE_STATES: tuple[str, ...] = ("online", "offline", "safe_mode", "decommissioned")

ALL_METRIC_NAMES: frozenset[str] = frozenset(
    {
        "fleetforge_ingestor_up",
        "fleetforge_ingestor_last_message_timestamp_seconds",
        "fleetforge_ingest_messages_total",
        "fleetforge_broker_lag_seconds",
        "fleetforge_broker_lag_last_seconds",
        "fleetforge_deploy_confirms_total",
        "fleetforge_deploy_rollbacks_total",
        "fleetforge_deploy_outcomes_total",
        "fleetforge_device_telemetry",
        "fleetforge_telemetry_series_dropped_total",
        "fleetforge_telemetry_rejected_total",
        "fleetforge_devices_total",
        "fleetforge_wave_latency_seconds",
        "fleetforge_open_rollouts",
        "fleetforge_last_heartbeat_age_seconds",
    }
)


def escape_label_value(value: str) -> str:
    """Escape a Prometheus label value and strip carriage returns and NUL bytes."""
    cleaned = value.replace("\x00", "").replace("\r", "")
    return cleaned.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _escape_help_text(value: str) -> str:
    cleaned = value.replace("\x00", "").replace("\r", "")
    return cleaned.replace("\\", "\\\\").replace("\n", "\\n")


def format_sample_value(value: float | int) -> str | None:
    """Format a finite numeric sample value, returning `None` for bool/NaN/Inf."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        return None
    normalized = 0.0 if value == 0.0 else value
    return str(normalized)


def verify_bearer_token(auth_header: str | None, expected_token: str | None) -> bool:
    """Constant-time check for `Bearer <token>` against a configured secret."""
    if not expected_token or not auth_header:
        return False
    expected = expected_token.strip()
    if not expected:
        return False
    scheme, sep, presented = auth_header.partition(" ")
    if not sep or scheme.lower() != "bearer" or not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def _format_labels(labels: Mapping[str, str]) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{escape_label_value(v)}"' for k, v in labels.items()]
    return "{" + ",".join(parts) + "}"


def _append_family_header(lines: list[str], name: str, metric_type: str, help_text: str) -> None:
    lines.append(f"# HELP {name} {_escape_help_text(help_text)}")
    lines.append(f"# TYPE {name} {metric_type}")


def _append_histogram_series(
    lines: list[str],
    name: str,
    buckets: tuple[float, ...],
    base_labels: Mapping[str, str],
    cumulative_counts: Iterable[int],
    total_count: int,
    total_sum: float,
) -> None:
    for bound, cum_count in zip(buckets, cumulative_counts, strict=True):
        bucket_labels = {**base_labels, "le": str(bound)}
        lines.append(f"{name}_bucket{_format_labels(bucket_labels)} {cum_count}")
    inf_labels = {**base_labels, "le": "+Inf"}
    lines.append(f"{name}_bucket{_format_labels(inf_labels)} {total_count}")
    label_suffix = _format_labels(base_labels)
    sum_text = format_sample_value(total_sum) or "0.0"
    lines.append(f"{name}_sum{label_suffix} {sum_text}")
    lines.append(f"{name}_count{label_suffix} {total_count}")


@dataclass
class _HistogramState:
    buckets: tuple[float, ...]
    counts: list[int] = field(init=False)
    total_count: int = 0
    total_sum: float = 0.0

    def __post_init__(self) -> None:
        self.counts = [0 for _ in self.buckets]

    def observe(self, value: float) -> None:
        if isinstance(value, bool) or not math.isfinite(value):
            return
        clamped = max(0.0, float(value))
        self.total_count += 1
        self.total_sum += clamped
        for idx, bound in enumerate(self.buckets):
            if clamped <= bound:
                self.counts[idx] += 1


class IngestorMetrics:
    """Thread-safe in-memory Prometheus metrics registry for the MQTT ingestor."""

    def __init__(self, *, max_telemetry_series: int = 2000) -> None:
        self._lock = threading.Lock()
        self._max_telemetry_series = max(1, int(max_telemetry_series))
        self._last_message_ts: float = 0.0
        self._ingest_messages: dict[tuple[str, str], int] = {}
        self._broker_lag_hist = _HistogramState(BROKER_LAG_BUCKETS)
        self._broker_lag_last: dict[str, float] = {}
        self._deploy_confirms: dict[str, int] = {}
        self._deploy_rollbacks: dict[str, int] = {}
        self._deploy_outcomes: dict[tuple[str, str], int] = {}
        self._telemetry: dict[tuple[str, str, str], float | int] = {}
        self._telemetry_series_dropped: int = 0
        self._telemetry_rejected: int = 0

    def touch_message(self, received_at: dt.datetime) -> None:
        ts = received_at.timestamp()
        if not math.isfinite(ts):
            return
        with self._lock:
            if ts > self._last_message_ts:
                self._last_message_ts = ts

    def record_ingest(self, channel: str, outcome: str) -> None:
        safe_channel = channel if channel in INGEST_CHANNELS else "unknown"
        safe_outcome = outcome if outcome in INGEST_OUTCOMES else "error"
        key = (safe_channel, safe_outcome)
        with self._lock:
            self._ingest_messages[key] = self._ingest_messages.get(key, 0) + 1

    def observe_broker_lag(self, channel: str, lag_seconds: float) -> None:
        if isinstance(lag_seconds, bool) or not math.isfinite(lag_seconds):
            return
        safe_channel = channel if channel in INGEST_CHANNELS else "unknown"
        clamped = max(0.0, float(lag_seconds))
        with self._lock:
            self._broker_lag_hist.observe(clamped)
            self._broker_lag_last[safe_channel] = clamped

    def record_deploy_outcome(self, project: str, outcome: str) -> None:
        if outcome not in DEPLOY_OUTCOMES:
            return
        with self._lock:
            key = (project, outcome)
            self._deploy_outcomes[key] = self._deploy_outcomes.get(key, 0) + 1
            if outcome == "confirmed":
                self._deploy_confirms[project] = self._deploy_confirms.get(project, 0) + 1
            elif outcome == "rolled_back":
                self._deploy_rollbacks[project] = self._deploy_rollbacks.get(project, 0) + 1

    def record_telemetry_rejected(self, count: int = 1) -> None:
        if count <= 0:
            return
        with self._lock:
            self._telemetry_rejected += count

    def record_telemetry_sample(
        self,
        *,
        project: str,
        device_id: str,
        metric: str,
        value: float | int,
    ) -> bool:
        if (
            not is_valid_device_id(device_id)
            or TELEMETRY_KEY_RE.fullmatch(metric) is None
            or format_sample_value(value) is None
        ):
            with self._lock:
                self._telemetry_rejected += 1
            return False

        key = (project, device_id, metric)
        with self._lock:
            if key not in self._telemetry and len(self._telemetry) >= self._max_telemetry_series:
                self._telemetry_series_dropped += 1
                return False
            self._telemetry[key] = value
            return True

    def render(self) -> str:
        """Render the registry in Prometheus 0.0.4 text format."""
        with self._lock:
            last_msg_ts = self._last_message_ts
            ingest_items = sorted(self._ingest_messages.items())
            lag_counts = list(self._broker_lag_hist.counts)
            lag_total_count = self._broker_lag_hist.total_count
            lag_total_sum = self._broker_lag_hist.total_sum
            lag_last_items = sorted(self._broker_lag_last.items())
            confirms_items = sorted(self._deploy_confirms.items())
            rollbacks_items = sorted(self._deploy_rollbacks.items())
            outcome_items = sorted(self._deploy_outcomes.items())
            telemetry_items = sorted(self._telemetry.items())
            series_dropped = self._telemetry_series_dropped
            telemetry_rejected = self._telemetry_rejected

        lines: list[str] = []

        _append_family_header(
            lines, "fleetforge_ingestor_up", "gauge", "Whether the Fleetforge ingestor is up."
        )
        lines.append("fleetforge_ingestor_up 1")

        _append_family_header(
            lines,
            "fleetforge_ingestor_last_message_timestamp_seconds",
            "gauge",
            "Unix timestamp of the last MQTT message processed by the ingestor.",
        )
        lines.append(
            "fleetforge_ingestor_last_message_timestamp_seconds "
            f"{format_sample_value(last_msg_ts) or '0.0'}"
        )

        _append_family_header(
            lines,
            "fleetforge_ingest_messages_total",
            "counter",
            "Total inbound MQTT messages processed by channel and outcome.",
        )
        for (channel, outcome), count in ingest_items:
            labels = _format_labels({"channel": channel, "outcome": outcome})
            lines.append(f"fleetforge_ingest_messages_total{labels} {count}")

        _append_family_header(
            lines,
            "fleetforge_broker_lag_seconds",
            "histogram",
            "Observed broker/ingest lag in seconds from event timestamps or sample age.",
        )
        _append_histogram_series(
            lines,
            "fleetforge_broker_lag_seconds",
            BROKER_LAG_BUCKETS,
            {},
            lag_counts,
            lag_total_count,
            lag_total_sum,
        )

        _append_family_header(
            lines,
            "fleetforge_broker_lag_last_seconds",
            "gauge",
            "Most recent observed lag in seconds per MQTT channel.",
        )
        for channel, lag in lag_last_items:
            labels = _format_labels({"channel": channel})
            lines.append(f"fleetforge_broker_lag_last_seconds{labels} {format_sample_value(lag)}")

        _append_family_header(
            lines,
            "fleetforge_deploy_confirms_total",
            "counter",
            "Total confirmed OTA deployments recorded per project.",
        )
        for project, count in confirms_items:
            lines.append(
                f"fleetforge_deploy_confirms_total{_format_labels({'project': project})} {count}"
            )

        _append_family_header(
            lines,
            "fleetforge_deploy_rollbacks_total",
            "counter",
            "Total rolled-back OTA deployments recorded per project.",
        )
        for project, count in rollbacks_items:
            lines.append(
                f"fleetforge_deploy_rollbacks_total{_format_labels({'project': project})} {count}"
            )

        _append_family_header(
            lines,
            "fleetforge_deploy_outcomes_total",
            "counter",
            "Total terminal OTA deployment outcomes recorded per project and outcome.",
        )
        for (project, outcome), count in outcome_items:
            labels = _format_labels({"project": project, "outcome": outcome})
            lines.append(f"fleetforge_deploy_outcomes_total{labels} {count}")

        _append_family_header(
            lines,
            "fleetforge_device_telemetry",
            "gauge",
            "Latest numeric device telemetry sample per project, device_id, and metric.",
        )
        for (project, device_id, metric), value in telemetry_items:
            formatted = format_sample_value(value)
            if formatted is None:
                continue
            labels = _format_labels({"project": project, "device_id": device_id, "metric": metric})
            lines.append(f"fleetforge_device_telemetry{labels} {formatted}")

        _append_family_header(
            lines,
            "fleetforge_telemetry_series_dropped_total",
            "counter",
            "Total distinct telemetry series dropped after reaching the cardinality cap.",
        )
        lines.append(f"fleetforge_telemetry_series_dropped_total {series_dropped}")

        _append_family_header(
            lines,
            "fleetforge_telemetry_rejected_total",
            "counter",
            "Total device telemetry samples rejected for invalid metric name, device_id, or non-finite value.",
        )
        lines.append(f"fleetforge_telemetry_rejected_total {telemetry_rejected}")

        return "\n".join(lines) + "\n"


@dataclass(frozen=True, slots=True)
class WaveLatencySummary:
    """Cumulative bucket counts, count, and sum for one project's wave latency histogram."""

    cumulative_buckets: tuple[int, ...]
    total_count: int
    total_sum: float


@dataclass(frozen=True, slots=True)
class ApiMetricsSnapshot:
    """Pure snapshot of API-side fleet, rollout, deploy, and telemetry metrics."""

    device_counts: Mapping[tuple[str, str], int]
    deploy_outcomes: Mapping[tuple[str, str], int]
    wave_latencies: Mapping[str, WaveLatencySummary]
    open_rollouts: Mapping[str, int]
    last_heartbeat_ages: Mapping[str, float]
    telemetry_samples: Mapping[tuple[str, str, str], float | int]
    telemetry_series_dropped: int = 0
    telemetry_rejected: int = 0

    @classmethod
    def empty(cls) -> ApiMetricsSnapshot:
        return cls(
            device_counts={},
            deploy_outcomes={},
            wave_latencies={},
            open_rollouts={},
            last_heartbeat_ages={},
            telemetry_samples={},
            telemetry_series_dropped=0,
            telemetry_rejected=0,
        )


def render_api_metrics_snapshot(snapshot: ApiMetricsSnapshot) -> str:
    """Render an `ApiMetricsSnapshot` in Prometheus 0.0.4 text format."""
    lines: list[str] = []

    _append_family_header(
        lines,
        "fleetforge_devices_total",
        "gauge",
        "Current count of enrolled devices by project and derived state.",
    )
    for (project, state), count in sorted(snapshot.device_counts.items()):
        labels = _format_labels({"project": project, "state": state})
        lines.append(f"fleetforge_devices_total{labels} {count}")

    confirms: dict[str, int] = {}
    rollbacks: dict[str, int] = {}
    for (project, outcome), count in snapshot.deploy_outcomes.items():
        if outcome == "confirmed":
            confirms[project] = confirms.get(project, 0) + count
        elif outcome == "rolled_back":
            rollbacks[project] = rollbacks.get(project, 0) + count

    _append_family_header(
        lines,
        "fleetforge_deploy_confirms_total",
        "counter",
        "Total confirmed OTA deployments recorded per project.",
    )
    for project, count in sorted(confirms.items()):
        lines.append(
            f"fleetforge_deploy_confirms_total{_format_labels({'project': project})} {count}"
        )

    _append_family_header(
        lines,
        "fleetforge_deploy_rollbacks_total",
        "counter",
        "Total rolled-back OTA deployments recorded per project.",
    )
    for project, count in sorted(rollbacks.items()):
        lines.append(
            f"fleetforge_deploy_rollbacks_total{_format_labels({'project': project})} {count}"
        )

    _append_family_header(
        lines,
        "fleetforge_deploy_outcomes_total",
        "counter",
        "Total terminal OTA deployment outcomes recorded per project and outcome.",
    )
    for (project, outcome), count in sorted(snapshot.deploy_outcomes.items()):
        if outcome not in DEPLOY_OUTCOMES:
            continue
        labels = _format_labels({"project": project, "outcome": outcome})
        lines.append(f"fleetforge_deploy_outcomes_total{labels} {count}")

    _append_family_header(
        lines,
        "fleetforge_wave_latency_seconds",
        "histogram",
        "End-to-end OTA wave completion latency from requested to terminal state in seconds.",
    )
    for project, summary in sorted(snapshot.wave_latencies.items()):
        _append_histogram_series(
            lines,
            "fleetforge_wave_latency_seconds",
            WAVE_LATENCY_BUCKETS,
            {"project": project},
            summary.cumulative_buckets,
            summary.total_count,
            summary.total_sum,
        )

    _append_family_header(
        lines,
        "fleetforge_open_rollouts",
        "gauge",
        "Current count of open cohort rollouts per project.",
    )
    for project, count in sorted(snapshot.open_rollouts.items()):
        lines.append(f"fleetforge_open_rollouts{_format_labels({'project': project})} {count}")

    _append_family_header(
        lines,
        "fleetforge_last_heartbeat_age_seconds",
        "gauge",
        "Seconds since the newest device last_seen timestamp per project.",
    )
    for project, age_s in sorted(snapshot.last_heartbeat_ages.items()):
        formatted = format_sample_value(max(0.0, float(age_s)))
        if formatted is not None:
            lines.append(
                "fleetforge_last_heartbeat_age_seconds"
                f"{_format_labels({'project': project})} {formatted}"
            )

    _append_family_header(
        lines,
        "fleetforge_device_telemetry",
        "gauge",
        "Latest numeric device telemetry sample per project, device_id, and metric.",
    )
    for (project, device_id, metric), value in sorted(snapshot.telemetry_samples.items()):
        if not is_valid_device_id(device_id) or TELEMETRY_KEY_RE.fullmatch(metric) is None:
            continue
        formatted = format_sample_value(value)
        if formatted is None:
            continue
        labels = _format_labels({"project": project, "device_id": device_id, "metric": metric})
        lines.append(f"fleetforge_device_telemetry{labels} {formatted}")

    _append_family_header(
        lines,
        "fleetforge_telemetry_series_dropped_total",
        "counter",
        "Total distinct telemetry series dropped after reaching the cardinality cap.",
    )
    lines.append(f"fleetforge_telemetry_series_dropped_total {snapshot.telemetry_series_dropped}")

    _append_family_header(
        lines,
        "fleetforge_telemetry_rejected_total",
        "counter",
        "Total device telemetry samples rejected for invalid metric name, device_id, or non-finite value.",
    )
    lines.append(f"fleetforge_telemetry_rejected_total {snapshot.telemetry_rejected}")

    return "\n".join(lines) + "\n"


_DEPLOY_OUTCOMES_SQL = text(
    """
    SELECT d.project_id, e.state, COUNT(*) AS cnt
      FROM deploy_events AS e
      JOIN devices AS d ON d.device_id = e.device_id
     WHERE d.project_id = ANY(:project_ids)
       AND e.is_terminal
       AND e.state = ANY(:outcomes)
     GROUP BY d.project_id, e.state
    """
)

_WAVE_LATENCY_SQL = text(
    """
    WITH recent_terminal AS (
        SELECT t.device_id,
               t.cmd_id,
               t.at AS terminal_at,
               d.project_id
          FROM deploy_events AS t
          JOIN devices AS d ON d.device_id = t.device_id
         WHERE d.project_id = ANY(:project_ids)
           AND t.is_terminal
           AND t.cmd_id IS NOT NULL
    ),
    pairs AS (
        SELECT rt.project_id,
               GREATEST(0.0, EXTRACT(EPOCH FROM (rt.terminal_at - req.at))) AS latency_s
          FROM recent_terminal AS rt
          JOIN LATERAL (
              SELECT r.at
                FROM deploy_events AS r
               WHERE r.device_id = rt.device_id
                 AND r.cmd_id = rt.cmd_id
                 AND r.state = 'requested'
               ORDER BY r.at DESC, r.id DESC
               LIMIT 1
          ) AS req ON TRUE
    )
    SELECT project_id,
           COUNT(*) AS total_count,
           COALESCE(SUM(latency_s), 0.0) AS total_sum,
           COUNT(*) FILTER (WHERE latency_s <= :b0) AS b0,
           COUNT(*) FILTER (WHERE latency_s <= :b1) AS b1,
           COUNT(*) FILTER (WHERE latency_s <= :b2) AS b2,
           COUNT(*) FILTER (WHERE latency_s <= :b3) AS b3,
           COUNT(*) FILTER (WHERE latency_s <= :b4) AS b4,
           COUNT(*) FILTER (WHERE latency_s <= :b5) AS b5,
           COUNT(*) FILTER (WHERE latency_s <= :b6) AS b6,
           COUNT(*) FILTER (WHERE latency_s <= :b7) AS b7
      FROM pairs
     GROUP BY project_id
    """
)

_OPEN_ROLLOUTS_SQL = text(
    """
    SELECT project_id, COUNT(*) AS cnt
      FROM project_rollouts
     WHERE project_id = ANY(:project_ids)
       AND status = 'open'
     GROUP BY project_id
    """
)

_TELEMETRY_LATEST_SQL = text(
    """
    SELECT d.project_id, m.device_id, m.name, m.value
      FROM device_metrics AS m
      JOIN devices AS d ON d.device_id = m.device_id
     WHERE d.project_id = ANY(:project_ids)
       AND d.decommissioned_at IS NULL
       AND m.sample_at > :since
     ORDER BY m.sample_at DESC, m.device_id ASC, m.name ASC
     LIMIT :fetch_limit
    """
)

_TELEMETRY_TOTAL_SQL = text(
    """
    SELECT COUNT(*) AS cnt
      FROM device_metrics AS m
      JOIN devices AS d ON d.device_id = m.device_id
     WHERE d.project_id = ANY(:project_ids)
       AND d.decommissioned_at IS NULL
       AND m.sample_at > :since
    """
)


async def collect_api_metrics(
    session: AsyncSession,
    *,
    project_ids: Collection[uuid.UUID] | None,
    settings: Settings,
    now: dt.datetime,
) -> str:
    """Query PostgreSQL for scoped fleet metrics and render Prometheus 0.0.4 text."""
    if project_ids is not None and len(project_ids) == 0:
        return render_api_metrics_snapshot(ApiMetricsSnapshot.empty())

    proj_stmt = select(Project.id, Project.slug).order_by(Project.slug)
    if project_ids is not None:
        proj_stmt = proj_stmt.where(Project.id.in_(list(project_ids)))
    proj_rows = (await session.execute(proj_stmt)).all()
    if not proj_rows:
        return render_api_metrics_snapshot(ApiMetricsSnapshot.empty())

    slugs: dict[uuid.UUID, str] = {row.id: row.slug for row in proj_rows}
    scoped_ids = list(slugs.keys())

    device_counts: dict[tuple[str, str], int] = {
        (slug, state): 0 for slug in slugs.values() for state in DEVICE_STATES
    }
    newest_seen_by_project: dict[str, dt.datetime] = {}

    devices = (await session.scalars(select(Device).where(Device.project_id.in_(scoped_ids)))).all()
    for dev in devices:
        slug = slugs.get(dev.project_id)
        if slug is None:
            continue
        if dev.decommissioned_at is not None:
            state = "decommissioned"
        elif dev.safe_mode is True:
            state = "safe_mode"
        elif is_online(dev, now=now, tolerance=settings.presence_tolerance):
            state = "online"
        else:
            state = "offline"
        device_counts[(slug, state)] = device_counts.get((slug, state), 0) + 1

        if dev.decommissioned_at is None and dev.last_seen is not None:
            prev = newest_seen_by_project.get(slug)
            if prev is None or dev.last_seen > prev:
                newest_seen_by_project[slug] = dev.last_seen

    last_heartbeat_ages = {
        slug: max(0.0, (now - last_seen).total_seconds())
        for slug, last_seen in newest_seen_by_project.items()
    }

    deploy_outcomes: dict[tuple[str, str], int] = {
        (slug, outcome): 0 for slug in slugs.values() for outcome in DEPLOY_OUTCOMES
    }
    outcome_rows = (
        await session.execute(
            _DEPLOY_OUTCOMES_SQL,
            {"project_ids": scoped_ids, "outcomes": list(DEPLOY_OUTCOMES)},
        )
    ).all()
    for row in outcome_rows:
        slug = slugs.get(row.project_id)
        if slug is not None and row.state in DEPLOY_OUTCOMES:
            deploy_outcomes[(slug, row.state)] = int(row.cnt)

    wave_latencies: dict[str, WaveLatencySummary] = {
        slug: WaveLatencySummary(
            cumulative_buckets=tuple(0 for _ in WAVE_LATENCY_BUCKETS),
            total_count=0,
            total_sum=0.0,
        )
        for slug in slugs.values()
    }
    wave_params: dict[str, object] = {
        "project_ids": scoped_ids,
        **{f"b{idx}": bound for idx, bound in enumerate(WAVE_LATENCY_BUCKETS)},
    }
    wave_rows = (await session.execute(_WAVE_LATENCY_SQL, wave_params)).all()
    for row in wave_rows:
        slug = slugs.get(row.project_id)
        if slug is None:
            continue
        mapping = row._mapping
        buckets = tuple(int(mapping[f"b{idx}"]) for idx in range(len(WAVE_LATENCY_BUCKETS)))
        wave_latencies[slug] = WaveLatencySummary(
            cumulative_buckets=buckets,
            total_count=int(mapping["total_count"]),
            total_sum=max(0.0, float(mapping["total_sum"])),
        )

    open_rollouts: dict[str, int] = dict.fromkeys(slugs.values(), 0)
    rollout_rows = (await session.execute(_OPEN_ROLLOUTS_SQL, {"project_ids": scoped_ids})).all()
    for row in rollout_rows:
        slug = slugs.get(row.project_id)
        if slug is not None:
            open_rollouts[slug] = int(row.cnt)

    max_series = max(1, int(settings.metrics_telemetry_max_series))
    since = now - TELEMETRY_RETENTION
    fetch_limit = max_series + 256
    telemetry_rows = (
        await session.execute(
            _TELEMETRY_LATEST_SQL,
            {"project_ids": scoped_ids, "since": since, "fetch_limit": fetch_limit},
        )
    ).all()

    telemetry_samples: dict[tuple[str, str, str], float | int] = {}
    telemetry_rejected = 0
    telemetry_dropped = 0
    for row in telemetry_rows:
        slug = slugs.get(row.project_id)
        if slug is None:
            continue
        if (
            not is_valid_device_id(row.device_id)
            or TELEMETRY_KEY_RE.fullmatch(row.name) is None
            or format_sample_value(row.value) is None
        ):
            telemetry_rejected += 1
            continue
        if len(telemetry_samples) >= max_series:
            telemetry_dropped += 1
            continue
        telemetry_samples[(slug, row.device_id, row.name)] = float(row.value)

    if len(telemetry_rows) >= fetch_limit:
        total_cnt = int(
            (
                await session.scalar(
                    _TELEMETRY_TOTAL_SQL, {"project_ids": scoped_ids, "since": since}
                )
            )
            or 0
        )
        unfetched = max(0, total_cnt - len(telemetry_rows))
        telemetry_dropped += unfetched

    snapshot = ApiMetricsSnapshot(
        device_counts=device_counts,
        deploy_outcomes=deploy_outcomes,
        wave_latencies=wave_latencies,
        open_rollouts=open_rollouts,
        last_heartbeat_ages=last_heartbeat_ages,
        telemetry_samples=telemetry_samples,
        telemetry_series_dropped=telemetry_dropped,
        telemetry_rejected=telemetry_rejected,
    )
    return render_api_metrics_snapshot(snapshot)
