"""Stateless MCP `2026-07-28` wire constants, schemas, and request/argument validators."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal, Protocol

from fleetforge import __version__
from fleetforge.deploy_precheck import GATING_CODES
from fleetforge.identity import is_valid_device_id
from fleetforge.rollout_types import VERSION_PATTERN

MCP_PROTOCOL_VERSION = "2026-07-28"
TASKS_EXTENSION_ID = "io.modelcontextprotocol/tasks"

ERR_SERVER_UNAVAILABLE = -32000
ERR_RESOURCE_NOT_FOUND = -32002
ERR_FORBIDDEN = -32003
ERR_TASK_CAPABILITY_REQUIRED = -32021
ERR_PARSE_ERROR = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL_ERROR = -32603

READ_SCOPES: frozenset[str] = frozenset({"read", "write:artifacts", "deploy", "enroll"})
ROLE_RANK: dict[str, int] = {"viewer": 1, "operator": 2, "owner": 3}

PROJECT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\Z")
MAX_PARALLEL_LIMIT = 50
DEFAULT_CRASH_RING_LIMIT = 100

_STATUS_URI_RE = re.compile(r"^fleetforge://projects/([a-z0-9][a-z0-9-]{0,31})/status\Z")
_KPIS_URI_RE = re.compile(r"^fleetforge://projects/([a-z0-9][a-z0-9-]{0,31})/kpis\Z")
_CRASH_RING_URI_RE = re.compile(
    r"^fleetforge://projects/([a-z0-9][a-z0-9-]{0,31})/devices/([0-9a-f]{12})/crash-ring\Z"
)
_HEALTH_URI_RE = re.compile(
    r"^fleetforge://projects/([a-z0-9][a-z0-9-]{0,31})/devices/([0-9a-f]{12})/health\Z"
)

READ_TOOLS: frozenset[str] = frozenset({"fleet_status", "deploy_precheck"})
MUTATING_TOOLS: frozenset[str] = frozenset(
    {"start_cohort_rollout", "cancel_cohort_rollout", "rollback_device", "reboot_device"}
)
ALL_TOOLS: frozenset[str] = READ_TOOLS | MUTATING_TOOLS

RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": "fleetforge://projects/{slug}/status",
        "name": "Project fleet status",
        "description": "Live devices, firmware versions, heap metrics, and active rollout state.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "fleetforge://projects/{slug}/kpis",
        "name": "Project deploy KPIs",
        "description": "Delivery success and fleet safety KPIs across deploy history.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "fleetforge://projects/{slug}/devices/{device_id}/crash-ring",
        "name": "Device crash ring and error logs",
        "description": "Recent prev-boot crash-ring lines, warnings/errors, and fault reset counts.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "fleetforge://projects/{slug}/devices/{device_id}/health",
        "name": "Device health snapshot",
        "description": "Latest heartbeat metrics, telemetry, fault resets, and deploy summary.",
        "mimeType": "application/json",
    },
]

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "fleet_status",
        "description": "Read fleet device status, presence, heap health, and active rollouts for a project.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$"},
            },
            "required": ["project"],
            "additionalProperties": False,
        },
    },
    {
        "name": "deploy_precheck",
        "description": "Run a side-effect-free OTA deploy precheck for a device and firmware version.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$"},
                "device_id": {"type": "string", "pattern": "^[0-9a-f]{12}$"},
                "version": {"type": "string", "minLength": 1, "maxLength": 64},
                "apply": {"type": "string", "enum": ["auto", "on_command"], "default": "auto"},
                "override": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(GATING_CODES)},
                    "maxItems": 8,
                    "default": [],
                },
            },
            "required": ["project", "device_id", "version"],
            "additionalProperties": False,
        },
    },
    {
        "name": "start_cohort_rollout",
        "description": "Start a staged OTA cohort rollout after mandatory MRTR operator confirmation.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$"},
                "version": {"type": "string", "minLength": 1, "maxLength": 64},
                "target_filter": {"type": "string", "enum": ["dev", "all"], "default": "all"},
                "canary": {"type": "boolean", "default": True},
                "max_parallel": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                "group_id": {"type": ["string", "null"], "format": "uuid"},
                "apply": {"type": "string", "enum": ["auto", "on_command"], "default": "auto"},
                "override": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(GATING_CODES)},
                    "maxItems": 8,
                    "default": [],
                },
            },
            "required": ["project", "version"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_cohort_rollout",
        "description": "Cancel pre-apply in-flight OTA deploys across a project cohort after MRTR confirmation.",
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$"},
                "version": {"type": ["string", "null"], "minLength": 1, "maxLength": 64},
                "target_filter": {"type": "string", "enum": ["dev", "all"], "default": "all"},
                "group_id": {"type": ["string", "null"], "format": "uuid"},
            },
            "required": ["project"],
            "additionalProperties": False,
        },
    },
    {
        "name": "rollback_device",
        "description": "Command a device to roll back to its previous OTA slot after MRTR confirmation.",
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$"},
                "device_id": {"type": "string", "pattern": "^[0-9a-f]{12}$"},
            },
            "required": ["project", "device_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reboot_device",
        "description": "Command a device to reboot on its active image after MRTR confirmation.",
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$"},
                "device_id": {"type": "string", "pattern": "^[0-9a-f]{12}$"},
            },
            "required": ["project", "device_id"],
            "additionalProperties": False,
        },
    },
]


@dataclass(frozen=True, slots=True)
class McpPrincipal:
    """Transport-agnostic caller identity mapped from an authenticated `ffa_` credential."""

    token_id: uuid.UUID
    subject: str
    scopes: tuple[str, ...]
    user_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    is_superadmin: bool = False


class JsonRpcError(Exception):
    """Structured JSON-RPC 2.0 protocol or domain error."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(frozen=True, slots=True)
