"""MicroSurface v1 `SurfaceStore` Port conformance, HTTP API auth split, kiosk view, and `FF_SURFACES_ENABLED=false` isolation (`UI-1`, `UI-2`, `UI-3`)."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from fleetforge.api.deps import get_sessionmaker, get_settings, require_admin
from fleetforge.api.main import create_app
from fleetforge.auth.tokens import ADMIN_TOKEN_PREFIX, issue_token
from fleetforge.db.models import AdminToken, Device, Project
from fleetforge.surface_kiosk import KIOSK_CSP, render_surface_kiosk_html
from fleetforge.surface_store import MemorySurfaceStore, PostgresSurfaceStore, SurfaceStore
from fleetforge.surfaces import (
    SurfaceActionDisallowedError,
    SurfaceNotFoundError,
    SurfaceReadOnlyError,
    SurfaceRecord,
    SurfaceStaleGenerationError,
    SurfaceValidationError,
    compute_visual_etag,
    validate_surface_document,
)
from tests.conftest import (
    TEST_PASSWORD,
    client_for,
    database_url_for,
    drop_database,
    login_admin,
    recreate_database,
    run_alembic,
    settings_for_tests,
    worker_db_name,
)

DEV_ALPHA = "a4cf12b3de11"
DEV_ALPHA_2 = "a4cf12b3de12"
DEV_BETA = "b4cf12b3de22"
DEV_PW = "device-surface-secret-01"


def _basic_header(device_id: str, password: str) -> dict[str, str]:
    raw = base64.b64encode(f"{device_id}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {raw}"}


def _sample_surface_dict(
    *, title: str = "Kitchen TODO", refresh_s: int = 900, ui_readonly: bool = False
) -> dict[str, Any]:
    return {
        "v": 1,
        "title": title,
        "subtitle": "Mon Dec 8",
        "refresh_s": refresh_s,
        "ui_readonly": ui_readonly,
        "blocks": [
            {
                "kind": "row",
                "id": "t001",
                "label": "Buy milk",
                "meta": "12-09",
                "checked": False,
                "verbs": ["done", "snooze"],
            },
            {
                "kind": "metric",
                "id": "m_cpu",
                "label": "CPU",
                "value": "42%",
                "meta": "ok",
                "spark": [20, 30, 38, 42],
            },
            {
                "kind": "card",
                "id": "c_alert",
                "label": "Backup OK",
                "value": "Last run 03:00 UTC",
                "verbs": ["ack"],
            },
        ],
    }


async def _seed_projects_and_devices(engine: AsyncEngine) -> dict[str, Any]:
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    now = dt.datetime.now(dt.UTC)
    pw_hash = hashlib.sha256(DEV_PW.encode("utf-8")).hexdigest()

    tok_ui_alpha = issue_token(ADMIN_TOKEN_PREFIX)
    tok_read_alpha = issue_token(ADMIN_TOKEN_PREFIX)
    tok_deploy_alpha = issue_token(ADMIN_TOKEN_PREFIX)
    tok_admin_alpha = issue_token(ADMIN_TOKEN_PREFIX)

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
                    partition_layout="ab-4m-v1",
                    ota_slot_size=1966080,
                    enrolled_at=now,
                    mqtt_password_hash=pw_hash,
                ),
                Device(
                    device_id=DEV_ALPHA_2,
                    project_id=alpha.id,
                    platform_type="esp32s3",
                    fw_version="2.0.1",
                    link_type="wifi",
                    power_class="always_on",
                    partition_layout="ab-4m-v1",
                    ota_slot_size=1966080,
                    enrolled_at=now,
                    mqtt_password_hash=pw_hash,
                ),
                Device(
                    device_id=DEV_BETA,
                    project_id=beta.id,
                    platform_type="esp32s3",
                    fw_version="2.0.1",
                    link_type="wifi",
                    power_class="always_on",
                    partition_layout="ab-4m-v1",
                    ota_slot_size=1966080,
                    enrolled_at=now,
                    mqtt_password_hash=pw_hash,
                ),
                AdminToken(
                    id=tok_ui_alpha.token_id,
                    name="alpha-ui-publisher",
                    secret_hash=tok_ui_alpha.secret_hash,
                    subject="hermes-alpha",
                    scopes=["ui:write"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                AdminToken(
                    id=tok_read_alpha.token_id,
                    name="alpha-reader",
                    secret_hash=tok_read_alpha.secret_hash,
                    subject="kiosk-reader",
                    scopes=["read"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                AdminToken(
                    id=tok_deploy_alpha.token_id,
                    name="alpha-deploy",
                    secret_hash=tok_deploy_alpha.secret_hash,
                    subject="ci-deploy",
                    scopes=["deploy"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                AdminToken(
                    id=tok_admin_alpha.token_id,
                    name="alpha-admin",
                    secret_hash=tok_admin_alpha.secret_hash,
                    subject="owner-alpha",
                    scopes=["admin"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
            ]
        )
        await session.commit()
        return {
            "sessionmaker": sessionmaker,
            "alpha_id": alpha.id,
            "beta_id": beta.id,
            "ui_alpha": {"Authorization": f"Bearer {tok_ui_alpha.token}"},
            "read_alpha": {"Authorization": f"Bearer {tok_read_alpha.token}"},
            "deploy_alpha": {"Authorization": f"Bearer {tok_deploy_alpha.token}"},
            "admin_alpha": {"Authorization": f"Bearer {tok_admin_alpha.token}"},
        }


def _surfaces_app(engine: AsyncEngine, **settings_overrides: Any) -> FastAPI:
    settings = settings_for_tests(ff_surfaces_enabled=True, **settings_overrides)
    app = create_app(settings_override=settings)
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    app.dependency_overrides[get_sessionmaker] = lambda: sessionmaker
    app.dependency_overrides[get_settings] = lambda: settings
    return app


@pytest.fixture(params=["memory", "postgres"])
async def surface_store_pair(
    request: pytest.FixtureRequest,
    engine: AsyncEngine,
    clean_tables: None,
) -> AsyncIterator[tuple[SurfaceStore, uuid.UUID]]:
    """Parameterized Port conformance fixture shared by `MemorySurfaceStore` and `PostgresSurfaceStore`."""
    seeded = await _seed_projects_and_devices(engine)
    if request.param == "memory":
        yield MemorySurfaceStore(), seeded["alpha_id"]
    else:
        yield PostgresSurfaceStore(seeded["sessionmaker"]), seeded["alpha_id"]


@pytest.mark.port
async def test_surface_store_port_conformance(
    surface_store_pair: tuple[SurfaceStore, uuid.UUID],
) -> None:
    """UI-1 Port contract: visual ETag stability, `seen_idem` before `gen`, `ui_readonly`, inbox/ack."""
    store, project_id = surface_store_pair
    doc1 = validate_surface_document(_sample_surface_dict(title="Desk v1", refresh_s=900))
    doc1_same_visual = validate_surface_document(
        _sample_surface_dict(title="Desk v1", refresh_s=300)
    )
    doc2 = validate_surface_document(_sample_surface_dict(title="Desk v2", refresh_s=300))
    doc3_ro = validate_surface_document(
        _sample_surface_dict(title="Desk v2", refresh_s=300, ui_readonly=True)
    )

    other_project_id = uuid.uuid4()

    assert await store.get_surface(DEV_ALPHA, project_id=project_id) is None
    with pytest.raises(SurfaceNotFoundError):
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=project_id,
            idem_key="missing-1",
            gen=1,
            verb="refresh",
        )

    r1 = await store.put_surface(
        device_id=DEV_ALPHA, project_id=project_id, document=doc1, updated_by="hermes"
    )
    assert r1.gen == 1 and r1.changed is True
    assert r1.etag == compute_visual_etag(doc1)

    # FC-1: cross-project reads/writes/inbox/ack fail closed on mismatched `project_id`.
    assert await store.get_surface(DEV_ALPHA, project_id=other_project_id) is None
    with pytest.raises(SurfaceNotFoundError):
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=other_project_id,
            idem_key="xproj-act",
            gen=1,
            verb="refresh",
        )
    assert await store.list_inbox(DEV_ALPHA, project_id=other_project_id) == []

    # Identical visual content with changed `refresh_s` MUST NOT bump `gen`.
    r1_same = await store.put_surface(
        device_id=DEV_ALPHA, project_id=project_id, document=doc1_same_visual, updated_by="hermes"
    )
    assert r1_same.gen == 1 and r1_same.changed is False and r1_same.etag == r1.etag

    # Disallowed target / verb rejected cleanly.
    with pytest.raises(SurfaceActionDisallowedError):
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=project_id,
            idem_key="bad-target",
            gen=1,
            verb="done",
            target="nope",
        )
    with pytest.raises(SurfaceActionDisallowedError):
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=project_id,
            idem_key="bad-verb",
            gen=1,
            verb="ack",
            target="t001",
        )

    # Valid action at gen=1 succeeds, then surface advances to gen=2.
    act1 = await store.submit_action(
        device_id=DEV_ALPHA,
        project_id=project_id,
        idem_key="550e8400-e29b-41d4-a716-446655440001",
        gen=1,
        verb="done",
        target="t001",
        params={"done": True},
    )
    assert act1.deduplicated is False and act1.action.gen == 1

    r2 = await store.put_surface(
        device_id=DEV_ALPHA, project_id=project_id, document=doc2, updated_by="hermes"
    )
    assert r2.gen == 2 and r2.changed is True and r2.etag != r1.etag

    # Retry across `gen` with already-seen `idem_key` MUST deduplicate before `gen` check!
    retry = await store.submit_action(
        device_id=DEV_ALPHA,
        project_id=project_id,
        idem_key="550e8400-e29b-41d4-a716-446655440001",
        gen=1,
        verb="done",
        target="t001",
    )
    assert retry.deduplicated is True and retry.action.id == act1.action.id

    # Brand new `idem_key` with stale `gen=1` raises `SurfaceStaleGenerationError`.
    with pytest.raises(SurfaceStaleGenerationError) as stale_exc:
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=project_id,
            idem_key="550e8400-e29b-41d4-a716-446655440002",
            gen=1,
            verb="done",
            target="t001",
        )
    assert stale_exc.value.current_gen == 2 and stale_exc.value.current_etag == r2.etag

    # Inbox lists pending action; ack clears pending and is idempotent.
    pending = await store.list_inbox(DEV_ALPHA, project_id=project_id)
    assert [a.id for a in pending] == [act1.action.id]
    assert (
        await store.ack_actions(
            DEV_ALPHA, [act1.action.id], project_id=other_project_id, acked_by="rogue"
        )
        == 0
    )
    assert (
        await store.ack_actions(
            DEV_ALPHA, [act1.action.id], project_id=project_id, acked_by="hermes"
        )
        == 1
    )
    assert (
        await store.ack_actions(
            DEV_ALPHA, [act1.action.id], project_id=project_id, acked_by="hermes"
        )
        == 0
    )
    assert await store.list_inbox(DEV_ALPHA, project_id=project_id) == []
    assert len(await store.list_inbox(DEV_ALPHA, project_id=project_id, include_acked=True)) == 1

    # Switching `ui_readonly=True` bumps `gen`, rejects NEW actions, but still deduplicates
    # retries of previously committed `idem_key`s (`surface_idem` before `ui_readonly`).
    r3 = await store.put_surface(
        device_id=DEV_ALPHA, project_id=project_id, document=doc3_ro, updated_by="ops"
    )
    assert r3.gen == 3 and r3.changed is True
    retry_after_ro = await store.submit_action(
        device_id=DEV_ALPHA,
        project_id=project_id,
        idem_key="550e8400-e29b-41d4-a716-446655440001",
        gen=1,
        verb="done",
        target="t001",
    )
    assert retry_after_ro.deduplicated is True and retry_after_ro.action.id == act1.action.id
    with pytest.raises(SurfaceReadOnlyError):
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=project_id,
            idem_key="ro-attempt",
            gen=3,
            verb="refresh",
        )

    # Both Adapters enforce finite JSON `params` without NUL bytes and isolate returned copies.
    with pytest.raises(SurfaceValidationError):
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=project_id,
            idem_key="bad-nan",
            gen=3,
            verb="refresh",
            params={"bad": float("nan")},
        )
    with pytest.raises(SurfaceValidationError):
        await store.submit_action(
            device_id=DEV_ALPHA,
            project_id=project_id,
            idem_key="bad-nul",
            gen=3,
            verb="refresh",
            params={"bad": "a\x00b"},
        )
    if act1.action.params is not None:
        act1.action.params["mutated"] = True
    refetched = await store.list_inbox(DEV_ALPHA, project_id=project_id, include_acked=True)
    assert refetched[0].params == {"done": True}

    # FC-1: `put_surface` under a new `project_id` purges prior project actions/idem and resets `gen=1`.
    await store.purge_device(DEV_ALPHA)
    assert await store.get_surface(DEV_ALPHA, project_id=project_id) is None
    assert await store.list_inbox(DEV_ALPHA, project_id=project_id, include_acked=True) == []


@pytest.mark.integration
async def test_surfaces_api_auth_split_etag_actions_inbox_and_kiosk(
    engine: AsyncEngine,
    clean_tables: None,
) -> None:
    """UI-1 & UI-2 end-to-end HTTP checks on PG17."""
    seeded = await _seed_projects_and_devices(engine)
    app = _surfaces_app(engine)

    async with client_for(app, base_url="https://testserver") as client:
        # 1. `ui:write` token is scoped to surfaces on its pinned project ONLY.
        r_denied_core = await client.get("/v1/devices", headers=seeded["ui_alpha"])
        assert r_denied_core.status_code == 403

        r_wrong_proj = await client.put(
            f"/v1/devices/{DEV_BETA}/surface",
            headers=seeded["ui_alpha"],
            json=_sample_surface_dict(),
        )
        assert r_wrong_proj.status_code == 404

        r_read_put = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers=seeded["read_alpha"],
            json=_sample_surface_dict(),
        )
        assert r_read_put.status_code == 403

        r_deploy_put = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers=seeded["deploy_alpha"],
            json=_sample_surface_dict(),
        )
        assert r_deploy_put.status_code == 403

        # Publisher `ui:write` puts surface (gen=1), identical PUT keeps gen=1.
        r_put1 = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers=seeded["ui_alpha"],
            json=_sample_surface_dict(),
        )
        assert r_put1.status_code == 200, r_put1.text
        put1 = r_put1.json()
        assert put1["gen"] == 1 and put1["changed"] is True
        etag1 = put1["etag"]
        assert r_put1.headers["etag"] == f'"{etag1}"'

        r_put_same = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers=seeded["ui_alpha"],
            json=_sample_surface_dict(refresh_s=600),
        )
        assert r_put_same.status_code == 200
        assert r_put_same.json()["gen"] == 1 and r_put_same.json()["changed"] is False

        # 2. Device Basic auth fetches surface, gets 304 on matching ETag, cannot read other device.
        dev_hdrs = _basic_header(DEV_ALPHA, DEV_PW)
        r_get = await client.get(f"/v1/devices/{DEV_ALPHA}/surface", headers=dev_hdrs)
        assert r_get.status_code == 200
        assert r_get.json()["etag"] == etag1
        assert r_get.json()["gen"] == 1

        r_304 = await client.get(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers={**dev_hdrs, "If-None-Match": f'"{etag1}"'},
        )
        assert r_304.status_code == 304 and r_304.content == b""

        r_cross_dev = await client.get(f"/v1/devices/{DEV_ALPHA_2}/surface", headers=dev_hdrs)
        assert r_cross_dev.status_code == 403

        r_bad_basic = await client.get(
            f"/v1/devices/{DEV_ALPHA}/surface", headers=_basic_header(DEV_ALPHA, "wrong")
        )
        assert r_bad_basic.status_code == 401

        # 3. Device action submission (device Basic auth ONLY — publisher `ffa_` rejected!).
        r_pub_act = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=seeded["ui_alpha"],
            json={"idem_key": "pub-forged", "gen": 1, "verb": "done", "target": "t001"},
        )
        assert r_pub_act.status_code == 401

        r_cross_act = await client.post(
            f"/v1/devices/{DEV_ALPHA_2}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "cross-dev", "gen": 1, "verb": "refresh"},
        )
        assert r_cross_act.status_code == 403

        r_act1 = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={
                "idem_key": "550e8400-e29b-41d4-a716-446655440099",
                "gen": 1,
                "verb": "done",
                "target": "t001",
                "params": {"done": True},
            },
        )
        assert r_act1.status_code == 201, r_act1.text
        act_id = r_act1.json()["action_id"]
        assert r_act1.json()["deduplicated"] is False

        # Advance surface to gen=2 via A2UI v1.0 PUT with XSS probe in title/label!
        a2ui_payload = [
            {
                "createSurface": {
                    "surfaceId": "s",
                    "root": "root",
                    "title": "<script>alert(1)</script> Ops",
                }
            },
            {
                "updateComponents": {
                    "surfaceId": "s",
                    "components": [
                        {"id": "root", "component": "Column", "children": ["m1", "cb1"]},
                        {
                            "id": "m1",
                            "component": "MetricTile",
                            "label": '"><img src=x onerror=alert(1)>',
                            "value": "99%",
                            "spark": [10, 50, 99],
                        },
                        {
                            "id": "cb1",
                            "component": "CheckBox",
                            "label": "Čistý zoznam",
                            "value": False,
                        },
                    ],
                }
            },
        ]
        r_put2 = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers={**seeded["ui_alpha"], "Content-Type": "application/a2ui+json"},
            json=a2ui_payload,
        )
        assert r_put2.status_code == 200, r_put2.text
        assert r_put2.json()["gen"] == 2 and r_put2.json()["source_protocol"] == "a2ui_v10"
        etag2 = r_put2.json()["etag"]

        # Retry across gen=1 -> 200 OK deduplicated!
        r_retry = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={
                "idem_key": "550e8400-e29b-41d4-a716-446655440099",
                "gen": 1,
                "verb": "done",
                "target": "t001",
            },
        )
        assert r_retry.status_code == 200
        assert r_retry.json()["deduplicated"] is True and r_retry.json()["action_id"] == act_id

        # New idem_key with stale gen=1 -> 409 Conflict!
        r_stale = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "new-key-stale", "gen": 1, "verb": "refresh"},
        )
        assert r_stale.status_code == 409
        assert r_stale.json()["detail"]["current_gen"] == 2

        # Disallowed verb on target -> 400.
        r_bad_verb = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "bad-verb-k", "gen": 2, "verb": "snooze", "target": "cb1"},
        )
        assert r_bad_verb.status_code == 400

        # Publisher drains inbox & acks.
        r_inbox = await client.get(
            f"/v1/devices/{DEV_ALPHA}/surface/inbox", headers=seeded["ui_alpha"]
        )
        assert r_inbox.status_code == 200
        assert [a["id"] for a in r_inbox.json()["actions"]] == [act_id]

        r_ack = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/inbox/ack",
            headers=seeded["ui_alpha"],
            json={"action_ids": [act_id]},
        )
        assert r_ack.status_code == 200 and r_ack.json()["acked"] == 1

        # 4. Ops Kiosk view (`/surface/view`): requires `ff_session` cookie or `read` Bearer.
        assert (await client.get(f"/v1/devices/{DEV_ALPHA}/surface/view")).status_code == 401
        assert (
            await client.get(f"/v1/devices/{DEV_ALPHA}/surface/view", headers=seeded["ui_alpha"])
        ).status_code == 403
        assert (
            await client.get(f"/v1/devices/{DEV_BETA}/surface/view", headers=seeded["read_alpha"])
        ).status_code == 404

        # Login via `ff_session` cookie (SameSite=Strict) and fetch kiosk view.
        cookie_tok = await login_admin(app, TEST_PASSWORD)
        client.cookies.set("ff_session", cookie_tok)
        r_view = await client.get(f"/v1/devices/{DEV_ALPHA}/surface/view")
        assert r_view.status_code == 200
        assert r_view.headers["content-type"].startswith("text/html")
        assert "default-src 'none'" in r_view.headers["content-security-policy"]
        assert "<script>" not in r_view.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r_view.text
        assert "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" in r_view.text
        assert "<svg " in r_view.text and "<polyline " in r_view.text
        assert "Cisty zoznam" in r_view.text

        r_view_304 = await client.get(
            f"/v1/devices/{DEV_ALPHA}/surface/view",
            headers={"If-None-Match": f'"{etag2}"'},
        )
        assert r_view_304.status_code == 304

        # 5. `ui_readonly=true` returns 403 on ANY device action POST.
        r_put_ro = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers=seeded["ui_alpha"],
            json=_sample_surface_dict(ui_readonly=True),
        )
        assert r_put_ro.status_code == 200 and r_put_ro.json()["gen"] == 3
        r_ro_act = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "ro-act-1", "gen": 3, "verb": "refresh"},
        )
        assert r_ro_act.status_code == 403

        # 6. Strict Pydantic action validation (`gen: true` and `target: null` -> 422) and
        # unpinned `ui:write` token minting rejected (422) + `deploy` token denied on kiosk (403).
        r_bool_gen = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "bool-gen", "gen": True, "verb": "refresh"},
        )
        assert r_bool_gen.status_code == 422
        r_null_target = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=dev_hdrs,
            json={"idem_key": "null-tgt", "gen": 3, "verb": "refresh", "target": None},
        )
        assert r_null_target.status_code == 422

        r_unpinned_ui = await client.post(
            "/v1/auth/tokens",
            json={"name": "unpinned-ui", "scopes": ["ui:write"]},
        )
        assert r_unpinned_ui.status_code == 422

        r_deploy_tok = await client.post(
            "/v1/auth/tokens",
            json={"name": "ci-deploy", "project": "alpha", "scopes": ["deploy"]},
        )
        assert r_deploy_tok.status_code == 201
        deploy_hdrs = {"Authorization": f"Bearer {r_deploy_tok.json()['token']}"}
        client.cookies.clear()
        assert (
            await client.get(f"/v1/devices/{DEV_ALPHA}/surface/view", headers=deploy_hdrs)
        ).status_code == 403


@pytest.mark.integration
async def test_surfaces_api_enforces_max_bytes_caps_including_streaming(
    engine: AsyncEngine,
    clean_tables: None,
) -> None:
    """UI-3: `64 KiB` PUT and `16 KiB` action/ack `MaxBytes` caps return HTTP 413."""
    seeded = await _seed_projects_and_devices(engine)
    app = _surfaces_app(engine)

    async with client_for(app) as client:
        oversize_put = b" " * (65_536 + 1)
        r_put_cl = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers={**seeded["ui_alpha"], "Content-Type": "application/json"},
            content=oversize_put,
        )
        assert r_put_cl.status_code == 413

        # Streaming chunked generator without Content-Length must still trip 413!
        async def _chunked_put() -> AsyncIterator[bytes]:
            for _ in range(17):
                yield b" " * 4096

        r_put_stream = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers={**seeded["ui_alpha"], "Content-Type": "application/json"},
            content=_chunked_put(),
        )
        assert r_put_stream.status_code == 413

        oversize_action = b"{" + b" " * 16_384 + b"}"
        # Device auth runs BEFORE streaming request body on POST /surface/actions.
        r_act_unauth = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers={"Content-Type": "application/json"},
            content=oversize_action,
        )
        assert r_act_unauth.status_code == 401

        r_act_cl = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers={**_basic_header(DEV_ALPHA, DEV_PW), "Content-Type": "application/json"},
            content=oversize_action,
        )
        assert r_act_cl.status_code == 413

        r_ack_cl = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/inbox/ack",
            headers={**seeded["ui_alpha"], "Content-Type": "application/json"},
            content=oversize_action,
        )
        assert r_ack_cl.status_code == 413


@pytest.mark.unit
async def test_surfaces_disabled_by_default_exposes_zero_routes_and_enabled_auth_inventory() -> (
    None
):
    """UI-3: `FF_SURFACES_ENABLED=false` exposes zero `/surface*` routes; enabled routes obey auth guard."""
    default_app = create_app(settings_override=settings_for_tests())
    default_paths = list(default_app.openapi()["paths"])
    assert not any("/surface" in p for p in default_paths), default_paths

    async with client_for(default_app) as client:
        for method, path in (
            ("GET", f"/v1/devices/{DEV_ALPHA}/surface"),
            ("PUT", f"/v1/devices/{DEV_ALPHA}/surface"),
            ("POST", f"/v1/devices/{DEV_ALPHA}/surface/actions"),
            ("GET", f"/v1/devices/{DEV_ALPHA}/surface/view"),
            ("GET", f"/v1/devices/{DEV_ALPHA}/surface/inbox"),
            ("POST", f"/v1/devices/{DEV_ALPHA}/surface/inbox/ack"),
        ):
            resp = await client.request(method, path)
            assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}"

    enabled_app = create_app(settings_override=settings_for_tests(ff_surfaces_enabled=True))

    def _dep_calls(dep: Dependant) -> set[object]:
        out: set[object] = set()
        if dep.call is not None:
            out.add(dep.call)
        for child in dep.dependencies:
            out |= _dep_calls(child)
        return out

    surface_routes: dict[tuple[str, str], bool] = {}
    for ctx in iter_route_contexts(enabled_app.routes):
        route = ctx.route
        if isinstance(route, APIRoute) and "/surface" in route.path:
            has_admin = require_admin in _dep_calls(route.dependant)
            for method in sorted(route.methods or ()):
                if method not in {"HEAD", "OPTIONS"}:
                    surface_routes[(method, route.path)] = has_admin

    assert surface_routes == {
        ("PUT", "/v1/devices/{device_id}/surface"): True,
        ("GET", "/v1/devices/{device_id}/surface"): False,
        ("POST", "/v1/devices/{device_id}/surface/actions"): False,
        ("GET", "/v1/devices/{device_id}/surface/view"): True,
        ("GET", "/v1/devices/{device_id}/surface/inbox"): True,
        ("POST", "/v1/devices/{device_id}/surface/inbox/ack"): True,
    }


@pytest.mark.integration
async def test_surfaces_disabled_requires_zero_surface_tables_for_core_ota(
    engine: AsyncEngine,
) -> None:
    """UI-3: core OTA routes work cleanly on a DB without `0023` surface tables when flag is false."""
    del engine
    db_name = worker_db_name("fleetforge_no_surfaces_test")
    url = database_url_for(db_name)
    await recreate_database(db_name)
    try:
        await run_alembic(url, "upgrade", "0022")
        no_surf_engine = create_async_engine(url)
        try:
            async with no_surf_engine.connect() as conn:
                tables = {
                    row[0]
                    for row in await conn.execute(
                        text(
                            "SELECT table_name FROM information_schema.tables "
                            "WHERE table_schema = 'public'"
                        )
                    )
                }
            assert {"device_surfaces", "surface_actions", "surface_idem"}.isdisjoint(tables)

            settings = settings_for_tests(
                ff_surfaces_enabled=False,
                s3_endpoint_url="http://minio:9000",
                s3_bucket="fleetforge",
                mqtt_command_username="ff-commander",
                mqtt_command_password="unused",
            )
            app = create_app(settings_override=settings)
            sm = async_sessionmaker(no_surf_engine, expire_on_commit=False)
            app.dependency_overrides[get_sessionmaker] = lambda: sm
            app.dependency_overrides[get_settings] = lambda: settings

            token = await login_admin(app, TEST_PASSWORD)
            async with client_for(app) as client:
                assert (await client.get("/v1/healthz")).status_code == 200
                assert (await client.get("/v1/readyz")).status_code == 200
                r_devs = await client.get(
                    "/v1/devices", headers={"Authorization": f"Bearer {token}"}
                )
                assert r_devs.status_code == 200
                assert r_devs.json() == {"devices": [], "arrivals": []}
        finally:
            await no_surf_engine.dispose()
    finally:
        await drop_database(db_name)


@pytest.mark.unit
def test_surface_kiosk_html_escapes_xss_and_renders_sparkline_offline() -> None:
    """FC-10: pure offline unit proof that `render_surface_kiosk_html` escapes every field."""
    doc = validate_surface_document(
        {
            "v": 1,
            "title": '<script>alert("t")</script>',
            "subtitle": '"><img src=x onerror=alert(1)>',
            "refresh_s": 60,
            "ui_readonly": True,
            "blocks": [
                {
                    "kind": "row",
                    "id": "r1",
                    "label": "<b>Row & \"'</b>",
                    "meta": "<svg/onload=1>",
                    "checked": True,
                    "verbs": ["done"],
                },
                {
                    "kind": "metric",
                    "id": "m1",
                    "label": "CPU <100%",
                    "value": "<script>v</script>",
                    "meta": '"quoted"',
                    "spark": [10, 25, 18, 40],
                },
                {
                    "kind": "card",
                    "id": "c1",
                    "label": "<iframe src=evil>",
                    "value": "A & B < C",
                    "verbs": ["ack"],
                },
            ],
        }
    )
    now_ts = dt.datetime.now(dt.UTC)
    record = SurfaceRecord(
        device_id=DEV_ALPHA,
        project_id=uuid.uuid4(),
        document=doc,
        gen=7,
        etag="a" * 64,
        source_protocol="micro_v1",
        created_at=now_ts,
        updated_at=now_ts,
        updated_by="ops",
    )
    html_out = render_surface_kiosk_html(record)
    assert "<script>" not in html_out
    assert "<img src=x" not in html_out
    assert "<svg/onload" not in html_out
    assert "<iframe" not in html_out
    assert "&lt;script&gt;alert(&quot;t&quot;)&lt;/script&gt;" in html_out
    assert "&lt;b&gt;Row &amp; &quot;&#x27;&lt;/b&gt;" in html_out
    assert "&lt;iframe src=evil&gt;" in html_out
    assert "<polyline" in html_out
    assert "READ-ONLY" in html_out
    assert "default-src 'none'" in KIOSK_CSP


@pytest.mark.unit
async def test_memory_surface_store_enforces_project_isolation_offline() -> None:
    """FC-1: pure offline unit proof that `MemorySurfaceStore` scopes reads/actions/inbox/ack by `project_id`."""
    store = MemorySurfaceStore()
    proj_a = uuid.uuid4()
    proj_b = uuid.uuid4()
    doc = validate_surface_document(_sample_surface_dict(title="Alpha Only"))
    await store.put_surface(device_id=DEV_ALPHA, project_id=proj_a, document=doc, updated_by="ops")
    act = await store.submit_action(
        device_id=DEV_ALPHA,
        project_id=proj_a,
        idem_key="mem-iso-1",
        gen=1,
        verb="done",
        target="t001",
    )

    assert await store.get_surface(DEV_ALPHA, project_id=proj_a) is not None
    assert await store.get_surface(DEV_ALPHA, project_id=proj_b) is None
    with pytest.raises(SurfaceNotFoundError):
        await store.submit_action(
            device_id=DEV_ALPHA, project_id=proj_b, idem_key="mem-iso-2", gen=1, verb="refresh"
        )
    assert await store.list_inbox(DEV_ALPHA, project_id=proj_b) == []
    assert await store.ack_actions(DEV_ALPHA, [act.action.id], project_id=proj_b) == 0
    assert await store.ack_actions(DEV_ALPHA, [act.action.id], project_id=proj_a) == 1


@pytest.mark.integration
async def test_surfaces_purged_on_project_transfer_decommission_and_deep_json_422(
    engine: AsyncEngine,
    clean_tables: None,
) -> None:
    """FC-1, FC-2, FC-4: transfer/decommission purges surfaces; ui:write denied /v1/projects; deep JSON returns 422."""
    seeded = await _seed_projects_and_devices(engine)
    app = _surfaces_app(engine)

    async with client_for(app, base_url="https://testserver") as client:
        # FC-2: `ui:write`-only token cannot list `/v1/projects`.
        r_proj_denied = await client.get("/v1/projects", headers=seeded["ui_alpha"])
        assert r_proj_denied.status_code == 403

        # FC-4: deeply nested JSON on PUT /surface returns 422, not 500 RecursionError.
        deep_json = ("[" * 10000) + ("]" * 10000)
        r_deep = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers={**seeded["ui_alpha"], "Content-Type": "application/json"},
            content=deep_json.encode("utf-8"),
        )
        assert r_deep.status_code == 422

        # Seed surface + pending action in project alpha.
        r_put = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers=seeded["ui_alpha"],
            json=_sample_surface_dict(title="Alpha Secret Surface"),
        )
        assert r_put.status_code == 200
        r_act = await client.post(
            f"/v1/devices/{DEV_ALPHA}/surface/actions",
            headers=_basic_header(DEV_ALPHA, DEV_PW),
            json={"idem_key": "xfer-idem-1", "gen": 1, "verb": "done", "target": "t001"},
        )
        assert r_act.status_code == 201

        # FC-1: cross-project device transfer purges alpha surface, kiosk view, and inbox.
        admin_tok = await login_admin(app, TEST_PASSWORD)
        admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
        r_move = await client.patch(
            f"/v1/devices/{DEV_ALPHA}",
            headers=admin_hdr,
            json={"project": "beta"},
        )
        assert r_move.status_code == 200, r_move.text

        assert (
            await client.get(
                f"/v1/devices/{DEV_ALPHA}/surface", headers=_basic_header(DEV_ALPHA, DEV_PW)
            )
        ).status_code == 404
        assert (
            await client.get(f"/v1/devices/{DEV_ALPHA}/surface/view", headers=admin_hdr)
        ).status_code == 404
        r_inbox_after_move = await client.get(
            f"/v1/devices/{DEV_ALPHA}/surface/inbox?include_acked=true", headers=admin_hdr
        )
        assert r_inbox_after_move.status_code == 200
        assert r_inbox_after_move.json()["actions"] == []

        # Seed new surface in beta, then decommission the device -> purged immediately.
        r_put_beta = await client.put(
            f"/v1/devices/{DEV_ALPHA}/surface",
            headers=admin_hdr,
            json=_sample_surface_dict(title="Beta Surface"),
        )
        assert r_put_beta.status_code == 200
        assert r_put_beta.json()["gen"] == 1
        r_del = await client.delete(f"/v1/devices/{DEV_ALPHA}", headers=admin_hdr)
        assert r_del.status_code == 204, r_del.text

        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            surf_cnt = await s.scalar(
                text("SELECT count(*) FROM device_surfaces WHERE device_id = :d"),
                {"d": DEV_ALPHA},
            )
            act_cnt = await s.scalar(
                text("SELECT count(*) FROM surface_actions WHERE device_id = :d"),
                {"d": DEV_ALPHA},
            )
            idem_cnt = await s.scalar(
                text("SELECT count(*) FROM surface_idem WHERE device_id = :d"),
                {"d": DEV_ALPHA},
            )
        assert (surf_cnt, act_cnt, idem_cnt) == (0, 0, 0)

        # FC-1: cross-project / post-decommission re-enrollment via `enroll_device` purges surfaces too.
        from fleetforge.registry import enroll_device

        sm = async_sessionmaker(engine, expire_on_commit=False)
        pg_store = PostgresSurfaceStore(sm)
        alpha_proj_id = seeded["alpha_id"]
        beta_proj_id = seeded["beta_id"]
        await pg_store.put_surface(
            device_id=DEV_ALPHA,
            project_id=beta_proj_id,
            document=validate_surface_document(_sample_surface_dict(title="Stale Beta")),
            updated_by="ops",
        )
        await pg_store.submit_action(
            device_id=DEV_ALPHA,
            project_id=beta_proj_id,
            idem_key="reenroll-idem-1",
            gen=1,
            verb="refresh",
        )
        async with sm() as s:
            await enroll_device(
                s,
                device_id=DEV_ALPHA,
                group_id=None,
                identity={
                    "platform_type": "esp32s3",
                    "link_type": "wifi",
                    "power_class": "always_on",
                    "fw_version": "2.0.0",
                },
                enrolled_at=dt.datetime.now(dt.UTC),
                project_id=alpha_proj_id,
            )
            await s.commit()
        assert await pg_store.get_surface(DEV_ALPHA, project_id=beta_proj_id) is None
        assert await pg_store.get_surface(DEV_ALPHA, project_id=alpha_proj_id) is None
        assert (
            await pg_store.list_inbox(DEV_ALPHA, project_id=beta_proj_id, include_acked=True) == []
        )
