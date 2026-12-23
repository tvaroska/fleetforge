"""`McpStateStore` Port and PostgreSQL / in-memory Adapters (`P-2`)."""

from __future__ import annotations

import copy
import datetime as dt
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fleetforge.clock import now_utc
from fleetforge.db.models_mcp import McpMrtrNonce, McpTask

_UNSET = object()


@dataclass(frozen=True, slots=True)
class McpTaskRecord:
    """Persisted `SEP-2663` task record returned by `McpStateStore`."""

    task_id: uuid.UUID
    project_id: uuid.UUID
    owner_token_id: uuid.UUID
    owner_subject: str
    tool_name: str
    status: str
    status_message: str | None
    args_json: dict[str, Any]
    args_sha256: str
    request_state: str | None
    input_requests: dict[str, Any] | None
    result_json: dict[str, Any] | None
    error_json: dict[str, Any] | None
    rollout_ref: str | None
    poll_interval_ms: int
    created_at: dt.datetime
    updated_at: dt.datetime
    expires_at: dt.datetime


class McpStateStore(Protocol):
    """Persistence Port for atomic MRTR nonce consumption and `SEP-2663` async tasks."""

    async def consume_nonce(
        self,
        *,
        jti: str,
        token_id: uuid.UUID,
        project_id: uuid.UUID,
        tool_name: str,
        args_sha256: str,
        expires_at: dt.datetime,
    ) -> bool: ...

    async def create_task(
        self,
        *,
        project_id: uuid.UUID,
        owner_token_id: uuid.UUID,
        owner_subject: str,
        tool_name: str,
        status: str,
        status_message: str | None,
        args_json: dict[str, Any],
        args_sha256: str,
        request_state: str | None,
        input_requests: dict[str, Any] | None,
        rollout_ref: str | None,
        poll_interval_ms: int,
        expires_at: dt.datetime,
    ) -> McpTaskRecord: ...

    async def get_task(
        self,
        task_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
    ) -> McpTaskRecord | None: ...

    async def update_task(
        self,
        task_id: uuid.UUID,
        *,
        status: str,
        status_message: str | None = None,
        request_state: str | object | None = _UNSET,
        input_requests: dict[str, Any] | object | None = _UNSET,
        result_json: dict[str, Any] | object | None = _UNSET,
        error_json: dict[str, Any] | object | None = _UNSET,
        rollout_ref: str | object | None = _UNSET,
        expected_statuses: Collection[str] | None = None,
    ) -> McpTaskRecord | None: ...


def _record_from_row(row: McpTask) -> McpTaskRecord:
    return McpTaskRecord(
        task_id=row.task_id,
        project_id=row.project_id,
        owner_token_id=row.owner_token_id,
        owner_subject=row.owner_subject,
        tool_name=row.tool_name,
        status=row.status,
        status_message=row.status_message,
        args_json=copy.deepcopy(row.args_json),
        args_sha256=row.args_sha256,
        request_state=row.request_state,
        input_requests=copy.deepcopy(row.input_requests)
        if row.input_requests is not None
        else None,
        result_json=copy.deepcopy(row.result_json) if row.result_json is not None else None,
        error_json=copy.deepcopy(row.error_json) if row.error_json is not None else None,
        rollout_ref=row.rollout_ref,
        poll_interval_ms=int(row.poll_interval_ms),
        created_at=row.created_at,
        updated_at=row.updated_at,
        expires_at=row.expires_at,
    )