class ParsedResourceUri:
    """Parsed Fleetforge read-only MCP resource URI."""

    kind: Literal["status", "kpis", "crash-ring", "health"]
    project_slug: str
    device_id: str | None = None


def parse_resource_uri(uri: str) -> ParsedResourceUri:
    """Parse a Fleetforge resource URI or raise uniform `-32002` on unknown URIs."""
    if m := _STATUS_URI_RE.match(uri):
        return ParsedResourceUri(kind="status", project_slug=m.group(1))
    if m := _KPIS_URI_RE.match(uri):
        return ParsedResourceUri(kind="kpis", project_slug=m.group(1))
    if m := _CRASH_RING_URI_RE.match(uri):
        return ParsedResourceUri(kind="crash-ring", project_slug=m.group(1), device_id=m.group(2))
    if m := _HEALTH_URI_RE.match(uri):
        return ParsedResourceUri(kind="health", project_slug=m.group(1), device_id=m.group(2))
    raise JsonRpcError(ERR_RESOURCE_NOT_FOUND, "resource not found")


def discover_payload() -> dict[str, Any]:
    """Return the MCP `2026-07-28` `server/discover` capability manifest."""
    return {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "supportedProtocolVersions": [MCP_PROTOCOL_VERSION],
        "serverInfo": {
            "name": "fleetforge",
            "version": __version__,
        },
        "capabilities": {
            "resources": {"subscribe": False, "listChanged": False},
            "tools": {"listChanged": False},
            "extensions": {
                TASKS_EXTENSION_ID: {
                    "methods": ["tasks/get", "tasks/update", "tasks/cancel"],
                },
            },
        },
        "instructions": (
            "Fleetforge stateless MCP 2026-07-28 operator adapter. Read fleet status, KPIs, "
            "device health, and crash-ring resources; run deploy prechecks; and execute "
            "MRTR-confirmed cohort rollouts, cancels, rollbacks, or reboots. Human-only "
            "operations (token management, user/member changes, secrets, device deletion, "
            "signing keys, and partition profiles) are not exposed."
        ),
    }


