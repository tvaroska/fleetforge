"""Unit, Port, and PostgreSQL integration tests for MCP `2026-07-28` adapter (`P-2`)."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import uuid
from typing import Any, Literal

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from fleetforge import retention
from fleetforge.api.deps import (
    AuthContext,
    get_command_publisher,
    get_sessionmaker,
    get_settings,
    require_admin,
)
from fleetforge.api.main import create_app
from fleetforge.api.routers import mcp as mcp_router
from fleetforge.auth.tokens import ADMIN_TOKEN_PREFIX, issue_token
from fleetforge.db.models import (
    AdminToken,
    Artifact,
    ArtifactVersion,
    Device,
    DeviceLog,
    Project,
    User,
)
from fleetforge.mcp.adapter import McpAdapter
from fleetforge.mcp.mrtr import (
    MrtrNotConfiguredError,
    canonical_args_sha256,
    mint_request_state,
    resolve_mrtr_secret,
)
from fleetforge.mcp.protocol import (
    ERR_FORBIDDEN,
    ERR_INVALID_PARAMS,
    ERR_METHOD_NOT_FOUND,
    ERR_RESOURCE_NOT_FOUND,
    ERR_TASK_CAPABILITY_REQUIRED,
    MCP_PROTOCOL_VERSION,
    TASKS_EXTENSION_ID,
    AuthorizedProject,
    McpConflictError,
    McpNotFoundError,
    McpPermissionError,
    McpPrincipal,
    MutationPreview,
    RolloutPollOutcome,
)
from fleetforge.mcp.store import MemoryMcpStateStore, PostgresMcpStateStore
from fleetforge.signing import generate_keypair, sign_digest
from tests.conftest import FakeCommandPublisher, capture_logs, client_for, settings_for_tests

ALPHA_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BETA_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
TOKEN_OP_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
TOKEN_VIEWER_ID = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
TOKEN_UI_ID = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
TOKEN_BETA_ID = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")


def _tasks_meta(*, style: str = "2026") -> dict[str, Any]:
    if style == "compat":
        return {"capabilities": {"extensions": {TASKS_EXTENSION_ID: {}}}}
    return {"io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION_ID: {}}}}


class FakeFleetMcpBackend:
    """In-memory `FleetMcpBackend` Port fake enforcing RBAC and recording mutations."""

    def __init__(self) -> None:
        self.projects = {
            "alpha": AuthorizedProject(id=ALPHA_ID, slug="alpha", name="Alpha"),
            "beta": AuthorizedProject(id=BETA_ID, slug="beta", name="Beta"),
        }
        self.by_id = {p.id: p for p in self.projects.values()}
        self.devices: dict[str, tuple[uuid.UUID, dict[str, Any]]] = {
            "aabbccddeeff": (
                ALPHA_ID,
                {
                    "device_id": "aabbccddeeff",
                    "name": "bench-1",
                    "platform_type": "esp32s3",
                    "fw_version": "1.0.0",
                    "online": True,
                    "safe_mode": False,
                    "free_heap": 120000,
                    "largest_free_block": 80000,
                    "rssi": -55,
                    "capabilities": ["ota", "apply", "cancel", "rollback", "reboot"],
                },
            ),
            "112233445566": (
                BETA_ID,
                {
                    "device_id": "112233445566",
                    "name": "beta-1",
                    "platform_type": "esp32s3",
                    "fw_version": "1.0.0",
                    "online": True,
                    "safe_mode": False,
                    "capabilities": ["ota", "apply", "cancel", "rollback", "reboot"],
                },
            ),
        }
        self.mutations: list[tuple[str, dict[str, Any]]] = []
        self.start_rollout_override: dict[str, Any] | None = None
        self.rollout_poll_outcome = RolloutPollOutcome(
            status="completed",
            status_message="rollout 1.1.0 completed (1/1 confirmed)",
            result={"project": "alpha", "version": "1.1.0", "confirmed": 1, "total_devices": 1},
        )

    def _auth_proj(
        self, principal: McpPrincipal, proj: AuthorizedProject | None, *, required_scope: str
    ) -> AuthorizedProject:
        if proj is None:
            raise McpNotFoundError("resource not found")
        if principal.project_id is not None and principal.project_id != proj.id:
            raise McpNotFoundError("resource not found")
        if "admin" not in principal.scopes:
            if required_scope == "read":
                if not ({"read", "write:artifacts", "deploy", "enroll"} & set(principal.scopes)):
                    raise McpPermissionError("insufficient permissions")
            elif required_scope not in principal.scopes:
                raise McpPermissionError("insufficient permissions")
        return proj

    async def authorize_project_id(
        self,
        principal: McpPrincipal,
        project_id: uuid.UUID,
        *,
        min_role: str,
        required_scope: str,
    ) -> AuthorizedProject:
        _ = min_role
        return self._auth_proj(principal, self.by_id.get(project_id), required_scope=required_scope)

    async def list_visible_projects(self, principal: McpPrincipal) -> list[AuthorizedProject]:
        if "admin" not in principal.scopes and not (
            {"read", "write:artifacts", "deploy", "enroll"} & set(principal.scopes)
        ):
            raise McpPermissionError("insufficient permissions")
        if principal.project_id is not None:
            p = self.by_id.get(principal.project_id)
            return [p] if p is not None else []
        return sorted(self.projects.values(), key=lambda p: p.slug)

    async def get_project_status(
        self, principal: McpPrincipal, project_slug: str
    ) -> dict[str, Any]:
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="read")
        devs = [info for pid, info in self.devices.values() if pid == proj.id]
        return {"project": {"slug": proj.slug, "name": proj.name}, "devices": devs}

    async def get_project_kpis(self, principal: McpPrincipal, project_slug: str) -> dict[str, Any]:
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="read")
        return {
            "project": proj.slug,
            "total_completed": 2,
            "confirmed": 2,
            "fleet_safety_pct": 100.0,
        }

    async def get_device_health(
        self, principal: McpPrincipal, project_slug: str, device_id: str
    ) -> dict[str, Any]:
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="read")
        entry = self.devices.get(device_id)
        if entry is None or entry[0] != proj.id:
            raise McpNotFoundError("resource not found")
        return {"project": proj.slug, **entry[1]}

    async def get_device_crash_ring(
        self,
        principal: McpPrincipal,
        project_slug: str,
        device_id: str,
        *,
        limit: int = 100,
    ) -> dict[str, Any]:
        _ = limit
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="read")
        entry = self.devices.get(device_id)
        if entry is None or entry[0] != proj.id:
            raise McpNotFoundError("resource not found")
        return {
            "project": proj.slug,
            "device_id": device_id,
            "lines": [{"level": "E", "text": "[prev-boot] guru meditation panic"}],
        }

    async def run_deploy_precheck(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        version: str,
        apply: str = "auto",
        override: Any = (),
    ) -> dict[str, Any]:
        _ = (apply, override)
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="read")
        entry = self.devices.get(device_id)
        if entry is None or entry[0] != proj.id:
            raise McpNotFoundError("resource not found")
        return {
            "project": proj.slug,
            "device_id": device_id,
            "version": version,
            "deployable": True,
        }

    async def preview_cohort_rollout(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        version: str,
        target_filter: str,
        canary: bool,
        max_parallel: int,
        group_id: uuid.UUID | None,
        apply: str,
        override: Any,
    ) -> MutationPreview:
        _ = (canary, max_parallel, group_id, apply, override)
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="deploy")
        return MutationPreview(
            project_id=proj.id,
            project_slug=proj.slug,
            summary=f"Stage {version} on {proj.slug} ({target_filter})",
            target=target_filter,
        )

    async def start_cohort_rollout(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        version: str,
        target_filter: str,
        canary: bool,
        max_parallel: int,
        group_id: uuid.UUID | None,
        apply: str,
        override: Any,
    ) -> dict[str, Any]:
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="deploy")
        payload = {
            "project": proj.slug,
            "version": version,
            "target_filter": target_filter,
            "canary": canary,
            "max_parallel": max_parallel,
            "group_id": str(group_id) if group_id else None,
            "apply": apply,
            "override": list(override),
        }
        self.mutations.append(("start_cohort_rollout", payload))
        if self.start_rollout_override is not None:
            return dict(self.start_rollout_override)
        return {"project": proj.slug, "version": version, "rollout_id": "rollout-1", "deployed": []}

    async def get_rollout_status(
        self,
        principal: McpPrincipal,
        *,
        project_id: uuid.UUID,
        rollout_ref: str | None,
        version: str,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> RolloutPollOutcome:
        _ = (rollout_ref, version, target_filter, group_id)
        self._auth_proj(principal, self.by_id.get(project_id), required_scope="read")
        return self.rollout_poll_outcome

    async def preview_cancel_cohort_rollout(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        version: str | None,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> MutationPreview:
        _ = group_id
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="deploy")
        return MutationPreview(
            project_id=proj.id,
            project_slug=proj.slug,
            summary=f"Cancel {version or 'all'} on {proj.slug} ({target_filter})",
            target=target_filter,
        )

    async def cancel_cohort_rollout(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        version: str | None,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> dict[str, Any]:
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="deploy")
        self.mutations.append(
            (
                "cancel_cohort_rollout",
                {
                    "project": proj.slug,
                    "version": version,
                    "target_filter": target_filter,
                    "group_id": str(group_id) if group_id else None,
                },
            )
        )
        return {"project": proj.slug, "cancelled": [], "skipped": {}}

    async def preview_device_command(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        command_type: Literal["rollback", "reboot"],
    ) -> MutationPreview:
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="deploy")
        entry = self.devices.get(device_id)
        if entry is None or entry[0] != proj.id:
            raise McpNotFoundError("resource not found")
        if command_type not in entry[1].get("capabilities", []):
            raise McpConflictError(f"missing {command_type}")
        return MutationPreview(
            project_id=proj.id,
            project_slug=proj.slug,
            summary=f"{command_type} {device_id}",
            target=device_id,
        )

    async def send_device_command(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        command_type: Literal["rollback", "reboot"],
    ) -> dict[str, Any]:
        proj = self._auth_proj(principal, self.projects.get(project_slug), required_scope="deploy")
        entry = self.devices.get(device_id)
        if entry is None or entry[0] != proj.id:
            raise McpNotFoundError("resource not found")
        self.mutations.append(
            (f"{command_type}_device", {"project": proj.slug, "device_id": device_id})
        )
        return {
            "project": proj.slug,
            "device_id": device_id,
            "command_id": "cmd-1",
            "type": command_type,
        }


def _op_principal(*, project_id: uuid.UUID | None = ALPHA_ID) -> McpPrincipal:
    return McpPrincipal(
        token_id=TOKEN_OP_ID,
        subject="op@alpha",
        scopes=("read", "deploy"),
        project_id=project_id,
    )


def _make_adapter(
    *,
    mrtr_key_material: str | None = "test-mrtr-secret",
    artifact_url_secret: str | None = None,
) -> tuple[McpAdapter, FakeFleetMcpBackend, MemoryMcpStateStore]:
    backend = FakeFleetMcpBackend()
    store = MemoryMcpStateStore()
    settings = settings_for_tests(
        ff_mcp_enabled=True,
        mcp_mrtr_secret=mrtr_key_material,
        artifact_url_secret=artifact_url_secret,
    )
    return McpAdapter(backend=backend, store=store, settings=settings), backend, store


@pytest.mark.unit
async def test_stateless_discover_ping_and_retired_initialize() -> None:
    adapter, _, _ = _make_adapter()
    principal = _op_principal()

    ping_res = await adapter.handle_request(
        principal, {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    )
    assert ping_res == {"jsonrpc": "2.0", "id": 1, "result": {}}

    disc_res = await adapter.handle_request(
        principal, {"jsonrpc": "2.0", "id": 2, "method": "server/discover"}
    )
    result = disc_res["result"]
    assert result["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert result["serverInfo"]["name"] == "fleetforge"
    assert TASKS_EXTENSION_ID in result["capabilities"]["extensions"]

    init_res = await adapter.handle_request(
        principal, {"jsonrpc": "2.0", "id": 3, "method": "initialize"}
    )
    assert init_res["error"]["code"] == ERR_METHOD_NOT_FOUND
    assert "server/discover" in init_res["error"]["message"]


@pytest.mark.unit
async def test_resources_rbac_cross_project_uniform_and_no_secret_fields() -> None:
    adapter, _, _ = _make_adapter()
    alpha_op = _op_principal(project_id=ALPHA_ID)
    ui_only = McpPrincipal(
        token_id=TOKEN_UI_ID, subject="ui", scopes=("ui:write",), project_id=ALPHA_ID
    )

    listed = await adapter.handle_request(
        alpha_op, {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}
    )
    uris = {r["uri"] for r in listed["result"]["resources"]}
    assert uris == {
        "fleetforge://projects/alpha/status",
        "fleetforge://projects/alpha/kpis",
    }

    templates = await adapter.handle_request(
        alpha_op, {"jsonrpc": "2.0", "id": 2, "method": "resources/templates/list"}
    )
    assert len(templates["result"]["resourceTemplates"]) == 4

    for uri in (
        "fleetforge://projects/alpha/status",
        "fleetforge://projects/alpha/kpis",
        "fleetforge://projects/alpha/devices/aabbccddeeff/crash-ring",
        "fleetforge://projects/alpha/devices/aabbccddeeff/health",
    ):
        res = await adapter.handle_request(
            alpha_op,
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": uri}},
        )
        text_body = res["result"]["contents"][0]["text"]
        assert "mqtt_password_hash" not in text_body
        assert "ci_webhook_header" not in text_body
        assert "otel_headers" not in text_body

    ui_denied = await adapter.handle_request(
        ui_only,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": "fleetforge://projects/alpha/status"},
        },
    )
    assert ui_denied["error"]["code"] == ERR_FORBIDDEN

    cross_proj = await adapter.handle_request(
        alpha_op,
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": "fleetforge://projects/beta/status"},
        },
    )
    unknown_proj = await adapter.handle_request(
        alpha_op,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "resources/read",
            "params": {"uri": "fleetforge://projects/nonexistent/status"},
        },
    )
    assert cross_proj["error"] == unknown_proj["error"]
    assert cross_proj["error"]["code"] == ERR_RESOURCE_NOT_FOUND


@pytest.mark.unit
def test_human_only_operations_excluded_from_tools_and_resources() -> None:
    adapter, _, _ = _make_adapter()
    forbidden_words = (
        "token",
        "secret",
        "decommission",
        "delete",
        "signing",
        "partition_profile",
        "user",
        "member",
    )
    loop = asyncio.new_event_loop()
    try:
        res = loop.run_until_complete(
            adapter.handle_request(
                _op_principal(), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
        )
    finally:
        loop.close()
    tool_names = [t["name"] for t in res["result"]["tools"]]
    for name in tool_names:
        for word in forbidden_words:
            assert word not in name


@pytest.mark.unit
async def test_mrtr_two_phase_validation_tamper_expiry_decline_and_concurrent_replay() -> None:
    adapter, backend, _ = _make_adapter()
    principal = _op_principal(project_id=ALPHA_ID)
    args = {"project": "alpha", "device_id": "aabbccddeeff"}

    # Phase 1 without confirmation -> input_required, 0 mutations.
    first = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "reboot_device", "arguments": args},
        },
    )
    assert first["result"]["resultType"] == "input_required"
    req_state = first["result"]["requestState"]
    assert "confirm" in first["result"]["inputRequests"]
    assert backend.mutations == []

    # Tampered requestState rejected.
    tampered = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "reboot_device",
                "arguments": args,
                "requestState": req_state[:-2] + ("AA" if req_state[-2:] != "AA" else "BB"),
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert tampered["error"]["code"] == ERR_INVALID_PARAMS
    assert backend.mutations == []

    # Wrong token_id, wrong project, wrong tool, modified args, and non-bool confirmed rejected.
    other_token = McpPrincipal(
        token_id=TOKEN_BETA_ID, subject="other", scopes=("deploy",), project_id=ALPHA_ID
    )
    wrong_tok_res = await adapter.handle_request(
        other_token,
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "reboot_device",
                "arguments": args,
                "requestState": req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert wrong_tok_res["error"]["code"] == ERR_INVALID_PARAMS

    wrong_tool = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "rollback_device",
                "arguments": args,
                "requestState": req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert wrong_tool["error"]["code"] == ERR_INVALID_PARAMS

    modified_args = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {
                "name": "start_cohort_rollout",
                "arguments": {"project": "alpha", "version": "1.1.0", "max_parallel": 2},
                "requestState": req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert modified_args["error"]["code"] == ERR_INVALID_PARAMS

    non_bool_confirm = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tools/call",
            "params": {
                "name": "reboot_device",
                "arguments": args,
                "requestState": req_state,
                "inputResponses": {
                    "confirm": {"action": "accept", "content": {"confirmed": "true"}}
                },
            },
        },
    )
    assert non_bool_confirm["error"]["code"] == ERR_INVALID_PARAMS
    assert backend.mutations == []

    # Expired token fails verification.
    key = resolve_mrtr_secret(settings_for_tests(mcp_mrtr_secret="test-mrtr-secret"))
    expired_state, _, _ = mint_request_state(
        key=key,
        token_id=principal.token_id,
        project_id=ALPHA_ID,
        tool_name="reboot_device",
        args_sha256=canonical_args_sha256(args),
        ttl_s=30,
        now=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=120),
    )
    expired_res = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 16,
            "method": "tools/call",
            "params": {
                "name": "reboot_device",
                "arguments": args,
                "requestState": expired_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert expired_res["error"]["code"] == ERR_INVALID_PARAMS
    assert expired_res["error"]["data"]["reason"] == "expired"

    # Concurrent replay: only ONE call succeeds; the other gets replay error.
    confirm_payload = {
        "jsonrpc": "2.0",
        "id": 17,
        "method": "tools/call",
        "params": {
            "name": "reboot_device",
            "arguments": args,
            "requestState": req_state,
            "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
        },
    }
    res_a, res_b = await asyncio.gather(
        adapter.handle_request(principal, confirm_payload),
        adapter.handle_request(principal, confirm_payload),
    )
    ok_count = sum(1 for r in (res_a, res_b) if "result" in r)
    replay_count = sum(
        1 for r in (res_a, res_b) if r.get("error", {}).get("data", {}).get("code") == "replay"
    )
    assert ok_count == 1
    assert replay_count == 1
    assert len(backend.mutations) == 1

    # Decline flow mints a fresh token and does not mutate.
    second = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 18,
            "method": "tools/call",
            "params": {"name": "rollback_device", "arguments": args},
        },
    )
    declined = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 19,
            "method": "tools/call",
            "params": {
                "name": "rollback_device",
                "arguments": args,
                "requestState": second["result"]["requestState"],
                "inputResponses": {"confirm": {"action": "decline"}},
            },
        },
    )
    assert declined["result"]["structuredContent"]["mutated"] is False
    assert len(backend.mutations) == 1


@pytest.mark.unit
def test_missing_mrtr_secret_fails_closed() -> None:
    with pytest.raises(MrtrNotConfiguredError):
        resolve_mrtr_secret(settings_for_tests(mcp_mrtr_secret=None, artifact_url_secret=None))

    adapter, backend, _ = _make_adapter(mrtr_key_material=None, artifact_url_secret=None)
    loop = asyncio.new_event_loop()
    try:
        res = loop.run_until_complete(
            adapter.handle_request(
                _op_principal(),
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "reboot_device",
                        "arguments": {"project": "alpha", "device_id": "aabbccddeeff"},
                    },
                },
            )
        )
    finally:
        loop.close()
    assert res["error"]["data"]["code"] == "mrtr_not_configured"
    assert backend.mutations == []


@pytest.mark.unit
@pytest.mark.port
async def test_sep2663_tasks_lifecycle_and_capability_enforcement() -> None:
    adapter, backend, _ = _make_adapter()
    principal = _op_principal(project_id=ALPHA_ID)
    other_proj = _op_principal(project_id=BETA_ID)
    other_token = McpPrincipal(
        token_id=TOKEN_BETA_ID, subject="other", scopes=("deploy",), project_id=ALPHA_ID
    )

    # Without task capability -> -32021.
    no_cap = await adapter.handle_request(
        principal,
        {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"taskId": str(uuid.uuid4())}},
    )
    assert no_cap["error"]["code"] == ERR_TASK_CAPABILITY_REQUIRED

    # Start rollout with task capability -> input_required task.
    start = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "_meta": _tasks_meta(),
                "name": "start_cohort_rollout",
                "arguments": {"project": "alpha", "version": "1.1.0"},
            },
        },
    )
    assert start["result"]["resultType"] == "task"
    task_id = start["result"]["task"]["taskId"]
    assert start["result"]["task"]["status"] == "input_required"
    req_state = start["result"]["requestState"]
    assert backend.mutations == []

    # Cross-project taskId rejected uniformly (-32002).
    cross_get = await adapter.handle_request(
        other_proj,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tasks/get",
            "params": {"_meta": _tasks_meta(), "taskId": task_id},
        },
    )
    assert cross_get["error"]["code"] == ERR_RESOURCE_NOT_FOUND

    # Different token_id in same project cannot resume task.
    wrong_owner = await adapter.handle_request(
        other_token,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tasks/update",
            "params": {
                "_meta": _tasks_meta(),
                "taskId": task_id,
                "requestState": req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert wrong_owner["error"]["code"] == ERR_FORBIDDEN

    # Confirm via tasks/update -> working.
    upd = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tasks/update",
            "params": {
                "_meta": _tasks_meta(style="compat"),
                "taskId": task_id,
                "requestState": req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert upd["result"]["status"] == "working"
    assert len(backend.mutations) == 1

    # Poll via tasks/get -> transitions to completed.
    polled = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tasks/get",
            "params": {"_meta": _tasks_meta(), "taskId": task_id},
        },
    )
    assert polled["result"]["status"] == "completed"
    assert polled["result"]["result"]["structuredContent"]["confirmed"] == 1

    # Start second rollout -> confirm -> tasks/cancel invokes backend cancel and returns {}.
    start2 = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "_meta": _tasks_meta(),
                "name": "start_cohort_rollout",
                "arguments": {"project": "alpha", "version": "1.2.0"},
            },
        },
    )
    task2_id = start2["result"]["task"]["taskId"]
    await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tasks/update",
            "params": {
                "_meta": _tasks_meta(),
                "taskId": task2_id,
                "requestState": start2["result"]["requestState"],
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    cancelled = await adapter.handle_request(
        principal,
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tasks/cancel",
            "params": {"_meta": _tasks_meta(), "taskId": task2_id},
        },
    )
    assert cancelled["result"] == {}
    assert backend.mutations[-1][0] == "cancel_cohort_rollout"


@pytest.mark.unit
async def test_audit_log_captures_outcomes_without_leaking_secrets() -> None:
    adapter, _, _ = _make_adapter()
    principal = _op_principal(project_id=ALPHA_ID)
    with capture_logs("fleetforge.mcp.audit") as records:
        await adapter.handle_request(
            principal,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "resources/read",
                "params": {"uri": "fleetforge://projects/alpha/status"},
            },
        )
        first = await adapter.handle_request(
            principal,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "reboot_device",
                    "arguments": {"project": "alpha", "device_id": "aabbccddeeff"},
                },
            },
        )
        req_state = first["result"]["requestState"]
        confirm = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "reboot_device",
                "arguments": {"project": "alpha", "device_id": "aabbccddeeff"},
                "requestState": req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        }
        await adapter.handle_request(principal, confirm)
        await adapter.handle_request(principal, confirm)
        await adapter.handle_request(
            principal,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tasks/get",
                "params": {"taskId": str(uuid.uuid4())},
            },
        )

    assert len(records) == 5
    outcomes = [json.loads(r.getMessage())["outcome"] for r in records]
    assert outcomes == ["ok", "input_required", "ok", "replay", "denied"]
    joined = "\n".join(r.getMessage() for r in records)
    assert "ffa_" not in joined
    assert req_state not in joined


@pytest.mark.unit
async def test_router_guards_headers_smuggling_413_recursion_429_and_feature_flag() -> None:
    default_app = create_app(settings_override=settings_for_tests(ff_mcp_enabled=False))
    async with client_for(default_app) as client:
        disabled_resp = await client.post(
            "/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
        )
    assert disabled_resp.status_code == 404

    settings = settings_for_tests(
        ff_mcp_enabled=True,
        mcp_mrtr_secret="router-mrtr-secret",
        mcp_max_body_bytes=1024,
        mcp_rate_limit_per_token=5,
    )
    app: FastAPI = create_app(settings_override=settings)
    fake_auth = AuthContext(
        token_id=TOKEN_OP_ID,
        subject="op",
        scopes=("read", "deploy"),
        expires_at=None,
        project_id=ALPHA_ID,
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[require_admin] = lambda: fake_auth
    app.dependency_overrides[mcp_router.get_mcp_store] = lambda: MemoryMcpStateStore()
    app.dependency_overrides[mcp_router.get_mcp_backend] = lambda: FakeFleetMcpBackend()

    async with client_for(app) as client:
        # Bad Mcp-Protocol-Version -> 400
        bad_ver = await client.post(
            "/v1/mcp",
            headers={"Mcp-Protocol-Version": "2025-11-25"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert bad_ver.status_code == 400
        assert bad_ver.headers["Mcp-Protocol-Version"] == MCP_PROTOCOL_VERSION
        assert "Mcp-Session-Id" not in bad_ver.headers

        # Smuggling mismatch on Mcp-Method and Mcp-Name -> 400
        bad_method = await client.post(
            "/v1/mcp",
            headers={"Mcp-Method": "tools/list"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert bad_method.status_code == 400

        bad_name = await client.post(
            "/v1/mcp",
            headers={"Mcp-Method": "tools/call", "Mcp-Name": "fleet_status"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "reboot_device",
                    "arguments": {"project": "alpha", "device_id": "aabbccddeeff"},
                },
            },
        )
        assert bad_name.status_code == 400

        # Oversized body -> 413
        too_big = await client.post(
            "/v1/mcp",
            content=b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + b"x" * 1200 + b'"}',
            headers={"Content-Type": "application/json"},
        )
        assert too_big.status_code == 413

        # Batch array rejected cleanly -> 400 -32600.
        batch_resp = await client.post(
            "/v1/mcp",
            json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        )
        assert batch_resp.status_code == 400

        # 5th request in window was batch_resp (1 bad_ver skipped before limiter, 4 hits: bad_method, bad_name, too_big, batch_resp)
        ok_resp = await client.post("/v1/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "ping"})
        assert ok_resp.status_code == 200
        assert ok_resp.headers["Cache-Control"] == "no-store"
        assert ok_resp.headers["Mcp-Protocol-Version"] == MCP_PROTOCOL_VERSION
        assert "Mcp-Session-Id" not in ok_resp.headers

        # 6th request hits per-token rate limit -> 429 with Retry-After.
        limited = await client.post("/v1/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "ping"})
        assert limited.status_code == 429
        assert int(limited.headers["Retry-After"]) >= 1

    # RecursionError check with 32768 max body bytes and 10000 nesting depth.
    deep_settings = settings_for_tests(
        ff_mcp_enabled=True, mcp_mrtr_secret="router-mrtr-secret", mcp_max_body_bytes=32768
    )
    deep_app = create_app(settings_override=deep_settings)
    deep_app.dependency_overrides[get_settings] = lambda: deep_settings
    deep_app.dependency_overrides[require_admin] = lambda: fake_auth
    deep_app.dependency_overrides[mcp_router.get_mcp_store] = lambda: MemoryMcpStateStore()
    deep_app.dependency_overrides[mcp_router.get_mcp_backend] = lambda: FakeFleetMcpBackend()
    async with client_for(deep_app) as deep_client:
        deep_json = ("[" * 10000 + "]" * 10000).encode("ascii")
        deep_resp = await deep_client.post(
            "/v1/mcp", content=deep_json, headers={"Content-Type": "application/json"}
        )
        assert deep_resp.status_code == 400
        assert deep_resp.json()["error"]["code"] == -32700

    # Missing MRTR secret returns 503 on mutation.
    no_secret_settings = settings_for_tests(
        ff_mcp_enabled=True, mcp_mrtr_secret=None, artifact_url_secret=None
    )
    no_sec_app = create_app(settings_override=no_secret_settings)
    no_sec_app.dependency_overrides[get_settings] = lambda: no_secret_settings
    no_sec_app.dependency_overrides[require_admin] = lambda: fake_auth
    no_sec_app.dependency_overrides[mcp_router.get_mcp_store] = lambda: MemoryMcpStateStore()
    no_sec_app.dependency_overrides[mcp_router.get_mcp_backend] = lambda: FakeFleetMcpBackend()
    async with client_for(no_sec_app) as no_sec_client:
        resp_503 = await no_sec_client.post(
            "/v1/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "reboot_device",
                    "arguments": {"project": "alpha", "device_id": "aabbccddeeff"},
                },
            },
        )
        assert resp_503.status_code == 503


@pytest.mark.unit
async def test_mcp_hardening_origin_headers_mrtr_flow_and_task_ownership() -> None:
    settings = settings_for_tests(
        ff_mcp_enabled=True,
        mcp_mrtr_secret="hardening-mrtr-secret",
        public_base_url="https://fleet.example.test",
    )
    store = MemoryMcpStateStore()
    backend = FakeFleetMcpBackend()
    fake_auth = AuthContext(
        token_id=TOKEN_OP_ID,
        subject="op",
        scopes=("read", "deploy"),
        expires_at=None,
        project_id=ALPHA_ID,
    )
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[require_admin] = lambda: fake_auth
    app.dependency_overrides[mcp_router.get_mcp_store] = lambda: store
    app.dependency_overrides[mcp_router.get_mcp_backend] = lambda: backend

    async with client_for(app) as client:
        bad_origin = await client.post(
            "/v1/mcp",
            headers={"Origin": "https://evil.example"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert bad_origin.status_code == 403

        ok_origin = await client.post(
            "/v1/mcp",
            headers={"Origin": "https://fleet.example.test"},
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        assert ok_origin.status_code == 200

        bad_ct = await client.post(
            "/v1/mcp",
            headers={"Content-Type": "text/plain"},
            content=b'{"jsonrpc":"2.0","id":3,"method":"ping"}',
        )
        assert bad_ct.status_code == 415

        dup_hdr = await client.post(
            "/v1/mcp",
            headers=[
                ("Content-Type", "application/json"),
                ("Mcp-Method", "ping"),
                ("Mcp-Method", "ping"),
            ],
            content=b'{"jsonrpc":"2.0","id":4,"method":"ping"}',
        )
        assert dup_hdr.status_code == 400

        dup_key = await client.post(
            "/v1/mcp",
            headers={"Content-Type": "application/json"},
            content=b'{"jsonrpc":"2.0","id":5,"method":"ping","method":"tools/list"}',
        )
        assert dup_key.status_code == 400
        assert dup_key.json()["error"]["code"] == -32700

    adapter = McpAdapter(backend=backend, store=store, settings=settings)
    owner = _op_principal()
    other_op = McpPrincipal(
        token_id=uuid.UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"),
        subject="op2@alpha",
        scopes=("read", "deploy"),
        project_id=ALPHA_ID,
    )
    viewer = McpPrincipal(
        token_id=TOKEN_VIEWER_ID,
        subject="viewer@alpha",
        scopes=("read",),
        project_id=ALPHA_ID,
    )

    started = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "_meta": _tasks_meta(),
                "name": "start_cohort_rollout",
                "arguments": {"project": "alpha", "version": "1.1.0"},
            },
        },
    )
    task_id = started["result"]["task"]["taskId"]
    task_req_state = started["result"]["requestState"]

    # Viewer tasks/get omits requestState and inputRequests; owner sees both.
    viewer_get = await adapter.handle_request(
        viewer,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tasks/get",
            "params": {"_meta": _tasks_meta(), "taskId": task_id},
        },
    )
    assert viewer_get["result"]["status"] == "input_required"
    assert "requestState" not in viewer_get["result"]
    assert "inputRequests" not in viewer_get["result"]

    owner_get = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tasks/get",
            "params": {"_meta": _tasks_meta(), "taskId": task_id},
        },
    )
    assert owner_get["result"]["requestState"] == task_req_state

    # Cross-flow replay of task requestState into direct tools/call is rejected (before cancel).
    cross_before = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "start_cohort_rollout",
                "arguments": {"project": "alpha", "version": "1.1.0"},
                "requestState": task_req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert cross_before["error"]["code"] == ERR_INVALID_PARAMS
    assert backend.mutations == []

    # Extra keys in inputResponses and content are rejected.
    for bad_inputs in (
        {
            "confirm": {"action": "accept", "content": {"confirmed": True}},
            "extra": {"action": "accept"},
        },
        {"confirm": {"action": "accept", "content": {"confirmed": True, "extra": 1}}},
    ):
        bad_upd = await adapter.handle_request(
            owner,
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tasks/update",
                "params": {
                    "_meta": _tasks_meta(),
                    "taskId": task_id,
                    "requestState": task_req_state,
                    "inputResponses": bad_inputs,
                },
            },
        )
        assert bad_upd["error"]["code"] == ERR_INVALID_PARAMS
    assert backend.mutations == []

    # Non-owner operator cannot cancel the task.
    non_owner_cancel = await adapter.handle_request(
        other_op,
        {
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tasks/cancel",
            "params": {"_meta": _tasks_meta(), "taskId": task_id},
        },
    )
    assert non_owner_cancel["error"]["code"] == ERR_FORBIDDEN

    # Owner cancel on input_required does not emit backend cancel and blocks replay afterward.
    owner_cancel = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 16,
            "method": "tasks/cancel",
            "params": {"_meta": _tasks_meta(), "taskId": task_id},
        },
    )
    assert owner_cancel["result"] == {}
    assert backend.mutations == []

    cross_after = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 17,
            "method": "tools/call",
            "params": {
                "name": "start_cohort_rollout",
                "arguments": {"project": "alpha", "version": "1.1.0"},
                "requestState": task_req_state,
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert cross_after["error"]["code"] == ERR_INVALID_PARAMS

    # deployed=[] + rollout_id=None completes immediately and preserves skipped details.
    backend.start_rollout_override = {
        "project": "alpha",
        "version": "1.2.0",
        "rollout_id": None,
        "deployed": [],
        "skipped": {"aabbccddeeff": "unsigned_artifact"},
    }
    s2 = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 18,
            "method": "tools/call",
            "params": {
                "_meta": _tasks_meta(),
                "name": "start_cohort_rollout",
                "arguments": {"project": "alpha", "version": "1.2.0"},
            },
        },
    )
    t2 = s2["result"]["task"]["taskId"]
    u2 = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 19,
            "method": "tasks/update",
            "params": {
                "_meta": _tasks_meta(),
                "taskId": t2,
                "requestState": s2["result"]["requestState"],
                "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
            },
        },
    )
    assert u2["result"]["status"] == "completed"
    g2 = await adapter.handle_request(
        owner,
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tasks/get",
            "params": {"_meta": _tasks_meta(), "taskId": t2},
        },
    )
    assert g2["result"]["status"] == "completed"
    assert g2["result"]["result"]["structuredContent"]["skipped"] == {
        "aabbccddeeff": "unsigned_artifact"
    }


@pytest.mark.integration
async def test_postgres_mcp_end_to_end_and_concurrent_nonce_replay(
    engine: AsyncEngine,
    clean_tables: None,
) -> None:
    _ = clean_tables
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    now = dt.datetime.now(dt.UTC)
    sha = hashlib.sha256(b"\xe9\x00" + b"a" * 1024).hexdigest()
    sign_priv, sign_pub = generate_keypair()

    tok_alpha_op = issue_token(ADMIN_TOKEN_PREFIX)
    tok_alpha_read = issue_token(ADMIN_TOKEN_PREFIX)
    tok_alpha_ui = issue_token(ADMIN_TOKEN_PREFIX)
    tok_removed_member = issue_token(ADMIN_TOKEN_PREFIX)

    async with sessionmaker() as session:
        alpha = Project(slug="alpha", name="Alpha")
        beta = Project(slug="beta", name="Beta")
        user_removed = User(username="removedop", is_superadmin=False)
        session.add_all([alpha, beta, user_removed])
        await session.flush()

        session.add_all(
            [
                AdminToken(
                    id=tok_alpha_op.token_id,
                    name="alpha-op",
                    secret_hash=tok_alpha_op.secret_hash,
                    subject="op-alpha",
                    scopes=["read", "deploy"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                AdminToken(
                    id=tok_alpha_read.token_id,
                    name="alpha-read",
                    secret_hash=tok_alpha_read.secret_hash,
                    subject="read-alpha",
                    scopes=["read"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                AdminToken(
                    id=tok_alpha_ui.token_id,
                    name="alpha-ui",
                    secret_hash=tok_alpha_ui.secret_hash,
                    subject="ui-alpha",
                    scopes=["ui:write"],
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
                # Userless vs user-linked with NO ProjectMember row (FC-2).
                AdminToken(
                    id=tok_removed_member.token_id,
                    name="removed-op",
                    secret_hash=tok_removed_member.secret_hash,
                    subject="removedop",
                    scopes=["read", "deploy"],
                    user_id=user_removed.id,
                    project_id=alpha.id,
                    expires_at=now + dt.timedelta(hours=1),
                ),
            ]
        )
        dev_alpha = Device(
            device_id="aa00bb11cc22",
            project_id=alpha.id,
            platform_type="esp32s3",
            fw_version="1.0.0",
            link_type="wifi",
            power_class="always_on",
            partition_layout="ab-4m-v1",
            ota_slot_size=1966080,
            capabilities=["ota", "apply", "cancel", "rollback", "reboot", "sig"],
            enrolled_at=now,
            last_seen=now,
            mqtt_password_hash=hashlib.sha256(b"pw").hexdigest(),
        )
        dev_beta = Device(
            device_id="bb00cc11dd22",
            project_id=beta.id,
            platform_type="esp32s3",
            fw_version="1.0.0",
            link_type="wifi",
            power_class="always_on",
            partition_layout="ab-4m-v1",
            ota_slot_size=1966080,
            capabilities=["ota", "apply", "cancel", "rollback", "reboot"],
            enrolled_at=now,
            last_seen=now,
            mqtt_password_hash=hashlib.sha256(b"pw").hexdigest(),
        )
        art = Artifact(
            sha256=sha,
            kind="user_firmware",
            target="esp32s3",
            size_bytes=1026,
            partition_layout="ab-4m-v1",
            has_lib_marker=True,
            sig=sign_digest(sha, sign_priv),
        )
        session.add_all([dev_alpha, dev_beta, art])
        await session.flush()
        session.add(
            ArtifactVersion(
                project_id=alpha.id,
                target="esp32s3",
                version="1.1.0",
                sha256=sha,
            )
        )
        session.add(
            DeviceLog(
                device_id="aa00bb11cc22",
                logged_at=now,
                received_at=now,
                level="I",
                text="[prev-boot] watchdog reset",
                dropped=0,
            )
        )
        await session.commit()
        alpha_id = alpha.id

    # Concurrent PG17 atomic nonce consumption race.
    pg_store = PostgresMcpStateStore(sessionmaker)
    jti = uuid.uuid4().hex
    args_sha = canonical_args_sha256({"project": "alpha", "version": "1.1.0"})
    win1, win2 = await asyncio.gather(
        pg_store.consume_nonce(
            jti=jti,
            token_id=tok_alpha_op.token_id,
            project_id=alpha_id,
            tool_name="start_cohort_rollout",
            args_sha256=args_sha,
            expires_at=now + dt.timedelta(minutes=5),
        ),
        pg_store.consume_nonce(
            jti=jti,
            token_id=tok_alpha_op.token_id,
            project_id=alpha_id,
            tool_name="start_cohort_rollout",
            args_sha256=args_sha,
            expires_at=now + dt.timedelta(minutes=5),
        ),
    )
    assert (win1, win2).count(True) == 1

    settings = settings_for_tests(
        ff_mcp_enabled=True,
        mcp_mrtr_secret="pg-mrtr-secret",
        artifact_signing_public_keys=sign_pub,
    )
    publisher = FakeCommandPublisher()
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_sessionmaker] = lambda: sessionmaker
    app.dependency_overrides[get_command_publisher] = lambda: publisher

    op_hdr = {"Authorization": f"Bearer {tok_alpha_op.token}"}
    read_hdr = {"Authorization": f"Bearer {tok_alpha_read.token}"}
    ui_hdr = {"Authorization": f"Bearer {tok_alpha_ui.token}"}
    removed_hdr = {"Authorization": f"Bearer {tok_removed_member.token}"}

    async with client_for(app) as client:
        # ui:write-only token denied on status.
        ui_resp = await client.post(
            "/v1/mcp",
            headers=ui_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "resources/read",
                "params": {"uri": "fleetforge://projects/alpha/status"},
            },
        )
        assert ui_resp.json()["error"]["code"] == ERR_FORBIDDEN

        # Removed ProjectMember token hidden uniformly (-32002).
        rem_resp = await client.post(
            "/v1/mcp",
            headers=removed_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"uri": "fleetforge://projects/alpha/status"},
            },
        )
        assert rem_resp.json()["error"]["code"] == ERR_RESOURCE_NOT_FOUND

        # Read status, KPIs, health, crash-ring ([prev-boot]), and precheck.
        for idx, uri in enumerate(
            (
                "fleetforge://projects/alpha/status",
                "fleetforge://projects/alpha/kpis",
                "fleetforge://projects/alpha/devices/aa00bb11cc22/health",
            ),
            start=30,
        ):
            res_resp = await client.post(
                "/v1/mcp",
                headers=read_hdr,
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "resources/read",
                    "params": {"uri": uri},
                },
            )
            assert res_resp.status_code == 200
            parsed_res = json.loads(res_resp.json()["result"]["contents"][0]["text"])
            assert isinstance(parsed_res, dict)

        crash_resp = await client.post(
            "/v1/mcp",
            headers=read_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {"uri": "fleetforge://projects/alpha/devices/aa00bb11cc22/crash-ring"},
            },
        )
        crash_data = json.loads(crash_resp.json()["result"]["contents"][0]["text"])
        assert any("[prev-boot]" in line["text"] for line in crash_data["lines"])

        precheck_resp = await client.post(
            "/v1/mcp",
            headers=read_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "deploy_precheck",
                    "arguments": {
                        "project": "alpha",
                        "device_id": "aa00bb11cc22",
                        "version": "1.1.0",
                    },
                },
            },
        )
        assert precheck_resp.json()["result"]["structuredContent"]["deployable"] is True

        # Cross-project beta hidden uniformly.
        beta_resp = await client.post(
            "/v1/mcp",
            headers=op_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "resources/read",
                "params": {"uri": "fleetforge://projects/beta/devices/bb00cc11dd22/health"},
            },
        )
        assert beta_resp.json()["error"]["code"] == ERR_RESOURCE_NOT_FOUND

        # Cohort rollout via SEP-2663 task + MRTR confirm -> tasks/get -> tasks/cancel.
        start_resp = await client.post(
            "/v1/mcp",
            headers=op_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "_meta": _tasks_meta(),
                    "name": "start_cohort_rollout",
                    "arguments": {"project": "alpha", "version": "1.1.0"},
                },
            },
        )
        start_body = start_resp.json()["result"]
        task_id = start_body["task"]["taskId"]
        req_state = start_body["requestState"]
        assert start_body["task"]["status"] == "input_required"

        viewer_pending = await client.post(
            "/v1/mcp",
            headers=read_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 61,
                "method": "tasks/get",
                "params": {"_meta": _tasks_meta(), "taskId": task_id},
            },
        )
        assert viewer_pending.json()["result"]["status"] == "input_required"
        assert "requestState" not in viewer_pending.json()["result"]
        assert "inputRequests" not in viewer_pending.json()["result"]

        upd_resp = await client.post(
            "/v1/mcp",
            headers=op_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tasks/update",
                "params": {
                    "_meta": _tasks_meta(),
                    "taskId": task_id,
                    "requestState": req_state,
                    "inputResponses": {
                        "confirm": {"action": "accept", "content": {"confirmed": True}}
                    },
                },
            },
        )
        assert upd_resp.json()["result"]["status"] == "working"
        assert any(
            dev_id == "aa00bb11cc22" and p["type"] == "stage" for dev_id, p in publisher.published
        )

        get_resp = await client.post(
            "/v1/mcp",
            headers=read_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tasks/get",
                "params": {"_meta": _tasks_meta(), "taskId": task_id},
            },
        )
        assert get_resp.json()["result"]["status"] == "working"

        cancel_resp = await client.post(
            "/v1/mcp",
            headers=op_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tasks/cancel",
                "params": {"_meta": _tasks_meta(), "taskId": task_id},
            },
        )
        assert cancel_resp.json()["result"] == {}
        assert any(
            dev_id == "aa00bb11cc22" and p["type"] == "cancel" for dev_id, p in publisher.published
        )

        # Rollback & reboot via MRTR.
        for tool in ("rollback_device", "reboot_device"):
            p1 = await client.post(
                "/v1/mcp",
                headers=op_hdr,
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": tool,
                        "arguments": {"project": "alpha", "device_id": "aa00bb11cc22"},
                    },
                },
            )
            p2 = await client.post(
                "/v1/mcp",
                headers=op_hdr,
                json={
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": tool,
                        "arguments": {"project": "alpha", "device_id": "aa00bb11cc22"},
                        "requestState": p1.json()["result"]["requestState"],
                        "inputResponses": {
                            "confirm": {"action": "accept", "content": {"confirmed": True}}
                        },
                    },
                },
            )
            assert p2.json()["result"]["resultType"] == "complete"
        assert any(p["type"] == "rollback" for _, p in publisher.published)
        assert any(p["type"] == "reboot" for _, p in publisher.published)

    # Retention sweep prunes expired mcp_mrtr_nonces and mcp_tasks while keeping active rows.
    async with sessionmaker() as session:
        await session.execute(
            text(
                "INSERT INTO mcp_mrtr_nonces (jti, token_id, project_id, tool_name, args_sha256, expires_at) "
                "VALUES ('expired-jti', :tid, :pid, 'reboot_device', :sha, :old_exp), "
                "('skew-jti', :tid, :pid, 'reboot_device', :sha, :skew_exp)"
            ),
            {
                "tid": tok_alpha_op.token_id,
                "pid": alpha_id,
                "sha": args_sha,
                "old_exp": now - dt.timedelta(minutes=10),
                "skew_exp": now - dt.timedelta(minutes=1),
            },
        )
        await session.execute(
            text(
                "INSERT INTO mcp_tasks (project_id, owner_token_id, owner_subject, tool_name, status, args_json, args_sha256, expires_at) "
                "VALUES (:pid, :tid, 'op', 'start_cohort_rollout', 'completed', '{}'::jsonb, :sha, :old_exp)"
            ),
            {
                "pid": alpha_id,
                "tid": tok_alpha_op.token_id,
                "sha": args_sha,
                "old_exp": now - dt.timedelta(minutes=1),
            },
        )
        await session.commit()

    async with sessionmaker() as session:
        sweep_res = await retention.sweep(session, now=now)
        await session.commit()
    assert sweep_res.mcp_mrtr_nonces == 1
    assert sweep_res.mcp_tasks == 1
