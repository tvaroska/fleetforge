"""Offline unit and PG17 integration tests for `UI-7` & `UI-8` agent UI connectors."""

from __future__ import annotations

import ast
import asyncio
import base64
import datetime as dt
import hashlib
import importlib
import json
import types
from collections import OrderedDict
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from examples.agent_ui.common import (
    OutboundSurfaceClient,
    parse_a2ui_v08_jsonl,
    validate_outbound_base_url,
    validate_publisher_token,
)
from examples.agent_ui.hermes_publisher import (
    HermesSurfaceAdapter,
    format_hermes_events_jsonl,
)
from examples.agent_ui.openclaw_publisher import OpenClawSurfaceAdapter
from examples.agent_ui.ops_collector import (
    FleetforgeHttpOpsSource,
    HttpSurfacePublisher,
)
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from fleetforge.a2ui_micro import translate_a2ui_to_surface
from fleetforge.api.deps import get_sessionmaker, get_settings
from fleetforge.api.main import create_app
from fleetforge.auth.tokens import ADMIN_TOKEN_PREFIX, issue_token
from fleetforge.db.models import AdminToken, Device, Project
from fleetforge.ops_surface import (
    AlertEvent,
    AlertState,
    GoogleAdkIncidentExplainer,
    MetricSample,
    OpsSnapshot,
    OpsSurfaceBridge,
    build_ops_surface_document,
)
from fleetforge.surfaces import (
    MAX_BLOCKS,
    MAX_SPARK_POINTS,
    MAX_VALUE_LEN,
    SURFACE_PUT_MAX_BYTES,
    SurfaceValidationError,
    validate_surface_document,
)
from tests.conftest import client_for, settings_for_tests

REPO_ROOT = Path(__file__).resolve().parents[1]
DEV_ALPHA = "a4cf12b3de11"
DEV_BETA = "b4cf12b3de22"
DEV_PW = "device-ui-connector-secret-01"


def _basic_header(device_id: str, password: str) -> dict[str, str]:
    raw = base64.b64encode(f"{device_id}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {raw}"}


class _FakeSource:
    def __init__(self, snapshots: list[OpsSnapshot]) -> None:
        self._snapshots = list(snapshots)
        self._idx = 0

    async def poll(self) -> OpsSnapshot:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap


class _RecordingPublisher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, device_id: str, document: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((device_id, document))
        return {"device_id": device_id, "gen": len(self.calls), "changed": True}


class _CountingExplainer:
    def __init__(self, reply: str = "Restart pod and inspect crash ring") -> None:
        self.reply = reply
        self.calls: list[AlertEvent] = []

    async def explain(self, alert: AlertEvent, snapshot: OpsSnapshot) -> str:
        del snapshot
        self.calls.append(alert)
        return self.reply


class _FailingExplainer:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.calls = 0

    async def explain(self, alert: AlertEvent, snapshot: OpsSnapshot) -> str:
        del alert, snapshot
        self.calls += 1
        raise self._exc


class _SlowExplainer:
    async def explain(self, alert: AlertEvent, snapshot: OpsSnapshot) -> str:
        del alert, snapshot
        await asyncio.sleep(0.2)
        return "too late"


def _alert(alert_id: str, state: AlertState) -> AlertEvent:
    return AlertEvent(
        alert_id=alert_id,
        state=state,
        title=f"Alert {alert_id}",
        severity="crit",
        metric="online",
        value="false",
        threshold="true",
        occurred_at="2026-12-23T01:00:00Z",
        summary="heartbeat missed",
    )