def client_supports_tasks(params: Mapping[str, Any] | None) -> bool:
    """Return True when the request declares `io.modelcontextprotocol/tasks` in `params._meta`."""
    if not isinstance(params, Mapping):
        return False
    meta = params.get("_meta")
    if not isinstance(meta, Mapping):
        return False
    for cap_key in ("io.modelcontextprotocol/clientCapabilities", "capabilities"):
        caps = meta.get(cap_key)
        if not isinstance(caps, Mapping):
            continue
        extensions = caps.get("extensions")
        if isinstance(extensions, Mapping) and TASKS_EXTENSION_ID in extensions:
            ext_val = extensions.get(TASKS_EXTENSION_ID)
            if ext_val is not None and ext_val is not False:
                return True
    return False


def _require_allowed_keys(args: Mapping[str, Any], allowed: frozenset[str]) -> None:
    extra = sorted(set(args.keys()) - allowed)
    if extra:
        raise JsonRpcError(ERR_INVALID_PARAMS, f"unexpected argument(s): {', '.join(extra)}")


def _require_project(args: Mapping[str, Any]) -> str:
    val = args.get("project")
    if not isinstance(val, str) or not PROJECT_SLUG_RE.match(val):
        raise JsonRpcError(ERR_INVALID_PARAMS, "project must be a valid project slug")
    return val


def _require_device_id(args: Mapping[str, Any]) -> str:
    val = args.get("device_id")
    if not isinstance(val, str) or not is_valid_device_id(val):
        raise JsonRpcError(ERR_INVALID_PARAMS, "device_id must be a 12-hex lowercase MAC")
    return val


def _require_version(val: Any) -> str:
    if not isinstance(val, str) or not VERSION_PATTERN.match(val):
        raise JsonRpcError(ERR_INVALID_PARAMS, "version must match Fleetforge version format")
    return val


def _require_apply(args: Mapping[str, Any]) -> str:
    val = args.get("apply", "auto")
    if val not in ("auto", "on_command"):
        raise JsonRpcError(ERR_INVALID_PARAMS, "apply must be 'auto' or 'on_command'")
    return str(val)


def _require_target_filter(args: Mapping[str, Any]) -> str:
    val = args.get("target_filter", "all")
    if val not in ("dev", "all"):
        raise JsonRpcError(ERR_INVALID_PARAMS, "target_filter must be 'dev' or 'all'")
    return str(val)


def _require_override(args: Mapping[str, Any]) -> list[str]:
    val = args.get("override", [])
    if not isinstance(val, list) or len(val) > 8:
        raise JsonRpcError(ERR_INVALID_PARAMS, "override must be a list of at most 8 codes")
    allowed = set(GATING_CODES)
    out: list[str] = []
    for item in val:
        if not isinstance(item, str) or item not in allowed:
            raise JsonRpcError(ERR_INVALID_PARAMS, f"invalid override code: {item!r}")
        if item not in out:
            out.append(item)
    return out


def _optional_group_id(args: Mapping[str, Any]) -> str | None:
    val = args.get("group_id")
    if val is None:
        return None
    if not isinstance(val, str):
        raise JsonRpcError(ERR_INVALID_PARAMS, "group_id must be a UUID string or null")
    try:
        return str(uuid.UUID(val))
    except ValueError:
        raise JsonRpcError(ERR_INVALID_PARAMS, "group_id must be a valid UUID") from None


