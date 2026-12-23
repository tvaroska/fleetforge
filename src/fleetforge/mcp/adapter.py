"""Stateless MCP `2026-07-28` request dispatcher with `SEP-2322` MRTR and `SEP-2663` Tasks."""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any, Literal

from fleetforge.clock import now_utc
from fleetforge.config import Settings
from fleetforge.mcp.mrtr import (
    MrtrNotConfiguredError,
    MrtrVerificationError,
    build_confirmation_input_requests,
    canonical_args_sha256,
    mint_request_state,
    parse_confirmation_response,
    resolve_mrtr_secret,
    verify_request_state,
)
from fleetforge.mcp.protocol import (
    ERR_FORBIDDEN,
    ERR_INTERNAL_ERROR,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_RESOURCE_NOT_FOUND,
    ERR_SERVER_UNAVAILABLE,
    ERR_TASK_CAPABILITY_REQUIRED,
    MUTATING_TOOLS,
    RESOURCE_TEMPLATES,
    TOOLS_CATALOG,
    FleetMcpBackend,
    JsonRpcError,
    McpBackendError,
    McpConflictError,
    McpNotFoundError,
    McpPermissionError,
    McpPrincipal,
    McpUnavailableError,
    McpValidationError,
    MutationPreview,
    client_supports_tasks,
    discover_payload,
    parse_resource_uri,
    validate_tool_arguments,
)
from fleetforge.mcp.store import McpStateStore, McpTaskRecord

audit_logger = logging.getLogger("fleetforge.mcp.audit")


def _json_rpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _json_rpc_err(
    req_id: Any, code: int, message: str, *, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _task_wire_dict(task: McpTaskRecord) -> dict[str, Any]:
    ttl_ms = max(0, int((task.expires_at - task.created_at).total_seconds() * 1000))
    payload: dict[str, Any] = {
        "taskId": str(task.task_id),
        "status": task.status,
        "createdAt": task.created_at.isoformat(),
        "lastUpdatedAt": task.updated_at.isoformat(),
        "ttlMs": ttl_ms,
        "pollIntervalMs": task.poll_interval_ms,
    }
    if task.status_message is not None:
        payload["statusMessage"] = task.status_message
    return payload


def _tool_complete_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "resultType": "complete",
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str),
            }
        ],
        "structuredContent": payload,
        "isError": False,
    }


def _emit_audit(
    *,
    principal: McpPrincipal,
    method: str,
    name: str | None,
    project: str | None,
    target: str | None,
    outcome: str,
    task_id: str | None = None,
    args_sha256: str | None = None,
) -> None:
    record = {
        "token_id": str(principal.token_id),
        "subject": principal.subject,
        "method": method,
        "name": name,
        "project": project,
        "target": target,
        "outcome": outcome,
        "task_id": task_id,
        "args_sha256": args_sha256,
    }
    audit_logger.info(json.dumps(record, separators=(",", ":"), sort_keys=True))


def _translate_error(exc: Exception) -> JsonRpcError:
    if isinstance(exc, McpNotFoundError):
        return JsonRpcError(ERR_RESOURCE_NOT_FOUND, "resource not found")
    if isinstance(exc, McpPermissionError):
        return JsonRpcError(ERR_FORBIDDEN, str(exc))
    if isinstance(exc, (McpValidationError, McpConflictError)):
        return JsonRpcError(ERR_INVALID_PARAMS, str(exc))
    if isinstance(exc, McpUnavailableError):
        return JsonRpcError(ERR_SERVER_UNAVAILABLE, str(exc))
    if isinstance(exc, MrtrNotConfiguredError):
        return JsonRpcError(ERR_SERVER_UNAVAILABLE, str(exc), data={"code": "mrtr_not_configured"})
    return JsonRpcError(ERR_INTERNAL_ERROR, "internal error")


def _error_outcome(err: JsonRpcError) -> str:
    if err.data and err.data.get("code") == "replay":
        return "replay"
    if err.code in (ERR_FORBIDDEN, ERR_TASK_CAPABILITY_REQUIRED):
        return "denied"
    if err.code in (ERR_INVALID_PARAMS, ERR_INVALID_REQUEST, ERR_METHOD_NOT_FOUND):
        return "invalid"
    return "error"


