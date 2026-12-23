"""Read-only Ops metrics collector bridge and optional Google ADK incident explainer (`UI-7`).

Pure domain module: never imports `fastapi` or `fleetforge.api`. Defines Ports, Adapters and
Contracts for polling Ops metrics (`0` LLM tokens on steady polls), invoking an incident
explainer strictly on transitions into `OPENED`, and publishing `ui_readonly=True` MicroSurface
documents with empty `verbs`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from fleetforge.a2ui_bindings import clamp_ascii, sanitize_block_id
from fleetforge.surfaces import (
    DEFAULT_REFRESH_S,
    INT32_MAX,
    INT32_MIN,
    MAX_BLOCKS,
    MAX_LABEL_LEN,
    MAX_META_LEN,
    MAX_REFRESH_S,
    MAX_SPARK_POINTS,
    MAX_SUBTITLE_LEN,
    MAX_TITLE_LEN,
    MAX_VALUE_LEN,
    MIN_REFRESH_S,
    SurfaceBlock,
    SurfaceDocument,
    compute_visual_etag,
    document_to_storage_payload,
    surface_document_to_wire_dict,
    validate_surface_document,
)

logger = logging.getLogger(__name__)

AlertState = Literal["CLOSED", "OPENED", "ACKED"]

_DEFAULT_ADK_INSTRUCTION = (
    "You summarize embedded fleet operational incidents in one plain-English sentence "
    "(under 120 ASCII characters) stating likely cause and next check. Never emit commands "
    "or secrets."
)


@dataclass(frozen=True, slots=True)
class AlertEvent:
    """Single operational alert state observation."""

    alert_id: str
    state: AlertState
    title: str
    severity: str
    metric: str
    value: str
    threshold: str
    occurred_at: dt.datetime | str
    summary: str = ""


@dataclass(frozen=True, slots=True)
class MetricSample:
    """One operational metric tile with optional integer sparkline samples."""

    id: str
    label: str
    value: str
    meta: str = ""
    spark: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class OpsSnapshot:
    """Aggregated read-only operational snapshot polled from Fleetforge endpoints."""

    title: str
    subtitle: str = ""
    metrics: tuple[MetricSample, ...] = ()
    alerts: tuple[AlertEvent, ...] = ()
    kpis: dict[str, Any] | None = None
    refresh_s: int = 60


@dataclass(frozen=True, slots=True)
class OpsStepResult:
    """Result of one `OpsSurfaceBridge.step()` poll-and-publish cycle."""

    device_id: str
    snapshot: OpsSnapshot
    document: SurfaceDocument
    wire_payload: dict[str, Any]
    publish_response: dict[str, Any]
    explainer_calls: int
    fallback_used: int
    opened_alert_ids: tuple[str, ...]


class IncidentExplainer(Protocol):
    """Port for generating a brief plain-English incident summary on `OPENED` transitions."""

    async def explain(self, alert: AlertEvent, snapshot: OpsSnapshot) -> str: ...


class OpsMetricsSource(Protocol):
    """Port for polling read-only operational metrics and alert states."""

    async def poll(self) -> OpsSnapshot: ...


class SurfacePublisher(Protocol):
    """Port for publishing a validated MicroSurface v1 payload to a target device."""

    async def publish(self, device_id: str, document: dict[str, Any]) -> dict[str, Any]: ...


class GoogleAdkIncidentExplainer:
    """Optional Google ADK Adapter for incident explanation (`google-adk` imported lazily).

    Requires an explicit `model` identifier; never hardcodes model defaults and adds zero
    mandatory runtime dependency when ADK is not installed.
    """

    def __init__(
        self,
        *,
        model: str,
        timeout_s: float = 10.0,
        app_name: str = "fleetforge-ops",
        instruction: str = _DEFAULT_ADK_INSTRUCTION,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("GoogleAdkIncidentExplainer requires an explicit non-empty model")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self._model = model.strip()
        self._timeout_s = float(timeout_s)
        self._app_name = app_name.strip() or "fleetforge-ops"
        self._instruction = instruction

    def _build_runner(self) -> tuple[Any, Any, Any]:
        """Lazily import `google.adk` / `google.genai` and construct `(runner, session_service, types)`."""
        try:
            adk_agents = importlib.import_module("google.adk.agents")
            adk_runners = importlib.import_module("google.adk.runners")
            adk_sessions = importlib.import_module("google.adk.sessions")
            genai_types = importlib.import_module("google.genai.types")
        except ImportError as exc:
            raise RuntimeError(
                "google-adk is required for GoogleAdkIncidentExplainer; install google-adk first"
            ) from exc

        agent = adk_agents.Agent(
            name="fleetforge_ops_explainer",
            model=self._model,
            description="Summarizes Fleetforge operational alert transitions.",
            instruction=self._instruction,
        )
        session_service = adk_sessions.InMemorySessionService()
        runner = adk_runners.Runner(
            agent=agent,
            app_name=self._app_name,
            session_service=session_service,
        )
        return runner, session_service, genai_types

    def _format_prompt(self, alert: AlertEvent, snapshot: OpsSnapshot) -> str:
        when = (
            alert.occurred_at.isoformat()
            if isinstance(alert.occurred_at, dt.datetime)
            else str(alert.occurred_at)
        )
        metric_summary = ", ".join(f"{m.label}={m.value}" for m in snapshot.metrics[:6])
        parts = [
            f"Ops board: {clamp_ascii(snapshot.title, MAX_TITLE_LEN)}",
            f"Alert [{alert.severity}] {clamp_ascii(alert.title, MAX_LABEL_LEN)}",
            f"Metric {alert.metric}={alert.value} (threshold {alert.threshold}) at {when}",
        ]
        if alert.summary:
            parts.append(f"Context: {clamp_ascii(alert.summary, MAX_VALUE_LEN)}")
        if metric_summary:
            parts.append(f"Fleet metrics: {clamp_ascii(metric_summary, 200)}")
        return "\n".join(parts)

    async def explain(self, alert: AlertEvent, snapshot: OpsSnapshot) -> str:
        """Invoke the ADK Runner with a bounded timeout and sanitize to MicroSurface bounds."""
        runner, session_service, genai_types = self._build_runner()
        user_id = "ops-bridge"
        session_id = f"inc-{uuid.uuid4().hex[:12]}"
        await session_service.create_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )
        prompt = self._format_prompt(alert, snapshot)
        content = genai_types.Content(
            role="user",
            parts=[genai_types.Part(text=prompt)],
        )

        async def _collect_final() -> str:
            final_text = ""
            fallback_text = ""
            events = runner.run_async(
                user_id=user_id,
                session_id=session_id,
                new_message=content,
            )
            async for event in events:
                ev_content = getattr(event, "content", None)
                ev_parts = getattr(ev_content, "parts", None) or ()
                joined = " ".join(
                    str(getattr(part, "text", "") or "").strip()
                    for part in ev_parts
                    if getattr(part, "text", None)
                ).strip()
                if joined:
                    fallback_text = joined
                is_final = getattr(event, "is_final_response", None)
                if callable(is_final) and is_final() and joined:
                    final_text = joined
            return final_text or fallback_text

        raw_text = await asyncio.wait_for(_collect_final(), timeout=self._timeout_s)
        cleaned = clamp_ascii(raw_text, MAX_VALUE_LEN)
        if not cleaned:
            raise RuntimeError("ADK incident explainer returned empty text")
        return cleaned


def deterministic_incident_summary(alert: AlertEvent) -> str:
    """Build a deterministic, ASCII-safe fallback summary without stack traces or secrets."""
    sev = clamp_ascii(alert.severity or "warn", 12).upper() or "WARN"
    metric = clamp_ascii(alert.metric or alert.alert_id, 32)
    val = clamp_ascii(alert.value, 24)
    thr = clamp_ascii(alert.threshold, 24)
    base = f"{sev} {metric}={val}"
    if thr:
        base = f"{base} (thr {thr})"
    if alert.summary:
        extra = clamp_ascii(alert.summary, 64)
        if extra:
            base = f"{base}: {extra}"
    return clamp_ascii(base, MAX_VALUE_LEN)


def build_kpi_metrics(kpis: Mapping[str, Any] | None) -> tuple[MetricSample, ...]:
    """Convert a `/v1/devices/kpis` response mapping into bounded `MetricSample` tiles."""
    if not kpis:
        return ()
    out: list[MetricSample] = []
    delivery = kpis.get("delivery_success_pct")
    if delivery is not None:
        met = kpis.get("delivery_target_met")
        meta = "target >=90%" if met is None else ("ok >=90%" if met else "below 90%")
        out.append(
            MetricSample(
                id="kpi_delivery",
                label="Delivery Success",
                value=f"{delivery}%",
                meta=meta,
            )
        )
    safety = kpis.get("fleet_safety_pct")
    if safety is not None:
        met = kpis.get("safety_target_met")
        meta = "target 100%" if met is None else ("ok 100%" if met else "safety gap")
        out.append(
            MetricSample(
                id="kpi_safety",
                label="Fleet Safety",
                value=f"{safety}%",
                meta=meta,
            )
        )
    completed = kpis.get("total_completed")
    in_flight = kpis.get("in_flight")
    if completed is not None or in_flight is not None:
        out.append(
            MetricSample(
                id="kpi_txns",
                label="Deploys",
                value=f"{completed or 0} done",
                meta=f"{in_flight or 0} in flight",
            )
        )
    return tuple(out)


def _clamp_spark(raw_spark: tuple[int, ...] | list[int]) -> tuple[int, ...]:
    clamped: list[int] = []
    for sample in raw_spark[:MAX_SPARK_POINTS]:
        clamped.append(max(INT32_MIN, min(INT32_MAX, int(sample))))
    return tuple(clamped)


def build_ops_surface_document(
    snapshot: OpsSnapshot,
    explanations: Mapping[str, str] | None = None,
) -> SurfaceDocument:
    """Build a `ui_readonly=True`, zero-verb `SurfaceDocument` validated for MicroSurface v1."""
    title = clamp_ascii(snapshot.title, MAX_TITLE_LEN) or "Fleet Ops"
    subtitle = clamp_ascii(snapshot.subtitle, MAX_SUBTITLE_LEN)
    raw_refresh = snapshot.refresh_s if isinstance(snapshot.refresh_s, int) else DEFAULT_REFRESH_S
    refresh_s = max(MIN_REFRESH_S, min(MAX_REFRESH_S, raw_refresh))

    opened_alerts = [a for a in snapshot.alerts if a.state == "OPENED"]
    existing_ids = {m.id for m in snapshot.metrics}
    kpi_metrics = [m for m in build_kpi_metrics(snapshot.kpis) if m.id not in existing_ids]
    all_metrics = [*snapshot.metrics, *kpi_metrics]

    # Reserve block slots for active OPENED incident cards so they are never crowded out.
    reserved_cards = min(len(opened_alerts), MAX_BLOCKS)
    metric_limit = max(0, MAX_BLOCKS - reserved_cards)

    seen_ids: set[str] = set()
    blocks: list[SurfaceBlock] = []

    for idx, metric in enumerate(all_metrics[:metric_limit], start=1):
        block_id = sanitize_block_id(metric.id, idx, seen_ids)
        label = clamp_ascii(metric.label or metric.id, MAX_LABEL_LEN) or f"Metric {idx}"
        value = clamp_ascii(metric.value, MAX_VALUE_LEN)
        meta = clamp_ascii(metric.meta, MAX_META_LEN)
        spark = _clamp_spark(metric.spark)
        blocks.append(
            SurfaceBlock(
                kind="metric",
                id=block_id,
                label=label,
                value=value,
                meta=meta,
                verbs=(),
                spark=spark,
            )
        )

    explanation_map = explanations or {}
    for idx, alert in enumerate(opened_alerts[: max(0, MAX_BLOCKS - len(blocks))], start=1):
        block_id = sanitize_block_id(f"inc_{alert.alert_id}", len(blocks) + idx, seen_ids)
        label = clamp_ascii(alert.title or alert.alert_id, MAX_LABEL_LEN) or "Incident"
        summary_text = explanation_map.get(alert.alert_id) or deterministic_incident_summary(alert)
        value = clamp_ascii(summary_text, MAX_VALUE_LEN)
        meta = clamp_ascii(f"{alert.severity.upper()} {alert.state}", MAX_META_LEN)
        blocks.append(
            SurfaceBlock(
                kind="card",
                id=block_id,
                label=label,
                value=value,
                meta=meta,
                verbs=(),
            )
        )

    raw_doc: dict[str, Any] = {
        "v": 1,
        "title": title,
        "subtitle": subtitle,
        "refresh_s": refresh_s,
        "ui_readonly": True,
        "blocks": [
            {
                "kind": b.kind,
                "id": b.id,
                "label": b.label,
                "value": b.value,
                "meta": b.meta,
                "verbs": [],
                **({"spark": list(b.spark)} if b.spark else {}),
            }
            for b in blocks
        ],
    }
    return validate_surface_document(raw_doc)


class OpsSurfaceBridge:
    """Stateful poll-and-publish bridge invoking ADK strictly on transitions into `OPENED`."""

    def __init__(
        self,
        *,
        source: OpsMetricsSource,
        publisher: SurfacePublisher,
        explainer: IncidentExplainer | None = None,
        max_tracked_alerts: int = 256,
        explainer_timeout_s: float = 10.0,
    ) -> None:
        if max_tracked_alerts < 1:
            raise ValueError("max_tracked_alerts must be at least 1")
        if explainer_timeout_s <= 0:
            raise ValueError("explainer_timeout_s must be positive")
        self._source = source
        self._publisher = publisher
        self._explainer = explainer
        self._max_tracked_alerts = max_tracked_alerts
        self._explainer_timeout_s = float(explainer_timeout_s)
        self._alert_states: dict[str, AlertState] = {}
        self._explanations: dict[str, str] = {}

    @property
    def tracked_alert_count(self) -> int:
        return len(self._alert_states)

    def tracked_state(self, alert_id: str) -> AlertState | None:
        return self._alert_states.get(alert_id)

    def _prune_tracked_alerts(self) -> None:
        if len(self._alert_states) <= self._max_tracked_alerts:
            return
        # Never evict OPENED alerts: doing so would re-trigger explainer calls on the next poll.
        for state_priority in ("CLOSED", "ACKED"):
            for aid in list(self._alert_states):
                if len(self._alert_states) <= self._max_tracked_alerts:
                    return
                if self._alert_states[aid] == state_priority:
                    self._alert_states.pop(aid, None)
                    self._explanations.pop(aid, None)

    async def _resolve_explanation(
        self, alert: AlertEvent, snapshot: OpsSnapshot
    ) -> tuple[str, bool, bool]:
        """Return `(explanation_text, invoked_explainer, used_fallback)`."""
        if self._explainer is None:
            return deterministic_incident_summary(alert), False, True
        try:
            raw = await asyncio.wait_for(
                self._explainer.explain(alert, snapshot),
                timeout=self._explainer_timeout_s,
            )
            cleaned = clamp_ascii(raw, MAX_VALUE_LEN)
            if not cleaned:
                raise ValueError("empty explanation")
            return cleaned, True, False
        except Exception as exc:  # noqa: BLE001 - user-supplied IncidentExplainer boundary; keep Ops publish alive without leaking stack/secrets
            logger.warning(
                "Incident explainer failed for alert %s (%s); falling back to deterministic summary",
                alert.alert_id,
                type(exc).__name__,
            )
            return deterministic_incident_summary(alert), True, True

    async def step(self, device_id: str) -> OpsStepResult:
        """Poll `source`, explain only `OPENED` transitions, and publish `ui_readonly=True`."""
        snapshot = await self._source.poll()
        seen_ids = {alert.alert_id for alert in snapshot.alerts}

        for tracked_id, prev_state in list(self._alert_states.items()):
            if tracked_id not in seen_ids and prev_state != "CLOSED":
                self._alert_states[tracked_id] = "CLOSED"
                self._explanations.pop(tracked_id, None)

        explainer_calls = 0
        fallback_used = 0
        opened_ids: list[str] = []
        overflow_explanations: dict[str, str] = {}

        for alert in snapshot.alerts:
            prior_state = self._alert_states.get(alert.alert_id)
            if prior_state is None and len(self._alert_states) >= self._max_tracked_alerts:
                # Try freeing a CLOSED/ACKED slot before admitting a new alert.
                for state_priority in ("CLOSED", "ACKED"):
                    victim = next(
                        (aid for aid, st in self._alert_states.items() if st == state_priority),
                        None,
                    )
                    if victim is not None:
                        self._alert_states.pop(victim, None)
                        self._explanations.pop(victim, None)
                        break
            if prior_state is None and len(self._alert_states) >= self._max_tracked_alerts:
                if alert.state == "OPENED":
                    opened_ids.append(alert.alert_id)
                    overflow_explanations[alert.alert_id] = deterministic_incident_summary(alert)
                    fallback_used += 1
                continue

            self._alert_states.pop(alert.alert_id, None)
            self._alert_states[alert.alert_id] = alert.state

            if alert.state == "OPENED":
                opened_ids.append(alert.alert_id)
                if prior_state != "OPENED":
                    text, called, used_fb = await self._resolve_explanation(alert, snapshot)
                    if called:
                        explainer_calls += 1
                    if used_fb:
                        fallback_used += 1
                    self._explanations[alert.alert_id] = text
                elif alert.alert_id not in self._explanations:
                    self._explanations[alert.alert_id] = deterministic_incident_summary(alert)
            else:
                self._explanations.pop(alert.alert_id, None)

        self._prune_tracked_alerts()

        render_explanations = (
            {**self._explanations, **overflow_explanations}
            if overflow_explanations
            else self._explanations
        )
        doc = build_ops_surface_document(snapshot, render_explanations)
        storage_payload = document_to_storage_payload(doc)
        publish_response = await self._publisher.publish(device_id, storage_payload)
        raw_gen = publish_response.get("gen", 1) if isinstance(publish_response, Mapping) else 1
        wire_gen = (
            raw_gen
            if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen >= 1
            else 1
        )
        wire_payload = surface_document_to_wire_dict(
            doc,
            gen=wire_gen,
            etag=compute_visual_etag(doc),
        )

        return OpsStepResult(
            device_id=device_id,
            snapshot=snapshot,
            document=doc,
            wire_payload=wire_payload,
            publish_response=publish_response,
            explainer_calls=explainer_calls,
            fallback_used=fallback_used,
            opened_alert_ids=tuple(opened_ids),
        )