def validate_tool_arguments(tool_name: str, raw_args: Any) -> dict[str, Any]:
    """Validate and normalize arguments for `tool_name` strictly (`extra='forbid'`)."""
    if not isinstance(raw_args, Mapping):
        raise JsonRpcError(ERR_INVALID_PARAMS, "arguments must be a JSON object")

    if tool_name == "fleet_status":
        _require_allowed_keys(raw_args, frozenset({"project"}))
        return {"project": _require_project(raw_args)}

    if tool_name == "deploy_precheck":
        _require_allowed_keys(
            raw_args, frozenset({"project", "device_id", "version", "apply", "override"})
        )
        return {
            "project": _require_project(raw_args),
            "device_id": _require_device_id(raw_args),
            "version": _require_version(raw_args.get("version")),
            "apply": _require_apply(raw_args),
            "override": _require_override(raw_args),
        }

    if tool_name == "start_cohort_rollout":
        _require_allowed_keys(
            raw_args,
            frozenset(
                {
                    "project",
                    "version",
                    "target_filter",
                    "canary",
                    "max_parallel",
                    "group_id",
                    "apply",
                    "override",
                }
            ),
        )
        canary = raw_args.get("canary", True)
        if type(canary) is not bool:
            raise JsonRpcError(ERR_INVALID_PARAMS, "canary must be a boolean")
        max_parallel = raw_args.get("max_parallel", 5)
        if type(max_parallel) is not int or not (1 <= max_parallel <= MAX_PARALLEL_LIMIT):
            raise JsonRpcError(
                ERR_INVALID_PARAMS,
                f"max_parallel must be an integer between 1 and {MAX_PARALLEL_LIMIT}",
            )
        return {
            "project": _require_project(raw_args),
            "version": _require_version(raw_args.get("version")),
            "target_filter": _require_target_filter(raw_args),
            "canary": canary,
            "max_parallel": max_parallel,
            "group_id": _optional_group_id(raw_args),
            "apply": _require_apply(raw_args),
            "override": _require_override(raw_args),
        }

    if tool_name == "cancel_cohort_rollout":
        _require_allowed_keys(
            raw_args, frozenset({"project", "version", "target_filter", "group_id"})
        )
        raw_ver = raw_args.get("version")
        version = _require_version(raw_ver) if raw_ver is not None else None
        return {
            "project": _require_project(raw_args),
            "version": version,
            "target_filter": _require_target_filter(raw_args),
            "group_id": _optional_group_id(raw_args),
        }

    if tool_name in ("rollback_device", "reboot_device"):
        _require_allowed_keys(raw_args, frozenset({"project", "device_id"}))
        return {
            "project": _require_project(raw_args),
            "device_id": _require_device_id(raw_args),
        }

    raise JsonRpcError(ERR_INVALID_PARAMS, f"unknown tool: {tool_name}")


class McpBackendError(Exception):
    """Base error raised by `FleetMcpBackend` adapters."""


class McpNotFoundError(McpBackendError):
    """Raised uniformly when a project, device, or task is missing or hidden by RBAC."""


class McpPermissionError(McpBackendError):
    """Raised when a visible resource/action lacks required scope or project role."""


class McpValidationError(McpBackendError):
    """Raised on domain validation errors (e.g. invalid version)."""


class McpConflictError(McpBackendError):
    """Raised when device capability/state prevents a command."""


class McpUnavailableError(McpBackendError):
    """Raised when broker/artifact URL configuration is unavailable."""


@dataclass(frozen=True, slots=True)
class AuthorizedProject:
    """Project metadata after visibility, scope, and role checks pass."""

    id: uuid.UUID
    slug: str
    name: str


@dataclass(frozen=True, slots=True)
class MutationPreview:
    """Read-only preview and project ID produced before minting an MRTR token."""

    project_id: uuid.UUID
    project_slug: str
    summary: str
    target: str | None = None