@pytest.mark.unit
async def test_ui7_bridge_explains_only_on_opened_transitions() -> None:
    now_snap = lambda alerts: OpsSnapshot(  # noqa: E731
        title="Ops Board",
        subtitle="Cluster 1",
        metrics=(MetricSample(id="online", label="Online", value="4/5", spark=(5, 5, 4)),),
        alerts=tuple(alerts),
        refresh_s=60,
    )
    source = _FakeSource(
        [
            now_snap([_alert("a1", "CLOSED")]),
            now_snap([_alert("a1", "CLOSED")]),
            now_snap([_alert("a1", "OPENED")]),
            now_snap([_alert("a1", "OPENED")]),
            now_snap([_alert("a1", "ACKED")]),
            now_snap([_alert("a1", "CLOSED")]),
            now_snap([_alert("a1", "OPENED")]),
            now_snap([_alert("a2", "OPENED")]),
        ]
    )
    publisher = _RecordingPublisher()
    explainer = _CountingExplainer("Investigate Wi-Fi RSSI drop")
    bridge = OpsSurfaceBridge(source=source, publisher=publisher, explainer=explainer)

    r1 = await bridge.step(DEV_ALPHA)
    r2 = await bridge.step(DEV_ALPHA)
    assert r1.explainer_calls == 0 and r2.explainer_calls == 0
    assert len(explainer.calls) == 0

    r3 = await bridge.step(DEV_ALPHA)
    assert r3.explainer_calls == 1 and len(explainer.calls) == 1
    assert any(
        b.kind == "card" and b.value == "Investigate Wi-Fi RSSI drop" for b in r3.document.blocks
    )

    r4 = await bridge.step(DEV_ALPHA)
    assert r4.explainer_calls == 0 and len(explainer.calls) == 1
    assert any(
        b.kind == "card" and b.value == "Investigate Wi-Fi RSSI drop" for b in r4.document.blocks
    )

    r5 = await bridge.step(DEV_ALPHA)
    r6 = await bridge.step(DEV_ALPHA)
    assert r5.explainer_calls == 0 and r6.explainer_calls == 0
    assert all(b.kind != "card" for b in r6.document.blocks)

    r7 = await bridge.step(DEV_ALPHA)
    assert r7.explainer_calls == 1 and len(explainer.calls) == 2

    r8 = await bridge.step(DEV_ALPHA)
    assert r8.explainer_calls == 1 and len(explainer.calls) == 3

    for _, payload in publisher.calls:
        assert payload["ui_readonly"] is True
        for blk in payload["blocks"]:
            assert blk.get("verbs", []) == []


@pytest.mark.unit
async def test_ui7_bridge_fallback_on_explainer_timeout_and_error() -> None:
    snap = OpsSnapshot(
        title="Ops Board",
        metrics=(MetricSample(id="cpu", label="CPU", value="88%", spark=(50, 70, 88)),),
        alerts=(_alert("a1", "OPENED"),),
    )

    pub_err = _RecordingPublisher()
    bridge_err = OpsSurfaceBridge(
        source=_FakeSource([snap]),
        publisher=pub_err,
        explainer=_FailingExplainer(RuntimeError("secret-token-xyz-must-not-leak")),
    )
    res_err = await bridge_err.step(DEV_ALPHA)
    assert res_err.explainer_calls == 1 and res_err.fallback_used == 1
    cards_err = [b for b in res_err.document.blocks if b.kind == "card"]
    assert len(cards_err) == 1
    assert "secret-token-xyz" not in cards_err[0].value
    assert "CRIT online=false" in cards_err[0].value
    assert any(b.kind == "metric" for b in res_err.document.blocks)

    pub_to = _RecordingPublisher()
    bridge_to = OpsSurfaceBridge(
        source=_FakeSource([snap]),
        publisher=pub_to,
        explainer=_SlowExplainer(),
        explainer_timeout_s=0.02,
    )
    res_to = await bridge_to.step(DEV_ALPHA)
    assert res_to.explainer_calls == 1 and res_to.fallback_used == 1
    assert res_to.document.ui_readonly is True