class McpAdapter:
    """Pure JSON-RPC 2.0 dispatcher implementing MCP `2026-07-28`, `MRTR`, and `SEP-2663` Tasks."""

    def __init__(
        self, *, backend: FleetMcpBackend, store: McpStateStore, settings: Settings
    ) -> None:
        self._backend = backend
        self._store = store
        self._settings = settings

    async def handle_request(self, principal: McpPrincipal, payload: Any) -> dict[str, Any]:
        """Process one JSON-RPC 2.0 request dictionary and emit an audit log entry."""
        if not isinstance(payload, Mapping):
            _emit_audit(
                principal=principal,
                method="<invalid>",
                name=None,
                project=None,
                target=None,
                outcome="invalid",
            )
            return _json_rpc_err(None, ERR_INVALID_REQUEST, "request must be a JSON object")

        req_id = payload.get("id")
        if type(req_id) is bool or isinstance(req_id, (dict, list)):
            _emit_audit(
                principal=principal,
                method="<invalid>",
                name=None,
                project=None,
                target=None,
                outcome="invalid",
            )
            return _json_rpc_err(None, ERR_INVALID_REQUEST, "invalid JSON-RPC id")

        method = payload.get("method")
        if payload.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
            _emit_audit(
                principal=principal,
                method=str(method) if isinstance(method, str) and method else "<invalid>",
                name=None,
                project=None,
                target=None,
                outcome="invalid",
            )
            msg = (
                "jsonrpc must be '2.0'"
                if payload.get("jsonrpc") != "2.0"
                else "method must be a non-empty string"
            )
            return _json_rpc_err(req_id, ERR_INVALID_REQUEST, msg)

        raw_params = payload.get("params")
        if raw_params is not None and not isinstance(raw_params, Mapping):
            _emit_audit(
                principal=principal,
                method=method,
                name=None,
                project=None,
                target=None,
                outcome="invalid",
            )
            return _json_rpc_err(req_id, ERR_INVALID_PARAMS, "params must be a JSON object")
        params: Mapping[str, Any] = raw_params if raw_params is not None else {}

        ctx: dict[str, str | None] = {
            "name": None,
            "project": None,
            "target": None,
            "task_id": None,
            "args_sha256": None,
        }
        try:
            outcome, result = await self._dispatch(principal, method, params, ctx)
            _emit_audit(principal=principal, method=method, outcome=outcome, **ctx)
            return _json_rpc_ok(req_id, result)
        except JsonRpcError as exc:
            _emit_audit(principal=principal, method=method, outcome=_error_outcome(exc), **ctx)
            return _json_rpc_err(req_id, exc.code, exc.message, data=exc.data)
        except (McpBackendError, MrtrNotConfiguredError) as exc:
            rpc_err = _translate_error(exc)
            _emit_audit(principal=principal, method=method, outcome=_error_outcome(rpc_err), **ctx)
            return _json_rpc_err(req_id, rpc_err.code, rpc_err.message, data=rpc_err.data)

    async def _dispatch(
        self,
        principal: McpPrincipal,
        method: str,
        params: Mapping[str, Any],
        ctx: dict[str, str | None],
    ) -> tuple[str, dict[str, Any]]:
        if method == "ping":
            return "ok", {}
        if method == "initialize":
            raise JsonRpcError(
                ERR_METHOD_NOT_FOUND,
                "initialize is retired in MCP 2026-07-28 (stateless); use server/discover",
            )
        if method == "server/discover":
            return "ok", discover_payload()
        if method == "resources/list":
            return "ok", await self._resources_list(principal)
        if method == "resources/templates/list":
            await self._backend.list_visible_projects(principal)
            return "ok", {"resourceTemplates": RESOURCE_TEMPLATES}
        if method == "resources/read":
            return "ok", await self._resources_read(principal, params, ctx)
        if method == "tools/list":
            return "ok", {"tools": TOOLS_CATALOG}
        if method == "tools/call":
            return await self._tools_call(principal, params, ctx)
        if method in ("tasks/get", "tasks/update", "tasks/cancel"):
            return await self._handle_task_method(principal, method, params, ctx)
        raise JsonRpcError(ERR_METHOD_NOT_FOUND, f"method not found: {method}")

    async def _resources_list(self, principal: McpPrincipal) -> dict[str, Any]:
        projects = await self._backend.list_visible_projects(principal)
        resources: list[dict[str, Any]] = []
        for proj in projects:
            resources.extend(
                [
                    {
                        "uri": f"fleetforge://projects/{proj.slug}/status",
                        "name": f"{proj.slug} fleet status",
                        "description": f"Live device status and active rollouts for {proj.slug}.",
                        "mimeType": "application/json",
                    },
                    {
                        "uri": f"fleetforge://projects/{proj.slug}/kpis",
                        "name": f"{proj.slug} deploy KPIs",
                        "description": f"Delivery success and fleet safety KPIs for {proj.slug}.",
                        "mimeType": "application/json",
                    },
                ]
            )
        return {"resources": resources}

    async def _resources_read(
        self,
        principal: McpPrincipal,
        params: Mapping[str, Any],
        ctx: dict[str, str | None],
    ) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise JsonRpcError(ERR_INVALID_PARAMS, "uri must be a non-empty string")
        ctx["name"] = uri
        parsed = parse_resource_uri(uri)
        ctx["project"] = parsed.project_slug
        ctx["target"] = parsed.device_id
        if parsed.kind == "status":
            data = await self._backend.get_project_status(principal, parsed.project_slug)
        elif parsed.kind == "kpis":
            data = await self._backend.get_project_kpis(principal, parsed.project_slug)
        elif parsed.kind == "crash-ring":
            if parsed.device_id is None:
                raise JsonRpcError(ERR_RESOURCE_NOT_FOUND, "resource not found")
            data = await self._backend.get_device_crash_ring(
                principal, parsed.project_slug, parsed.device_id
            )
        else:
            if parsed.device_id is None:
                raise JsonRpcError(ERR_RESOURCE_NOT_FOUND, "resource not found")
            data = await self._backend.get_device_health(
                principal, parsed.project_slug, parsed.device_id
            )
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, separators=(",", ":"), sort_keys=True, default=str),
                }
            ]
        }

    async def _tools_call(
        self,
        principal: McpPrincipal,
        params: Mapping[str, Any],
        ctx: dict[str, str | None],
    ) -> tuple[str, dict[str, Any]]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            raise JsonRpcError(ERR_INVALID_PARAMS, "tool name must be a non-empty string")
        ctx["name"] = tool_name

        args = validate_tool_arguments(tool_name, params.get("arguments", {}))
        ctx["project"] = str(args.get("project")) if args.get("project") else None
        ctx["target"] = (
            str(args["device_id"])
            if "device_id" in args
            else (str(args["group_id"]) if args.get("group_id") else args.get("target_filter"))
        )
        if tool_name == "fleet_status":
            return "ok", _tool_complete_result(
                await self._backend.get_project_status(principal, args["project"])
            )
        if tool_name == "deploy_precheck":
            return "ok", _tool_complete_result(
                await self._backend.run_deploy_precheck(
                    principal,
                    project_slug=args["project"],
                    device_id=args["device_id"],
                    version=args["version"],
                    apply=args["apply"],
                    override=args["override"],
                )
            )
        if tool_name not in MUTATING_TOOLS:
            raise JsonRpcError(ERR_INVALID_PARAMS, f"unknown tool: {tool_name}")
        return await self._call_mutating_tool(principal, tool_name, args, params, ctx)

    async def _preview_mutation(
        self, principal: McpPrincipal, tool_name: str, args: dict[str, Any]
    ) -> MutationPreview:
        if tool_name == "start_cohort_rollout":
            gid = uuid.UUID(args["group_id"]) if args["group_id"] else None
            return await self._backend.preview_cohort_rollout(
                principal,
                project_slug=args["project"],
                version=args["version"],
                target_filter=args["target_filter"],
                canary=args["canary"],
                max_parallel=args["max_parallel"],
                group_id=gid,
                apply=args["apply"],
                override=args["override"],
            )
        if tool_name == "cancel_cohort_rollout":
            gid = uuid.UUID(args["group_id"]) if args["group_id"] else None
            return await self._backend.preview_cancel_cohort_rollout(
                principal,
                project_slug=args["project"],
                version=args["version"],
                target_filter=args["target_filter"],
                group_id=gid,
            )
        cmd: str = "rollback" if tool_name == "rollback_device" else "reboot"
        return await self._backend.preview_device_command(
            principal,
            project_slug=args["project"],
            device_id=args["device_id"],
            command_type=cmd,  # type: ignore[arg-type]
        )

    async def _execute_mutation(
        self, principal: McpPrincipal, tool_name: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        if tool_name == "start_cohort_rollout":
            gid = uuid.UUID(args["group_id"]) if args["group_id"] else None
            return await self._backend.start_cohort_rollout(
                principal,
                project_slug=args["project"],
                version=args["version"],
                target_filter=args["target_filter"],
                canary=args["canary"],
                max_parallel=args["max_parallel"],
                group_id=gid,
                apply=args["apply"],
                override=args["override"],
            )
        if tool_name == "cancel_cohort_rollout":
            gid = uuid.UUID(args["group_id"]) if args["group_id"] else None
            return await self._backend.cancel_cohort_rollout(
                principal,
                project_slug=args["project"],
                version=args["version"],
                target_filter=args["target_filter"],
                group_id=gid,
            )
        cmd: str = "rollback" if tool_name == "rollback_device" else "reboot"
        return await self._backend.send_device_command(
            principal,
            project_slug=args["project"],
            device_id=args["device_id"],
            command_type=cmd,  # type: ignore[arg-type]
        )

    async def _verify_and_consume_mrtr(
        self,
        *,
        principal: McpPrincipal,
        mrtr_key: bytes,
        request_state: Any,
        input_responses: Any,
        project_id: uuid.UUID,
        tool_name: str,
        args_sha256: str,
        flow: Literal["direct", "task"] = "direct",
        task_id: uuid.UUID | None = None,
    ) -> str:
        try:
            verified = verify_request_state(
                key=mrtr_key,
                request_state=request_state,
                token_id=principal.token_id,
                project_id=project_id,
                tool_name=tool_name,
                args_sha256=args_sha256,
                flow=flow,
                task_id=task_id,
            )
            decision = parse_confirmation_response(input_responses)
        except MrtrVerificationError as exc:
            raise JsonRpcError(ERR_INVALID_PARAMS, str(exc), data={"reason": exc.reason}) from None

        consumed = await self._store.consume_nonce(
            jti=verified.jti,
            token_id=principal.token_id,
            project_id=project_id,
            tool_name=tool_name,
            args_sha256=args_sha256,
            expires_at=verified.expires_at,
        )
        if not consumed:
            raise JsonRpcError(
                ERR_INVALID_PARAMS,
                "MRTR confirmation token has already been used",
                data={"code": "replay"},
            )
        return decision

    async def _call_mutating_tool(
        self,
        principal: McpPrincipal,
        tool_name: str,
        args: dict[str, Any],
        params: Mapping[str, Any],
        ctx: dict[str, str | None],
    ) -> tuple[str, dict[str, Any]]:
        preview = await self._preview_mutation(principal, tool_name, args)
        args_sha256 = canonical_args_sha256(args)
        ctx["args_sha256"] = args_sha256
        mrtr_key = resolve_mrtr_secret(self._settings)

        has_req_state = "requestState" in params
        has_inputs = "inputResponses" in params
        if not has_req_state and not has_inputs:
            input_requests = build_confirmation_input_requests(
                tool_name=tool_name, project_slug=preview.project_slug, summary=preview.summary
            )
            if tool_name == "start_cohort_rollout" and client_supports_tasks(params):
                task = await self._store.create_task(
                    project_id=preview.project_id,
                    owner_token_id=principal.token_id,
                    owner_subject=principal.subject,
                    tool_name=tool_name,
                    status="input_required",
                    status_message=preview.summary,
                    args_json=args,
                    args_sha256=args_sha256,
                    request_state=None,
                    input_requests=input_requests,
                    rollout_ref=None,
                    poll_interval_ms=2000,
                    expires_at=now_utc() + dt.timedelta(seconds=self._settings.mcp_task_ttl_s),
                )
                request_state, _, _ = mint_request_state(
                    key=mrtr_key,
                    token_id=principal.token_id,
                    project_id=preview.project_id,
                    tool_name=tool_name,
                    args_sha256=args_sha256,
                    ttl_s=self._settings.mcp_mrtr_ttl_s,
                    flow="task",
                    task_id=task.task_id,
                )
                bound = await self._store.update_task(
                    task.task_id,
                    status="input_required",
                    status_message=preview.summary,
                    request_state=request_state,
                    expected_statuses=("input_required",),
                )
                if bound is not None:
                    task = bound
                ctx["task_id"] = str(task.task_id)
                return "task_created", {
                    "resultType": "task",
                    "task": _task_wire_dict(task),
                    "requestState": request_state,
                    "inputRequests": input_requests,
                }
            request_state, _, _ = mint_request_state(
                key=mrtr_key,
                token_id=principal.token_id,
                project_id=preview.project_id,
                tool_name=tool_name,
                args_sha256=args_sha256,
                ttl_s=self._settings.mcp_mrtr_ttl_s,
                flow="direct",
            )
            return "input_required", {
                "resultType": "input_required",
                "requestState": request_state,
                "inputRequests": input_requests,
            }

        if not has_req_state or not has_inputs:
            raise JsonRpcError(
                ERR_INVALID_PARAMS,
                "both requestState and inputResponses are required to resume a mutation",
            )
        decision = await self._verify_and_consume_mrtr(
            principal=principal,
            mrtr_key=mrtr_key,
            request_state=params.get("requestState"),
            input_responses=params.get("inputResponses"),
            project_id=preview.project_id,
            tool_name=tool_name,
            args_sha256=args_sha256,
        )
        if decision in ("decline", "cancel"):
            return "declined", _tool_complete_result(
                {"status": "declined" if decision == "decline" else "cancelled", "mutated": False}
            )

        res = await self._execute_mutation(principal, tool_name, args)
        if tool_name == "start_cohort_rollout" and client_supports_tasks(params):
            task = await self._store.create_task(
                project_id=preview.project_id,
                owner_token_id=principal.token_id,
                owner_subject=principal.subject,
                tool_name=tool_name,
                status="working",
                status_message=f"rollout {args['version']} started on {args['project']}",
                args_json=args,
                args_sha256=args_sha256,
                request_state=None,
                input_requests=None,
                rollout_ref=res.get("rollout_id"),
                poll_interval_ms=2000,
                expires_at=now_utc() + dt.timedelta(seconds=self._settings.mcp_task_ttl_s),
            )
            ctx["task_id"] = str(task.task_id)
            return "task_created", {"resultType": "task", "task": _task_wire_dict(task)}
        return "ok", _tool_complete_result(res)

    async def _handle_task_method(
        self,
        principal: McpPrincipal,
        method: str,
        params: Mapping[str, Any],
        ctx: dict[str, str | None],
    ) -> tuple[str, dict[str, Any]]:
        if not client_supports_tasks(params):
            raise JsonRpcError(
                ERR_TASK_CAPABILITY_REQUIRED,
                "io.modelcontextprotocol/tasks capability must be declared in params._meta",
            )
        raw_task_id = params.get("taskId")
        if not isinstance(raw_task_id, str) or not raw_task_id:
            raise JsonRpcError(ERR_INVALID_PARAMS, "taskId must be a non-empty string")
        try:
            task_uuid = uuid.UUID(raw_task_id)
        except ValueError:
            raise JsonRpcError(ERR_RESOURCE_NOT_FOUND, "resource not found") from None

        ctx["task_id"] = str(task_uuid)
        ctx["name"] = str(task_uuid)
        task = await self._store.get_task(task_uuid)
        if task is None:
            raise JsonRpcError(ERR_RESOURCE_NOT_FOUND, "resource not found")

        is_read = method == "tasks/get"
        proj = await self._backend.authorize_project_id(
            principal,
            task.project_id,
            min_role="viewer" if is_read else "operator",
            required_scope="read" if is_read else "deploy",
        )
        ctx["project"] = proj.slug
        ctx["args_sha256"] = task.args_sha256

        if method == "tasks/get":
            return "ok", await self._tasks_get(principal, task)
        if method == "tasks/update":
            return await self._tasks_update(principal, task, params)
        return "ok", await self._tasks_cancel(principal, task)

    async def _tasks_get(self, principal: McpPrincipal, task: McpTaskRecord) -> dict[str, Any]:
        current = task
        if (
            current.status == "working"
            and current.tool_name == "start_cohort_rollout"
            and (current.rollout_ref is not None or current.result_json is not None)
        ):
            gid_raw = current.args_json.get("group_id")
            gid = uuid.UUID(gid_raw) if isinstance(gid_raw, str) and gid_raw else None
            poll = await self._backend.get_rollout_status(
                principal,
                project_id=current.project_id,
                rollout_ref=current.rollout_ref,
                version=str(current.args_json["version"]),
                target_filter=str(current.args_json.get("target_filter", "all")),
                group_id=gid,
            )
            if poll.status != "working":
                updated = await self._store.update_task(
                    current.task_id,
                    status=poll.status,
                    status_message=poll.status_message,
                    result_json=poll.result,
                    error_json=poll.error,
                    expected_statuses=("working",),
                )
                if updated is not None:
                    current = updated
        out = _task_wire_dict(current)
        if (
            current.status == "input_required"
            and current.input_requests is not None
            and current.owner_token_id == principal.token_id
        ):
            out["inputRequests"] = current.input_requests
            if current.request_state is not None:
                out["requestState"] = current.request_state
        elif current.status == "completed" and current.result_json is not None:
            out["result"] = _tool_complete_result(current.result_json)
        elif current.status == "failed" and current.error_json is not None:
            out["error"] = current.error_json
        return out

    async def _tasks_update(
        self, principal: McpPrincipal, task: McpTaskRecord, params: Mapping[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        if task.owner_token_id != principal.token_id:
            raise JsonRpcError(ERR_FORBIDDEN, "only the task creator token may update this task")
        if task.status != "input_required":
            raise JsonRpcError(
                ERR_INVALID_PARAMS, f"task is in status {task.status!r}, not input_required"
            )

        mrtr_key = resolve_mrtr_secret(self._settings)
        provided_state = params.get("requestState")
        if (
            task.request_state is None
            or not isinstance(provided_state, str)
            or not hmac.compare_digest(provided_state, task.request_state)
        ):
            raise JsonRpcError(
                ERR_INVALID_PARAMS, "requestState mismatch", data={"reason": "mismatch"}
            )
        decision = await self._verify_and_consume_mrtr(
            principal=principal,
            mrtr_key=mrtr_key,
            request_state=provided_state,
            input_responses=params.get("inputResponses"),
            project_id=task.project_id,
            tool_name=task.tool_name,
            args_sha256=task.args_sha256,
            flow="task",
            task_id=task.task_id,
        )
        if decision in ("decline", "cancel"):
            cancelled = await self._store.update_task(
                task.task_id,
                status="cancelled",
                status_message=(
                    "declined by operator" if decision == "decline" else "cancelled by operator"
                ),
                request_state=None,
                input_requests=None,
                expected_statuses=("input_required",),
            )
            if cancelled is None:
                raise JsonRpcError(ERR_INVALID_PARAMS, "task state changed concurrently")
            return "declined", _task_wire_dict(cancelled)

        working = await self._store.update_task(
            task.task_id,
            status="working",
            status_message=f"executing {task.tool_name}",
            request_state=None,
            input_requests=None,
            expected_statuses=("input_required",),
        )
        if working is None:
            raise JsonRpcError(ERR_INVALID_PARAMS, "task state changed concurrently")
        try:
            res = await self._execute_mutation(principal, task.tool_name, task.args_json)
        except Exception as exc:
            rpc_err = _translate_error(exc)
            if rpc_err.code == ERR_INTERNAL_ERROR:
                logging.getLogger(__name__).exception(
                    "unexpected MCP task execution failure for %s", task.task_id
                )
            failed = await self._store.update_task(
                task.task_id,
                status="failed",
                status_message=rpc_err.message,
                error_json={"code": rpc_err.code, "message": rpc_err.message},
                expected_statuses=("working",),
            )
            return "error", _task_wire_dict(failed or working)

        deployed_list = res.get("deployed")
        no_devices_staged = (
            isinstance(deployed_list, list)
            and len(deployed_list) == 0
            and res.get("rollout_id") is None
        )
        next_status = "completed" if no_devices_staged else "working"
        next_msg = (
            f"rollout {task.args_json.get('version')} deployed 0 board(s) (see skipped)"
            if no_devices_staged
            else f"rollout {task.args_json.get('version')} started"
        )
        updated = await self._store.update_task(
            task.task_id,
            status=next_status,
            status_message=next_msg,
            rollout_ref=res.get("rollout_id"),
            result_json=res,
            expected_statuses=("working",),
        )
        if updated is None:
            latest = await self._store.get_task(task.task_id)
            if (
                latest is not None
                and latest.status == "cancelled"
                and task.tool_name == "start_cohort_rollout"
                and not no_devices_staged
            ):
                gid_raw = task.args_json.get("group_id")
                gid = uuid.UUID(gid_raw) if isinstance(gid_raw, str) and gid_raw else None
                await self._backend.cancel_cohort_rollout(
                    principal,
                    project_slug=str(task.args_json["project"]),
                    version=str(task.args_json["version"]),
                    target_filter=str(task.args_json.get("target_filter", "all")),
                    group_id=gid,
                )
            return "ok", _task_wire_dict(latest or working)
        return "ok", _task_wire_dict(updated)

    async def _tasks_cancel(self, principal: McpPrincipal, task: McpTaskRecord) -> dict[str, Any]:
        if task.owner_token_id != principal.token_id:
            raise JsonRpcError(ERR_FORBIDDEN, "only the task creator token may cancel this task")
        if task.status in ("completed", "failed", "cancelled"):
            return {}
        claimed = await self._store.update_task(
            task.task_id,
            status="cancelled",
            status_message="cancelled by operator",
            request_state=None,
            input_requests=None,
            expected_statuses=("working", "input_required"),
        )
        if claimed is None:
            return {}
        if task.status == "input_required" and task.request_state is not None:
            try:
                mrtr_key = resolve_mrtr_secret(self._settings)
                verified = verify_request_state(
                    key=mrtr_key,
                    request_state=task.request_state,
                    token_id=task.owner_token_id,
                    project_id=task.project_id,
                    tool_name=task.tool_name,
                    args_sha256=task.args_sha256,
                    flow="task",
                    task_id=task.task_id,
                )
                await self._store.consume_nonce(
                    jti=verified.jti,
                    token_id=task.owner_token_id,
                    project_id=task.project_id,
                    tool_name=task.tool_name,
                    args_sha256=task.args_sha256,
                    expires_at=verified.expires_at,
                )
            except (MrtrNotConfiguredError, MrtrVerificationError):
                pass
        if (
            task.status == "working"
            and task.tool_name == "start_cohort_rollout"
            and (task.rollout_ref is not None or task.result_json is not None)
        ):
            gid_raw = task.args_json.get("group_id")
            gid = uuid.UUID(gid_raw) if isinstance(gid_raw, str) and gid_raw else None
            await self._backend.cancel_cohort_rollout(
                principal,
                project_slug=str(task.args_json["project"]),
                version=str(task.args_json["version"]),
                target_filter=str(task.args_json.get("target_filter", "all")),
                group_id=gid,
            )
        return {}