@dataclass(frozen=True, slots=True)
class RolloutPollOutcome:
    """Refreshed status of an async cohort rollout task."""

    status: Literal["working", "completed", "failed", "cancelled"]
    status_message: str
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class FleetMcpBackend(Protocol):
    """Domain Port decoupling MCP protocol handling from Fleetforge persistence and MQTT."""

    async def authorize_project_id(
        self, principal: McpPrincipal, project_id: uuid.UUID, *, min_role: str, required_scope: str
    ) -> AuthorizedProject: ...
    async def list_visible_projects(self, principal: McpPrincipal) -> list[AuthorizedProject]: ...
    async def get_project_status(
        self, principal: McpPrincipal, project_slug: str
    ) -> dict[str, Any]: ...
    async def get_project_kpis(
        self, principal: McpPrincipal, project_slug: str
    ) -> dict[str, Any]: ...
    async def get_device_health(
        self, principal: McpPrincipal, project_slug: str, device_id: str
    ) -> dict[str, Any]: ...
    async def get_device_crash_ring(
        self,
        principal: McpPrincipal,
        project_slug: str,
        device_id: str,
        *,
        limit: int = DEFAULT_CRASH_RING_LIMIT,
    ) -> dict[str, Any]: ...
    async def run_deploy_precheck(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        version: str,
        apply: str = "auto",
        override: Sequence[str] = (),
    ) -> dict[str, Any]: ...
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
        override: Sequence[str],
    ) -> MutationPreview: ...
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
        override: Sequence[str],
    ) -> dict[str, Any]: ...
    async def get_rollout_status(
        self,
        principal: McpPrincipal,
        *,
        project_id: uuid.UUID,
        rollout_ref: str | None,
        version: str,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> RolloutPollOutcome: ...
    async def preview_cancel_cohort_rollout(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        version: str | None,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> MutationPreview: ...
    async def cancel_cohort_rollout(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        version: str | None,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> dict[str, Any]: ...
    async def preview_device_command(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        command_type: Literal["rollback", "reboot"],
    ) -> MutationPreview: ...
    async def send_device_command(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        command_type: Literal["rollback", "reboot"],
    ) -> dict[str, Any]: ...


def evaluate_rollout_poll(
    *,
    proj_slug: str,
    version: str,
    rollout_row: Any,
    rollout_ref: str | None,
    devices: list[Any],
    snaps: dict[str, Any],
) -> RolloutPollOutcome:
    """Compute a `RolloutPollOutcome` from persisted `ProjectRollout` and device deploy snapshots."""
    confirmed = in_flight = failed = rolled_back = cancelled = 0
    for dev in devices:
        snap = snaps.get(dev.device_id)
        if dev.fw_version == version or (
            snap is not None and snap.artifact_version == version and snap.state == "confirmed"
        ):
            confirmed += 1
        elif snap is not None and snap.artifact_version == version:
            if not snap.is_terminal:
                in_flight += 1
            elif snap.state == "rolled_back":
                rolled_back += 1
            elif snap.state == "cancelled":
                cancelled += 1
            else:
                failed += 1
    summary = {
        "project": proj_slug,
        "version": version,
        "rollout_id": str(rollout_row.id) if rollout_row is not None else rollout_ref,
        "rollout_status": rollout_row.status if rollout_row is not None else "unknown",
        "close_reason": rollout_row.close_reason if rollout_row is not None else None,
        "total_devices": len(devices),
        "confirmed": confirmed,
        "in_flight": in_flight,
        "failed": failed,
        "rolled_back": rolled_back,
        "cancelled": cancelled,
    }
    if rollout_row is not None and rollout_row.status == "halted":
        msg = rollout_row.close_reason or "rollout halted"
        return RolloutPollOutcome(
            "failed", msg, error={"code": -32000, "message": msg, "data": summary}
        )
    if rollout_row is not None and rollout_row.status in ("cancelled", "superseded"):
        return RolloutPollOutcome(
            "cancelled",
            rollout_row.close_reason or f"rollout {rollout_row.status}",
            result=summary,
        )
    if rollout_row is not None and rollout_row.status == "completed":
        return RolloutPollOutcome(
            "completed",
            f"rollout {version} completed ({confirmed}/{len(devices)} confirmed)",
            result=summary,
        )
    if in_flight == 0 and (failed > 0 or rolled_back > 0):
        return RolloutPollOutcome(
            "failed",
            f"rollout {version} failed ({failed} failed, {rolled_back} rolled back)",
            error={"code": -32000, "message": "cohort rollout failed", "data": summary},
        )
    if in_flight == 0 and confirmed == len(devices):
        return RolloutPollOutcome(
            "completed",
            f"rollout {version} completed ({confirmed}/{len(devices)} confirmed)",
            result=summary,
        )
    return RolloutPollOutcome(
        "working",
        f"rollout {version} in progress ({confirmed}/{len(devices)} confirmed, {in_flight} in flight)",
    )


def _iso(val: dt.datetime | None) -> str | None:
    return val.isoformat() if val is not None else None


def deploy_snapshot_dict(snap: Any) -> dict[str, Any] | None:
    """Serialize a `DeploySnapshot` into a sanitized MCP summary dict."""
    if snap is None:
        return None
    return {
        "cmd_id": snap.cmd_id,
        "state": snap.state,
        "artifact_version": snap.artifact_version,
        "is_terminal": snap.is_terminal,
    }


def format_project_kpis(project_slug: str, kpis: Any) -> dict[str, Any]:
    """Serialize `DeployKpis` for `fleetforge://projects/{slug}/kpis`."""
    payload = asdict(kpis)
    payload["project"] = project_slug
    return payload


def format_project_status(
    proj: Any,
    devices: list[Any],
    online_flags: dict[str, bool],
    deploys: dict[str, Any],
    open_rollouts: list[Any],
) -> dict[str, Any]:
    """Build sanitized project status payload without secret or password-hash fields."""
    online_n = sum(1 for d in devices if online_flags.get(d.device_id, False))
    return {
        "project": {
            "slug": proj.slug,
            "name": proj.name,
            "track_mode": proj.track_mode,
            "auto_deploy_target": proj.auto_deploy_target,
        },
        "summary": {
            "total_devices": len(devices),
            "online_devices": online_n,
            "offline_devices": len(devices) - online_n,
            "safe_mode_devices": sum(1 for d in devices if d.safe_mode),
            "active_rollouts": len(open_rollouts),
        },
        "devices": [
            {
                "device_id": d.device_id,
                "name": d.name,
                "platform_type": d.platform_type,
                "fw_version": d.fw_version,
                "online": online_flags.get(d.device_id, False),
                "safe_mode": bool(d.safe_mode),
                "free_heap": d.free_heap,
                "largest_free_block": d.largest_free_block,
                "rssi": d.rssi,
                "last_seen": _iso(d.last_seen),
                "last_reset_reason": d.last_reset_reason,
                "deploy": deploy_snapshot_dict(deploys.get(d.device_id)),
            }
            for d in devices
        ],
        "active_rollouts": [
            {
                "id": str(r.id),
                "version": r.version,
                "target_filter": r.target_filter,
                "target_chip": r.target_chip,
                "group_id": str(r.group_id) if r.group_id else None,
                "status": r.status,
                "created_at": r.created_at.isoformat(),
            }
            for r in open_rollouts
        ],
    }


def format_device_health(
    proj_slug: str,
    dev: Any,
    *,
    online: bool,
    faults: dict[str, int],
    metrics: list[Any],
    deploy_snap: Any,
) -> dict[str, Any]:
    """Build sanitized device health payload without secret or password-hash fields."""
    return {
        "project": proj_slug,
        "device_id": dev.device_id,
        "name": dev.name,
        "platform_type": dev.platform_type,
        "fw_version": dev.fw_version,
        "agent_version": dev.agent_version,
        "link_type": dev.link_type,
        "power_class": str(dev.power_class),
        "online": online,
        "safe_mode": bool(dev.safe_mode),
        "last_seen": _iso(dev.last_seen),
        "health_at": _iso(dev.health_at),
        "uptime_s": dev.uptime_s,
        "rssi": dev.rssi,
        "free_heap": dev.free_heap,
        "min_free_heap": dev.min_free_heap,
        "largest_free_block": dev.largest_free_block,
        "boot_ok": dev.boot_ok,
        "last_reset_reason": dev.last_reset_reason,
        "fault_resets": faults,
        "metrics": [{"name": m.name, "value": m.value, "at": m.at.isoformat()} for m in metrics],
        "deploy": deploy_snapshot_dict(deploy_snap),
    }