@pytest.mark.unit
async def test_ui7_adk_explainer_validation_missing_sdk_and_mocked_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="explicit non-empty model"):
        GoogleAdkIncidentExplainer(model="")
    with pytest.raises(ValueError, match="explicit non-empty model"):
        GoogleAdkIncidentExplainer(model="   ")

    explainer = GoogleAdkIncidentExplainer(model="adk-test-model", timeout_s=5.0)
    snap = OpsSnapshot(title="Ops", metrics=(MetricSample(id="m1", label="M1", value="1"),))
    alert = _alert("inc1", "OPENED")

    real_import = importlib.import_module

    def _missing_adk(name: str, package: str | None = None) -> Any:
        if name.startswith("google.adk") or name.startswith("google.genai"):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _missing_adk)
    with pytest.raises(RuntimeError, match="google-adk is required"):
        await explainer.explain(alert, snap)

    class _FakeAgent:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeSessionService:
        async def create_session(self, **kwargs: Any) -> types.SimpleNamespace:
            return types.SimpleNamespace(id=kwargs["session_id"])

    class _FakeEvent:
        def __init__(self, text: str, final: bool) -> None:
            self.content = types.SimpleNamespace(parts=[types.SimpleNamespace(text=text)])
            self._final = final

        def is_final_response(self) -> bool:
            return self._final

    class _FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def run_async(self, **kwargs: Any) -> AsyncIterator[_FakeEvent]:
            del kwargs
            yield _FakeEvent("thinking...", False)
            yield _FakeEvent("Check Wi-Fi\x00 AP signal\n" + ("x" * 200), True)

    fake_modules = {
        "google.adk.agents": types.SimpleNamespace(Agent=_FakeAgent),
        "google.adk.runners": types.SimpleNamespace(Runner=_FakeRunner),
        "google.adk.sessions": types.SimpleNamespace(InMemorySessionService=_FakeSessionService),
        "google.genai.types": types.SimpleNamespace(
            Content=lambda **kw: types.SimpleNamespace(**kw),
            Part=lambda **kw: types.SimpleNamespace(**kw),
        ),
    }

    def _mock_adk_import(name: str, package: str | None = None) -> Any:
        if name in fake_modules:
            return fake_modules[name]
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _mock_adk_import)
    out = await explainer.explain(alert, snap)
    assert out.startswith("Check Wi-Fi AP signal ")
    assert len(out) <= MAX_VALUE_LEN
    assert "\x00" not in out and "\n" not in out


@pytest.mark.unit
async def test_ui7_bounds_clamping_sanitization_and_bounded_alert_tracking() -> None:
    metrics = tuple(
        MetricSample(
            id=f"m_{i}",
            label=f"Metric Č {i}",
            value=f"v\x07_{i}",
            spark=tuple(range(40)),
        )
        for i in range(30)
    )
    snap = OpsSnapshot(
        title="Ops \x00 Title " + ("Z" * 80),
        subtitle="Sub \n " + ("S" * 80),
        metrics=metrics,
        alerts=(_alert("inc_1", "OPENED"), _alert("inc_2", "OPENED")),
    )
    doc = build_ops_surface_document(snap, {"inc_1": "Explained\t\nCard"})
    assert doc.ui_readonly is True
    assert len(doc.blocks) == MAX_BLOCKS
    metric_blocks = [b for b in doc.blocks if b.kind == "metric"]
    card_blocks = [b for b in doc.blocks if b.kind == "card"]
    assert len(card_blocks) == 2
    assert len(metric_blocks) == MAX_BLOCKS - 2
    assert len(metric_blocks[0].spark) == MAX_SPARK_POINTS
    assert all(b.verbs == () for b in doc.blocks)

    alerts = [_alert(f"c_{i}", "CLOSED") for i in range(10)]
    bridge = OpsSurfaceBridge(
        source=_FakeSource([OpsSnapshot(title="T", alerts=tuple(alerts))]),
        publisher=_RecordingPublisher(),
        max_tracked_alerts=4,
    )
    await bridge.step(DEV_ALPHA)
    assert bridge.tracked_alert_count == 4