class PostgresMcpStateStore:
    """PostgreSQL Adapter for atomic MRTR nonces and `SEP-2663` task rows."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def consume_nonce(
        self,
        *,
        jti: str,
        token_id: uuid.UUID,
        project_id: uuid.UUID,
        tool_name: str,
        args_sha256: str,
        expires_at: dt.datetime,
    ) -> bool:
        now = now_utc()
        stmt = (
            pg_insert(McpMrtrNonce)
            .values(
                jti=jti,
                token_id=token_id,
                project_id=project_id,
                tool_name=tool_name,
                args_sha256=args_sha256,
                consumed_at=now,
                expires_at=expires_at,
            )
            .on_conflict_do_nothing(index_elements=[McpMrtrNonce.jti])
            .returning(McpMrtrNonce.jti)
        )
        async with self._sessionmaker() as session:
            inserted = await session.scalar(stmt)
            await session.commit()
            return inserted is not None

    async def create_task(
        self,
        *,
        project_id: uuid.UUID,
        owner_token_id: uuid.UUID,
        owner_subject: str,
        tool_name: str,
        status: str,
        status_message: str | None,
        args_json: dict[str, Any],
        args_sha256: str,
        request_state: str | None,
        input_requests: dict[str, Any] | None,
        rollout_ref: str | None,
        poll_interval_ms: int,
        expires_at: dt.datetime,
    ) -> McpTaskRecord:
        now = now_utc()
        row = McpTask(
            project_id=project_id,
            owner_token_id=owner_token_id,
            owner_subject=owner_subject,
            tool_name=tool_name,
            status=status,
            status_message=status_message,
            args_json=copy.deepcopy(args_json),
            args_sha256=args_sha256,
            request_state=request_state,
            input_requests=copy.deepcopy(input_requests) if input_requests is not None else None,
            rollout_ref=rollout_ref,
            poll_interval_ms=poll_interval_ms,
            created_at=now,
            updated_at=now,
            expires_at=expires_at,
        )
        async with self._sessionmaker() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _record_from_row(row)

    async def get_task(
        self,
        task_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
    ) -> McpTaskRecord | None:
        now = now_utc()
        stmt = select(McpTask).where(McpTask.task_id == task_id, McpTask.expires_at > now)
        if project_id is not None:
            stmt = stmt.where(McpTask.project_id == project_id)
        async with self._sessionmaker() as session:
            row = await session.scalar(stmt)
            return _record_from_row(row) if row is not None else None

    async def update_task(
        self,
        task_id: uuid.UUID,
        *,
        status: str,
        status_message: str | None = None,
        request_state: str | object | None = _UNSET,
        input_requests: dict[str, Any] | object | None = _UNSET,
        result_json: dict[str, Any] | object | None = _UNSET,
        error_json: dict[str, Any] | object | None = _UNSET,
        rollout_ref: str | object | None = _UNSET,
        expected_statuses: Collection[str] | None = None,
    ) -> McpTaskRecord | None:
        now = now_utc()
        values: dict[str, Any] = {
            "status": status,
            "status_message": status_message,
            "updated_at": now,
        }
        if request_state is not _UNSET:
            values["request_state"] = request_state
        if input_requests is not _UNSET:
            values["input_requests"] = (
                copy.deepcopy(input_requests) if isinstance(input_requests, dict) else None
            )
        if result_json is not _UNSET:
            values["result_json"] = (
                copy.deepcopy(result_json) if isinstance(result_json, dict) else None
            )
        if error_json is not _UNSET:
            values["error_json"] = (
                copy.deepcopy(error_json) if isinstance(error_json, dict) else None
            )
        if rollout_ref is not _UNSET:
            values["rollout_ref"] = rollout_ref

        stmt = update(McpTask).where(McpTask.task_id == task_id, McpTask.expires_at > now)
        if expected_statuses is not None:
            stmt = stmt.where(McpTask.status.in_(list(expected_statuses)))
        stmt = stmt.values(**values).returning(McpTask)

        async with self._sessionmaker() as session:
            row = await session.scalar(stmt)
            await session.commit()
            return _record_from_row(row) if row is not None else None


class MemoryMcpStateStore:
    """In-memory `McpStateStore` Adapter for unit and port-conformance tests."""

    def __init__(self) -> None:
        self._nonces: dict[str, dt.datetime] = {}
        self._tasks: dict[uuid.UUID, McpTaskRecord] = {}

    async def consume_nonce(
        self,
        *,
        jti: str,
        token_id: uuid.UUID,
        project_id: uuid.UUID,
        tool_name: str,
        args_sha256: str,
        expires_at: dt.datetime,
    ) -> bool:
        _ = (token_id, project_id, tool_name, args_sha256)
        if jti in self._nonces:
            return False
        self._nonces[jti] = expires_at
        return True

    async def create_task(
        self,
        *,
        project_id: uuid.UUID,
        owner_token_id: uuid.UUID,
        owner_subject: str,
        tool_name: str,
        status: str,
        status_message: str | None,
        args_json: dict[str, Any],
        args_sha256: str,
        request_state: str | None,
        input_requests: dict[str, Any] | None,
        rollout_ref: str | None,
        poll_interval_ms: int,
        expires_at: dt.datetime,
    ) -> McpTaskRecord:
        now = now_utc()
        task = McpTaskRecord(
            task_id=uuid.uuid4(),
            project_id=project_id,
            owner_token_id=owner_token_id,
            owner_subject=owner_subject,
            tool_name=tool_name,
            status=status,
            status_message=status_message,
            args_json=copy.deepcopy(args_json),
            args_sha256=args_sha256,
            request_state=request_state,
            input_requests=copy.deepcopy(input_requests) if input_requests is not None else None,
            result_json=None,
            error_json=None,
            rollout_ref=rollout_ref,
            poll_interval_ms=poll_interval_ms,
            created_at=now,
            updated_at=now,
            expires_at=expires_at,
        )
        self._tasks[task.task_id] = task
        return task

    async def get_task(
        self,
        task_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
    ) -> McpTaskRecord | None:
        task = self._tasks.get(task_id)
        if task is None or task.expires_at <= now_utc():
            return None
        if project_id is not None and task.project_id != project_id:
            return None
        return task

    async def update_task(
        self,
        task_id: uuid.UUID,
        *,
        status: str,
        status_message: str | None = None,
        request_state: str | object | None = _UNSET,
        input_requests: dict[str, Any] | object | None = _UNSET,
        result_json: dict[str, Any] | object | None = _UNSET,
        error_json: dict[str, Any] | object | None = _UNSET,
        rollout_ref: str | object | None = _UNSET,
        expected_statuses: Collection[str] | None = None,
    ) -> McpTaskRecord | None:
        current = self._tasks.get(task_id)
        if current is None or current.expires_at <= now_utc():
            return None
        if expected_statuses is not None and current.status not in expected_statuses:
            return None
        updated = McpTaskRecord(
            task_id=current.task_id,
            project_id=current.project_id,
            owner_token_id=current.owner_token_id,
            owner_subject=current.owner_subject,
            tool_name=current.tool_name,
            status=status,
            status_message=status_message,
            args_json=current.args_json,
            args_sha256=current.args_sha256,
            request_state=(
                current.request_state
                if request_state is _UNSET
                else (request_state if isinstance(request_state, str) else None)
            ),
            input_requests=(
                current.input_requests
                if input_requests is _UNSET
                else (copy.deepcopy(input_requests) if isinstance(input_requests, dict) else None)
            ),
            result_json=(
                current.result_json
                if result_json is _UNSET
                else (copy.deepcopy(result_json) if isinstance(result_json, dict) else None)
            ),
            error_json=(
                current.error_json
                if error_json is _UNSET
                else (copy.deepcopy(error_json) if isinstance(error_json, dict) else None)
            ),
            rollout_ref=(
                current.rollout_ref
                if rollout_ref is _UNSET
                else (rollout_ref if isinstance(rollout_ref, str) else None)
            ),
            poll_interval_ms=current.poll_interval_ms,
            created_at=current.created_at,
            updated_at=now_utc(),
            expires_at=current.expires_at,
        )
        self._tasks[task_id] = updated
        return updated