@pytest.mark.unit
def test_ui8_url_token_and_jsonl_validation() -> None:
    assert validate_outbound_base_url("https://fleet.example.com/") == "https://fleet.example.com"
    assert (
        validate_outbound_base_url("http://127.0.0.1:8000/", allow_insecure_loopback=True)
        == "http://127.0.0.1:8000"
    )
    assert (
        validate_outbound_base_url("http://localhost:8000", allow_insecure_loopback=True)
        == "http://localhost:8000"
    )
    assert (
        validate_outbound_base_url("http://[::1]:8000", allow_insecure_loopback=True)
        == "http://[::1]:8000"
    )

    for bad_url in (
        "",
        "http://example.com",
        "http://127.0.0.1:8000",
        "wss://fleet.example.com",
        "ws://127.0.0.1:8000",
        "https://user:pass@fleet.example.com",
        "ftp://fleet.example.com",
        "https://fleet.example.com/bad\nline",
    ):
        with pytest.raises(ValueError):
            validate_outbound_base_url(bad_url)

    assert validate_publisher_token("ffa_abc123") == "ffa_abc123"
    for bad_tok in ("", "   ", "ffa_", "bearer_abc123", "ffa_bad token", "ffa_bad\n"):
        with pytest.raises(ValueError):
            validate_publisher_token(bad_tok)

    deep_json = (
        json.dumps({"beginRendering": {"surfaceId": "s"}})[:-1]
        + ',"x":'
        + ("[" * 10000)
        + ("]" * 10000)
        + "}"
    )
    with pytest.raises(SurfaceValidationError, match="nesting"):
        parse_a2ui_v08_jsonl(deep_json)

    oversize = json.dumps(
        {"beginRendering": {"surfaceId": "s", "title": "x" * (SURFACE_PUT_MAX_BYTES + 10)}}
    )
    with pytest.raises(SurfaceValidationError, match="byte limit"):
        parse_a2ui_v08_jsonl(oversize)

    with pytest.raises(SurfaceValidationError, match="invalid JSON"):
        parse_a2ui_v08_jsonl("{not-json")

    with pytest.raises(SurfaceValidationError, match=r"no recognized v0\.8"):
        parse_a2ui_v08_jsonl('{"createSurface":{"surfaceId":"s"}}')


@pytest.mark.unit
async def test_ui8_hermes_and_openclaw_adapters_coalesce_and_drain_idempotently() -> None:
    captured_puts: list[dict[str, Any]] = []
    inbox_queue: list[dict[str, Any]] = [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "device_id": DEV_ALPHA,
            "idem_key": "k-1",
            "gen": 1,
            "verb": "done",
            "target": "t1",
            "params": {"done": True},
            "created_at": "2026-12-23T01:00:00Z",
        },
        {
            "id": "22222222-2222-2222-2222-222222222222",
            "device_id": DEV_ALPHA,
            "idem_key": "k-2",
            "gen": 1,
            "verb": "snooze",
            "target": "t2",
            "params": None,
            "created_at": "2026-12-23T01:01:00Z",
        },
    ]
    acked_batches: list[list[str]] = []
    put_attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_attempts
        if request.method == "PUT" and request.url.path == f"/v1/devices/{DEV_ALPHA}/surface":
            put_attempts += 1
            if put_attempts == 1:
                return httpx.Response(503, json={"detail": "transient"})
            body = json.loads(request.content.decode("utf-8"))
            doc, proto = translate_a2ui_to_surface(body)
            validate_surface_document(
                {
                    "v": 1,
                    "title": doc.title,
                    "subtitle": doc.subtitle,
                    "refresh_s": doc.refresh_s,
                    "ui_readonly": doc.ui_readonly,
                    "blocks": [
                        {
                            "kind": b.kind,
                            "id": b.id,
                            "label": b.label,
                            "value": b.value,
                            "meta": b.meta,
                            "checked": b.checked,
                            "verbs": list(b.verbs),
                            "spark": list(b.spark),
                        }
                        for b in doc.blocks
                    ],
                }
            )
            captured_puts.append({"proto": proto, "doc": doc, "body": body})
            return httpx.Response(
                200, json={"device_id": DEV_ALPHA, "gen": len(captured_puts), "changed": True}
            )

        if request.method == "GET" and request.url.path == f"/v1/devices/{DEV_ALPHA}/surface/inbox":
            return httpx.Response(200, json={"device_id": DEV_ALPHA, "actions": list(inbox_queue)})

        if (
            request.method == "POST"
            and request.url.path == f"/v1/devices/{DEV_ALPHA}/surface/inbox/ack"
        ):
            ack_ids = json.loads(request.content.decode("utf-8"))["action_ids"]
            acked_batches.append(ack_ids)
            return httpx.Response(200, json={"device_id": DEV_ALPHA, "acked": len(ack_ids)})

        return httpx.Response(404, json={"detail": "not found"})

    async with OutboundSurfaceClient(
        "https://fleet.test",
        "ffa_testtoken123",
        transport=httpx.MockTransport(_handler),
        retry_backoff_s=0.0,
    ) as client:
        hermes = HermesSurfaceAdapter(client)
        h_resp = await hermes.push(
            DEV_ALPHA,
            {
                "title": "Hermes Desk",
                "metrics": [{"id": "cpu", "label": "CPU", "value": "31%", "spark": [10, 20, 31]}],
                "tasks": [{"id": "t1", "label": "Ship fix", "checked": False, "verbs": ["done"]}],
            },
        )
        assert h_resp["gen"] == 1 and put_attempts == 2
        assert captured_puts[-1]["proto"] == "a2ui_v08"

        claw = OpenClawSurfaceAdapter(client)
        frame1 = "\n".join(
            [
                json.dumps(
                    {"beginRendering": {"surfaceId": "claw", "root": "col", "title": "OpenClaw"}}
                ),
                json.dumps(
                    {
                        "surfaceUpdate": {
                            "surfaceId": "claw",
                            "components": [
                                {"id": "col", "component": {"Column": {"children": ["m1"]}}},
                                {
                                    "id": "m1",
                                    "component": {
                                        "MetricTile": {
                                            "label": {"literalString": "Queue"},
                                            "value": {"path": "/queue"},
                                        }
                                    },
                                },
                            ],
                        }
                    }
                ),
                json.dumps(
                    {
                        "dataModelUpdate": {
                            "surfaceId": "claw",
                            "contents": [{"key": "queue", "valueString": "3 jobs"}],
                        }
                    }
                ),
            ]
        )
        await claw.push_jsonl(DEV_ALPHA, frame1)
        assert captured_puts[-1]["doc"].blocks[0].value == "3 jobs"

        # Incremental dataModelUpdate-only frame MUST preserve earlier surfaceUpdate components.
        frame2 = json.dumps(
            {
                "dataModelUpdate": {
                    "surfaceId": "claw",
                    "contents": [{"key": "queue", "valueString": "0 jobs"}],
                }
            }
        )
        await claw.push_jsonl(DEV_ALPHA, frame2)
        doc2 = captured_puts[-1]["doc"]
        assert len(doc2.blocks) == 1 and doc2.blocks[0].label == "Queue"
        assert doc2.blocks[0].value == "0 jobs"

        # First drain: item 2 raises in handler -> only item 1 is acked!
        seen: OrderedDict[str, None] = OrderedDict()

        def _flaky_handler(act: dict[str, Any]) -> None:
            if act["id"].startswith("2222"):
                raise RuntimeError("downstream transient")

        processed1 = await client.drain_inbox(DEV_ALPHA, _flaky_handler, seen_ids=seen)
        assert [a["id"] for a in processed1] == ["11111111-1111-1111-1111-111111111111"]
        assert acked_batches[-1] == ["11111111-1111-1111-1111-111111111111"]

        # Replay item 1 (prior ack dropped) + item 2 succeeds -> item 1 skipped, both acked!
        handled_ids: list[str] = []
        processed2 = await client.drain_inbox(
            DEV_ALPHA,
            lambda act: handled_ids.append(act["id"]),
            seen_ids=seen,
        )
        assert handled_ids == ["22222222-2222-2222-2222-222222222222"]
        assert [a["id"] for a in processed2] == ["22222222-2222-2222-2222-222222222222"]
        assert acked_batches[-1] == [
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
        ]

        # Normalized Hermes & OpenClaw inbox output checks.
        inbox_queue.pop(0)
        h_events = await hermes.drain_to_hermes_events(DEV_ALPHA)
        assert len(h_events) == 1 and h_events[0]["verb"] == "snooze"
        assert '"type":"surface_action"' in format_hermes_events_jsonl(h_events)

        inbox_queue.append(
            {
                "id": "33333333-3333-3333-3333-333333333333",
                "device_id": DEV_ALPHA,
                "idem_key": "k-3",
                "gen": 2,
                "verb": "ack",
                "target": "c1",
                "params": None,
                "created_at": "2026-12-23T01:02:00Z",
            }
        )
        claw_lines = await claw.drain_user_actions_jsonl(DEV_ALPHA, surface_id="claw")
        assert len(claw_lines) == 1
        parsed_ua = json.loads(claw_lines[0])
        assert parsed_ua["userAction"]["name"] == "ack"
        assert parsed_ua["userAction"]["surfaceId"] == "claw"


@pytest.mark.unit
async def test_ui8_client_does_not_retry_4xx_errors() -> None:
    attempts = 0

    def _handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(403, json={"detail": "forbidden"})

    async with OutboundSurfaceClient(
        "https://fleet.test",
        "ffa_testtoken123",
        transport=httpx.MockTransport(_handler),
        max_retries=3,
        retry_backoff_s=0.0,
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client.put_surface(DEV_ALPHA, {"v": 1, "title": "T", "blocks": []})
        assert exc_info.value.response.status_code == 403
    assert attempts == 1


@pytest.mark.unit
def test_agent_ui_adapters_have_zero_inbound_sockets_or_websocket_backchannels() -> None:
    forbidden_modules = {"socket", "websockets", "http.server", "socketserver", "aiohttp"}
    forbidden_names = {
        "HTTPServer",
        "ThreadingHTTPServer",
        "BaseHTTPRequestHandler",
        "start_server",
    }
    targets = [
        *(REPO_ROOT / "examples" / "agent_ui").glob("*.py"),
        REPO_ROOT / "src" / "fleetforge" / "ops_surface.py",
    ]
    assert targets
    for path in targets:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_modules, path
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod.split(".")[0] not in forbidden_modules, path
                for alias in node.names:
                    assert alias.name not in forbidden_names, path
            elif isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_names and node.attr != "bind", path
        assert "wss://" not in source and "ws://" not in source, path


async def _seed_connector_fixtures(engine: AsyncEngine) -> dict[str, Any]:
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    now = dt.datetime.now(dt.UTC)
    pw_hash = hashlib.sha256(DEV_PW.encode("utf-8")).hexdigest()
    tok_ui_alpha = issue_token(ADMIN_TOKEN_PREFIX)
    tok_read_alpha = issue_token(ADMIN_TOKEN_PREFIX)

    async with sessionmaker() as session:
        alpha = Project(slug="alpha", name="Alpha")
        beta = Project(slug="beta", name="Beta")
        session.add_all([alpha, beta])
        await session.flush()

        session.add_all(
            [
                Device(
                    device_id=DEV_ALPHA,
                    project_id=alpha.id,
                    platform_type="esp32s3",
                    fw_version="2.0.1",
                    link_type="wifi",
                    power_class="always_on",
                    presence_reported=True,
                    partition_layout="ab-4m-v1",
                    ota_slot_size=1966080,
                    enrolled_at=now,
                    last_seen=now,
                    mqtt_password_hash=pw_hash,
                ),
                Device(
                    device_id=DEV_BETA,
                    project_id=beta.id,
                    platform_type="esp32s3",
                    fw_version="2.0.1",
                    link_type="wifi",
                    power_class="always_on",
                    presence_reported=True,
                    partition_layout="ab-4m-v1",
                    ota_slot_size=1966080,
                    enrolled_at=now,
                    last_seen=now,
                    mqtt_password_hash=pw_hash,
                ),
                AdminToken(
                    id=tok_ui_alpha.token_id,
                    name="alpha-ui-writer",
                    secret_hash=tok_ui_alpha.secret_hash,
                    subject="agent-ui-alpha",
                    scopes=["ui:write"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                AdminToken(
                    id=tok_read_alpha.token_id,
                    name="alpha-ops-reader",
                    secret_hash=tok_read_alpha.secret_hash,
                    subject="ops-reader",
                    scopes=["read"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
            ]
        )
        await session.commit()
        return {
            "sessionmaker": sessionmaker,
            "ui_token": tok_ui_alpha.token,
            "read_token": tok_read_alpha.token,
        }


@pytest.mark.integration
async def test_ui7_ops_collector_bridge_e2e_and_403_action_denial(
    engine: AsyncEngine,
    clean_tables: None,
) -> None:
    """UI-7 E2E: steady poll=0 LLM calls, OPENED transition=1 LLM call, kiosk + 403 action deny."""
    seeded = await _seed_connector_fixtures(engine)
    settings = settings_for_tests(ff_surfaces_enabled=True, api_memory_limit_mib=384)
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_sessionmaker] = lambda: seeded["sessionmaker"]
    app.dependency_overrides[get_settings] = lambda: settings

    transport = httpx.ASGITransport(app=app)
    explainer = _CountingExplainer("Board heartbeat lost; inspect power rail")

    async with (
        FleetforgeHttpOpsSource(
            "https://fleet.test",
            seeded["read_token"],
            project="alpha",
            transport=transport,
        ) as source,
        OutboundSurfaceClient(
            "https://fleet.test",
            seeded["ui_token"],
            transport=transport,
        ) as pub_client,
        client_for(app, base_url="https://fleet.test") as raw_client,
    ):
        bridge = OpsSurfaceBridge(
            source=source,
            publisher=HttpSurfacePublisher(pub_client),
            explainer=explainer,
        )

        step1 = await bridge.step(DEV_ALPHA)
        assert step1.explainer_calls == 0
        assert step1.opened_alert_ids == ()

        async with seeded["sessionmaker"]() as session:
            await session.execute(
                update(Device).where(Device.device_id == DEV_ALPHA).values(presence_reported=False)
            )
            await session.commit()

        step2 = await bridge.step(DEV_ALPHA)
        assert step2.explainer_calls == 1
        assert step2.opened_alert_ids == (f"offline_{DEV_ALPHA}",)

        step3 = await bridge.step(DEV_ALPHA)
        assert step3.explainer_calls == 0
        assert len(explainer.calls) == 1

        kiosk = await raw_client.get(
            f"/v1/devices/{DEV_ALPHA}/surface/view",
            headers={"Authorization": f"Bearer {seeded['read_token']}"},
        )
        assert kiosk.status_code == 200
        assert "READ-ONLY" in kiosk.text
        assert "Online Boards" in kiosk.text
        assert "Board heartbeat lost; inspect power rail" in kiosk.text

        act_resp = await raw_client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=_basic_header(DEV_ALPHA, DEV_PW),
            json={
                "idem_key": "ops-ro-deny-1",
                "gen": step3.publish_response["gen"],
                "verb": "refresh",
            },
        )
        assert act_resp.status_code == 403


@pytest.mark.integration
async def test_ui8_hermes_and_openclaw_e2e_retry_across_gen_and_idempotent_drain(
    engine: AsyncEngine,
    clean_tables: None,
) -> None:
    """UI-8 E2E: project-pinned ui:write, cross-gen 200 replay, v0.8 coalesce, idempotent drain."""
    seeded = await _seed_connector_fixtures(engine)
    settings = settings_for_tests(ff_surfaces_enabled=True, api_memory_limit_mib=384)
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_sessionmaker] = lambda: seeded["sessionmaker"]
    app.dependency_overrides[get_settings] = lambda: settings

    transport = httpx.ASGITransport(app=app)
    async with (
        OutboundSurfaceClient(
            "https://fleet.test",
            seeded["read_token"],
            transport=transport,
            retry_backoff_s=0.0,
        ) as read_client,
        OutboundSurfaceClient(
            "https://fleet.test",
            seeded["ui_token"],
            transport=transport,
            retry_backoff_s=0.0,
        ) as ui_client,
        client_for(app, base_url="https://fleet.test") as raw_client,
    ):
        with pytest.raises(httpx.HTTPStatusError) as read_exc:
            await read_client.put_surface(DEV_ALPHA, {"v": 1, "title": "Denied", "blocks": []})
        assert read_exc.value.response.status_code == 403

        with pytest.raises(httpx.HTTPStatusError) as xproj_exc:
            await ui_client.put_surface(DEV_BETA, {"v": 1, "title": "Wrong Proj", "blocks": []})
        assert xproj_exc.value.response.status_code in (403, 404)

        hermes = HermesSurfaceAdapter(ui_client)
        r_h = await hermes.push(
            DEV_ALPHA,
            {
                "title": "Hermes Queue",
                "tasks": [{"id": "t1", "label": "Ack batch", "checked": False, "verbs": ["done"]}],
            },
        )
        assert r_h["gen"] == 1 and r_h["source_protocol"] == "a2ui_v08"

        claw = OpenClawSurfaceAdapter(ui_client)
        frame1 = "\n".join(
            [
                json.dumps(
                    {"beginRendering": {"surfaceId": "oc", "root": "col", "title": "OpenClaw Live"}}
                ),
                json.dumps(
                    {
                        "surfaceUpdate": {
                            "surfaceId": "oc",
                            "components": [
                                {"id": "col", "component": {"Column": {"children": ["t1", "m1"]}}},
                                {
                                    "id": "t1",
                                    "component": {
                                        "CheckBox": {
                                            "itemId": {"literalString": "t1"},
                                            "label": {"literalString": "Confirm job"},
                                            "value": {"path": "/done"},
                                            "verbs": ["done"],
                                        }
                                    },
                                },
                                {
                                    "id": "m1",
                                    "component": {
                                        "MetricTile": {
                                            "label": {"literalString": "Pending"},
                                            "value": {"path": "/pending"},
                                        }
                                    },
                                },
                            ],
                        }
                    }
                ),
                json.dumps(
                    {
                        "dataModelUpdate": {
                            "surfaceId": "oc",
                            "contents": [
                                {"key": "done", "valueBoolean": False},
                                {"key": "pending", "valueString": "4"},
                            ],
                        }
                    }
                ),
            ]
        )
        r_oc1 = await claw.push_jsonl(DEV_ALPHA, frame1)
        assert r_oc1["gen"] == 2

        # Device submits action at gen=2 -> 201 Created.
        dev_hdrs = _basic_header(DEV_ALPHA, DEV_PW)
        r_act = await raw_client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "oc-idem-1", "gen": 2, "verb": "done", "target": "t1"},
        )
        assert r_act.status_code == 201
        act_id = r_act.json()["action_id"]

        # OpenClaw pushes incremental dataModelUpdate-only frame -> gen=3, preserves t1 + m1.
        frame2 = json.dumps(
            {
                "dataModelUpdate": {
                    "surfaceId": "oc",
                    "contents": [{"key": "pending", "valueString": "2"}],
                }
            }
        )
        r_oc2 = await claw.push_jsonl(DEV_ALPHA, frame2)
        assert r_oc2["gen"] == 3 and r_oc2["block_count"] == 2

        # Device replays same idem_key with stale gen=2 -> 200 OK deduplicated=True.
        r_replay = await raw_client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "oc-idem-1", "gen": 2, "verb": "done", "target": "t1"},
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["deduplicated"] is True and r_replay.json()["action_id"] == act_id

        # Drain idempotently and ack; second drain returns [].
        drained1 = await claw.drain_user_actions_jsonl(DEV_ALPHA, surface_id="oc")
        assert len(drained1) == 1
        assert json.loads(drained1[0])["userAction"]["context"]["actionId"] == act_id
        drained2 = await claw.drain_user_actions_jsonl(DEV_ALPHA, surface_id="oc")
        assert drained2 == []
