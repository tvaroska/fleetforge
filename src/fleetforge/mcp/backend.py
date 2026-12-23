"""PostgreSQL + Fleetforge Core Adapter implementing `FleetMcpBackend` (`P-2`)."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fleetforge.broker import CommandPublisher, CommandPublishError, new_command_id, verb_payload
from fleetforge.clock import now_utc
from fleetforge.config import Settings
from fleetforge.db.models import (
    AdminToken,
    CommandType,
    DeployState,
    Device,
    Project,
    ProjectMember,
    ProjectRole,
    ProjectRollout,
    User,
)
from fleetforge.deploy_kpis import deploy_kpis
from fleetforge.deploy_precheck import apply_refusals, refusals, warnings
from fleetforge.deploy_urls import ArtifactUrlNotConfiguredError
from fleetforge.deploys import DeploySender, latest_deploys
from fleetforge.device_commands import mark_publish_failed, record_sent
from fleetforge.device_logs import read_tail
from fleetforge.faults import fault_counts
from fleetforge.mcp.protocol import (
    DEFAULT_CRASH_RING_LIMIT,
    READ_SCOPES,
    ROLE_RANK,
    AuthorizedProject,
    McpConflictError,
    McpNotFoundError,
    McpPermissionError,
    McpPrincipal,
    McpUnavailableError,
    McpValidationError,
    MutationPreview,
    RolloutPollOutcome,
    evaluate_rollout_poll,
    format_device_health,
    format_project_kpis,
    format_project_status,
)
from fleetforge.partition_profiles import load_layout_catalog
from fleetforge.presence import is_online
from fleetforge.rollout import close_matching_rollouts, deploy_version_to_project_devices
from fleetforge.rollout_helpers import resolve_artifact_for_target
from fleetforge.rollout_types import RolloutBrokerError, RolloutValidationError
from fleetforge.telemetry_store import latest_metrics

_PRE_APPLY_CANCEL_STATES = frozenset(
    {
        DeployState.REQUESTED.value,
        DeployState.STAGING.value,
        DeployState.DOWNLOADING.value,
        DeployState.VERIFYING.value,
        DeployState.STAGED.value,
        DeployState.AWAITING_SAFE_WINDOW.value,
    }
)


def _enforce_scope(principal: McpPrincipal, required_scope: str) -> None:
    if "admin" in principal.scopes:
        return
    if required_scope == "read" and (READ_SCOPES & set(principal.scopes)):
        return
    if required_scope != "read" and required_scope in principal.scopes:
        return
    raise McpPermissionError("insufficient permissions")


async def _check_access(
    session: AsyncSession,
    principal: McpPrincipal,
    target_project_id: uuid.UUID,
    *,
    min_role: str,
    required_scope: str,
) -> None:
    if principal.project_id is not None and principal.project_id != target_project_id:
        raise McpNotFoundError("resource not found")
    member: ProjectMember | None = None
    if not principal.is_superadmin and principal.user_id is not None:
        user = await session.get(User, principal.user_id)
        if user is None or user.disabled_at is not None:
            raise McpNotFoundError("resource not found")
        if not user.is_superadmin:
            member = await session.get(ProjectMember, (target_project_id, principal.user_id))
            if member is None:
                raise McpNotFoundError("resource not found")
    _enforce_scope(principal, required_scope)
    if member is not None and ROLE_RANK.get(member.role, 0) < ROLE_RANK[min_role]:
        raise McpPermissionError("insufficient permissions")


async def _resolve_project(
    session: AsyncSession, principal: McpPrincipal, slug: str, *, min_role: str, required_scope: str
) -> Project:
    proj = await session.scalar(select(Project).where(Project.slug == slug))
    if proj is None:
        raise McpNotFoundError("resource not found")
    await _check_access(
        session, principal, proj.id, min_role=min_role, required_scope=required_scope
    )
    return proj


async def _resolve_device(
    session: AsyncSession, *, project_id: uuid.UUID, device_id: str
) -> Device:
    device = await session.get(Device, device_id)
    if device is None or device.decommissioned_at is not None or device.project_id != project_id:
        raise McpNotFoundError("resource not found")
    return device


async def _sender_for(session: AsyncSession, principal: McpPrincipal) -> DeploySender:
    token = await session.get(AdminToken, principal.token_id)
    return DeploySender(
        subject=principal.subject,
        token_id=str(principal.token_id),
        credential=token.name if token is not None else None,
    )


def _cohort_stmt(project_id: uuid.UUID, *, target_filter: str, group_id: uuid.UUID | None) -> Any:
    stmt = (
        select(Device)
        .where(Device.project_id == project_id, Device.decommissioned_at.is_(None))
        .order_by(Device.device_id)
    )
    if group_id is not None:
        stmt = stmt.where(Device.group_id == group_id)
    return stmt.where(Device.is_dev.is_(True)) if target_filter == "dev" else stmt


class PostgresFleetMcpBackend:
    """PostgreSQL + Fleetforge domain Adapter for `FleetMcpBackend`."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        settings: Settings,
        publisher: CommandPublisher,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._publisher = publisher

    async def authorize_project_id(
        self, principal: McpPrincipal, project_id: uuid.UUID, *, min_role: str, required_scope: str
    ) -> AuthorizedProject:
        async with self._sessionmaker() as session:
            proj = await session.get(Project, project_id)
            if proj is None:
                raise McpNotFoundError("resource not found")
            await _check_access(
                session, principal, proj.id, min_role=min_role, required_scope=required_scope
            )
            return AuthorizedProject(id=proj.id, slug=proj.slug, name=proj.name)

    async def list_visible_projects(self, principal: McpPrincipal) -> list[AuthorizedProject]:
        _enforce_scope(principal, "read")
        async with self._sessionmaker() as session:
            if principal.project_id is not None:
                if principal.user_id is not None and not principal.is_superadmin:
                    user = await session.get(User, principal.user_id)
                    if user is None or user.disabled_at is not None:
                        return []
                    if (
                        not user.is_superadmin
                        and await session.get(
                            ProjectMember, (principal.project_id, principal.user_id)
                        )
                        is None
                    ):
                        return []
                proj = await session.get(Project, principal.project_id)
                return (
                    [AuthorizedProject(id=proj.id, slug=proj.slug, name=proj.name)] if proj else []
                )
            if principal.is_superadmin or principal.user_id is None:
                rows = (await session.scalars(select(Project).order_by(Project.slug))).all()
                return [AuthorizedProject(id=p.id, slug=p.slug, name=p.name) for p in rows]
            user = await session.get(User, principal.user_id)
            if user is None or user.disabled_at is not None:
                return []
            stmt = (
                select(Project).order_by(Project.slug)
                if user.is_superadmin
                else select(Project)
                .join(ProjectMember, ProjectMember.project_id == Project.id)
                .where(ProjectMember.user_id == principal.user_id)
                .order_by(Project.slug)
            )
            return [
                AuthorizedProject(id=p.id, slug=p.slug, name=p.name)
                for p in (await session.scalars(stmt)).all()
            ]

    async def get_project_status(
        self, principal: McpPrincipal, project_slug: str
    ) -> dict[str, Any]:
        now = now_utc()
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.VIEWER.value,
                required_scope="read",
            )
            devices = list(
                (
                    await session.scalars(
                        select(Device)
                        .where(Device.project_id == proj.id, Device.decommissioned_at.is_(None))
                        .order_by(Device.device_id)
                        .limit(200)
                    )
                ).all()
            )
            deploys = (
                await latest_deploys(session, device_ids=[d.device_id for d in devices])
                if devices
                else {}
            )
            open_rollouts = list(
                (
                    await session.scalars(
                        select(ProjectRollout)
                        .where(
                            ProjectRollout.project_id == proj.id, ProjectRollout.status == "open"
                        )
                        .order_by(ProjectRollout.created_at.desc())
                    )
                ).all()
            )
        online_flags = {
            d.device_id: is_online(d, now=now, tolerance=self._settings.presence_tolerance)
            for d in devices
        }
        return format_project_status(proj, devices, online_flags, deploys, open_rollouts)

    async def get_project_kpis(self, principal: McpPrincipal, project_slug: str) -> dict[str, Any]:
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.VIEWER.value,
                required_scope="read",
            )
            kpis = await deploy_kpis(session, project_id=proj.id)
        return format_project_kpis(proj.slug, kpis)

    async def get_device_health(
        self, principal: McpPrincipal, project_slug: str, device_id: str
    ) -> dict[str, Any]:
        now = now_utc()
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.VIEWER.value,
                required_scope="read",
            )
            dev = await _resolve_device(session, project_id=proj.id, device_id=device_id)
            deploys = await latest_deploys(session, device_ids=[dev.device_id])
            faults = await fault_counts(
                session,
                device_ids=[dev.device_id],
                since=now - dt.timedelta(seconds=self._settings.fault_window_s),
            )
            metrics = await latest_metrics(session, device_ids=[dev.device_id], now=now)
        return format_device_health(
            proj.slug,
            dev,
            online=is_online(dev, now=now, tolerance=self._settings.presence_tolerance),
            faults=faults.get(dev.device_id, {}),
            metrics=metrics.get(dev.device_id, []),
            deploy_snap=deploys.get(dev.device_id),
        )

    async def get_device_crash_ring(
        self,
        principal: McpPrincipal,
        project_slug: str,
        device_id: str,
        *,
        limit: int = DEFAULT_CRASH_RING_LIMIT,
    ) -> dict[str, Any]:
        bounded = min(max(1, limit), DEFAULT_CRASH_RING_LIMIT)
        now = now_utc()
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.VIEWER.value,
                required_scope="read",
            )
            dev = await _resolve_device(session, project_id=proj.id, device_id=device_id)
            tail = await read_tail(
                session, device_id=dev.device_id, now=now, limit=min(bounded * 4, 400)
            )
            faults = await fault_counts(
                session,
                device_ids=[dev.device_id],
                since=now - dt.timedelta(seconds=self._settings.fault_window_s),
            )
        selected = [
            {
                "id": ln.id,
                "logged_at": ln.logged_at.isoformat(),
                "level": ln.level,
                "text": ln.text,
                "dropped": ln.dropped,
            }
            for ln in tail
            if (ln.text is not None and "[prev-boot]" in ln.text) or ln.level in ("E", "W")
        ][:bounded]
        return {
            "project": proj.slug,
            "device_id": dev.device_id,
            "last_reset_reason": dev.last_reset_reason,
            "boot_ok": dev.boot_ok,
            "safe_mode": bool(dev.safe_mode),
            "fault_resets": faults.get(dev.device_id, {}),
            "lines": selected,
        }

    async def run_deploy_precheck(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        version: str,
        apply: str = "auto",
        override: Sequence[str] = (),
    ) -> dict[str, Any]:
        _ = override
        now = now_utc()
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.VIEWER.value,
                required_scope="read",
            )
            dev = await _resolve_device(session, project_id=proj.id, device_id=device_id)
            artifact = await resolve_artifact_for_target(
                session,
                project_id=proj.id,
                target=dev.platform_type,
                version=version,
                settings=self._settings,
            )
            catalog = await load_layout_catalog(session)
        online = is_online(dev, now=now, tolerance=self._settings.presence_tolerance)
        found = [
            *refusals(dev, artifact, version=version, catalog=catalog),
            *apply_refusals(dev, apply),
        ]
        warned = warnings(dev, online=online, artifact=artifact)
        return {
            "project": proj.slug,
            "device_id": dev.device_id,
            "target": dev.platform_type,
            "version": version,
            "from_version": dev.fw_version,
            "sha256": artifact.sha256 if artifact else None,
            "size_bytes": artifact.size_bytes if artifact else None,
            "device_online": online,
            "deployable": not found,
            "refusals": [
                {"code": f.code, "message": f.message, "needs_override": f.needs_override}
                for f in found
            ],
            "warnings": [
                {"code": f.code, "message": f.message, "needs_override": f.needs_override}
                for f in warned
            ],
        }

    async def _preview_cohort(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> tuple[Project, int]:
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.OPERATOR.value,
                required_scope="deploy",
            )
            devices = list(
                (
                    await session.scalars(
                        _cohort_stmt(proj.id, target_filter=target_filter, group_id=group_id)
                    )
                ).all()
            )
        return proj, len(devices)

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
    ) -> MutationPreview:
        proj, count = await self._preview_cohort(
            principal, project_slug=project_slug, target_filter=target_filter, group_id=group_id
        )
        scope_desc = f"group {group_id}" if group_id else f"filter={target_filter}"
        ov_note = f", override={list(override)}" if override else ""
        return MutationPreview(
            project_id=proj.id,
            project_slug=proj.slug,
            summary=(
                f"Stage firmware {version} across project {proj.slug} ({scope_desc}, "
                f"{count} board(s), canary={canary}, max_parallel={max_parallel}, apply={apply}{ov_note})."
            ),
            target=str(group_id) if group_id else target_filter,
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
        override: Sequence[str],
    ) -> dict[str, Any]:
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.OPERATOR.value,
                required_scope="deploy",
            )
            try:
                deployed, skipped = await deploy_version_to_project_devices(
                    session,
                    project_id=proj.id,
                    version=version,
                    target_filter=target_filter,
                    apply=apply,
                    override=override,
                    admin=principal,
                    settings=self._settings,
                    publisher=self._publisher,
                    group_id=group_id,
                    best_effort_broker=False,
                    canary=canary,
                    max_parallel=max_parallel,
                )
            except RolloutValidationError as exc:
                raise McpValidationError(str(exc)) from exc
            except (RolloutBrokerError, ArtifactUrlNotConfiguredError) as exc:
                raise McpUnavailableError(str(exc)) from exc
            group_cond = (
                ProjectRollout.group_id.is_(None)
                if group_id is None
                else ProjectRollout.group_id == group_id
            )
            rollout_row = await session.scalar(
                select(ProjectRollout)
                .where(
                    ProjectRollout.project_id == proj.id,
                    ProjectRollout.version == version,
                    ProjectRollout.target_filter == target_filter,
                    group_cond,
                    ProjectRollout.status == "open",
                )
                .order_by(ProjectRollout.created_at.desc())
                .limit(1)
            )
        return {
            "project": proj.slug,
            "version": version,
            "target_filter": target_filter,
            "rollout_id": str(rollout_row.id) if rollout_row is not None else None,
            "deployed": [d.model_dump(mode="json") for d in deployed],
            "skipped": skipped,
        }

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
        async with self._sessionmaker() as session:
            proj = await session.get(Project, project_id)
            if proj is None:
                raise McpNotFoundError("resource not found")
            await _check_access(
                session,
                principal,
                proj.id,
                min_role=ProjectRole.VIEWER.value,
                required_scope="read",
            )
            rollout_row: ProjectRollout | None = None
            if rollout_ref:
                try:
                    row = await session.get(ProjectRollout, uuid.UUID(rollout_ref))
                    if row is not None and row.project_id == proj.id:
                        rollout_row = row
                except ValueError:
                    rollout_row = None
            if rollout_row is None:
                group_cond = (
                    ProjectRollout.group_id.is_(None)
                    if group_id is None
                    else ProjectRollout.group_id == group_id
                )
                rollout_row = await session.scalar(
                    select(ProjectRollout)
                    .where(
                        ProjectRollout.project_id == proj.id,
                        ProjectRollout.version == version,
                        ProjectRollout.target_filter == target_filter,
                        group_cond,
                    )
                    .order_by(ProjectRollout.created_at.desc())
                    .limit(1)
                )
            devices = list(
                (
                    await session.scalars(
                        _cohort_stmt(proj.id, target_filter=target_filter, group_id=group_id)
                    )
                ).all()
            )
            snaps = (
                await latest_deploys(session, device_ids=[d.device_id for d in devices])
                if devices
                else {}
            )
        return evaluate_rollout_poll(
            proj_slug=proj.slug,
            version=version,
            rollout_row=rollout_row,
            rollout_ref=rollout_ref,
            devices=devices,
            snaps=snaps,
        )

    async def preview_cancel_cohort_rollout(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        version: str | None,
        target_filter: str,
        group_id: uuid.UUID | None,
    ) -> MutationPreview:
        proj, count = await self._preview_cohort(
            principal, project_slug=project_slug, target_filter=target_filter, group_id=group_id
        )
        return MutationPreview(
            project_id=proj.id,
            project_slug=proj.slug,
            summary=(
                f"Cancel pre-apply OTA deploys ({version or 'any in-flight version'}) across project "
                f"{proj.slug} (filter={target_filter}"
                f"{f', group={group_id}' if group_id else ''}, {count} candidate board(s))."
            ),
            target=str(group_id) if group_id else target_filter,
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
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.OPERATOR.value,
                required_scope="deploy",
            )
            devices = list(
                (
                    await session.scalars(
                        _cohort_stmt(proj.id, target_filter=target_filter, group_id=group_id)
                    )
                ).all()
            )
            if not devices:
                closed = await close_matching_rollouts(
                    session,
                    project_id=proj.id,
                    version=version,
                    target_filter=target_filter,
                    target_chip=None,
                    group_id=group_id,
                    status_value="cancelled",
                    reason=f"cancelled by {principal.subject} via MCP",
                )
                if closed:
                    await session.commit()
                return {"project": proj.slug, "cancelled": [], "skipped": {}}
            snapshots = await latest_deploys(session, device_ids=[d.device_id for d in devices])
            sent_by = await _sender_for(session, principal)
            now = now_utc()
            skipped: dict[str, str] = {}
            pending: list[tuple[Device, str, str, bool]] = []
            for dev in devices:
                snap = snapshots.get(dev.device_id)
                if snap is None or snap.is_terminal or snap.cmd_id is None:
                    skipped[dev.device_id] = "no in-flight transaction"
                elif version is not None and snap.artifact_version != version:
                    skipped[dev.device_id] = (
                        f"in-flight version is {snap.artifact_version}, not {version}"
                    )
                elif snap.state not in _PRE_APPLY_CANCEL_STATES:
                    skipped[dev.device_id] = (
                        f"transaction is at {snap.state}, past pre-apply cancel window"
                    )
                elif CommandType.CANCEL.value not in (dev.capabilities or ()):
                    skipped[dev.device_id] = "device does not announce cancel capability"
                else:
                    cid = new_command_id()
                    await record_sent(
                        session,
                        command_id=cid,
                        device_id=dev.device_id,
                        type=CommandType.CANCEL.value,
                        cmd_id=snap.cmd_id,
                        sent_by=sent_by,
                    )
                    pending.append(
                        (
                            dev,
                            cid,
                            snap.cmd_id,
                            is_online(dev, now=now, tolerance=self._settings.presence_tolerance),
                        )
                    )
            closed = await close_matching_rollouts(
                session,
                project_id=proj.id,
                version=version,
                target_filter=target_filter,
                target_chip=None,
                group_id=group_id,
                status_value="cancelled",
                reason=f"cancelled by {principal.subject} via MCP",
            )
            if not pending:
                if closed:
                    await session.commit()
                return {"project": proj.slug, "cancelled": [], "skipped": skipped}
            await session.commit()
            msgs = [
                (d.device_id, verb_payload(command_id=cid, type=CommandType.CANCEL, cmd_id=cmd_id))
                for d, cid, cmd_id, _ in pending
            ]
            try:
                await self._publisher.publish_many(msgs)
            except CommandPublishError as exc:
                for _, cid, _, _ in pending:
                    await mark_publish_failed(session, command_id=cid)
                await session.commit()
                raise McpUnavailableError("broker could not publish cohort cancel") from exc
        return {
            "project": proj.slug,
            "cancelled": [
                {
                    "command_id": cid,
                    "device_id": d.device_id,
                    "type": CommandType.CANCEL.value,
                    "cmd_id": cmd_id,
                    "device_online": onl,
                }
                for d, cid, cmd_id, onl in pending
            ],
            "skipped": skipped,
        }

    async def preview_device_command(
        self,
        principal: McpPrincipal,
        *,
        project_slug: str,
        device_id: str,
        command_type: Literal["rollback", "reboot"],
    ) -> MutationPreview:
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.OPERATOR.value,
                required_scope="deploy",
            )
            dev = await _resolve_device(session, project_id=proj.id, device_id=device_id)
            if command_type not in (dev.capabilities or ()):
                raise McpConflictError(
                    f"device {device_id} does not announce {command_type} capability"
                )
        return MutationPreview(
            project_id=proj.id,
            project_slug=proj.slug,
            summary=f"Send {command_type} command to device {device_id} in project {proj.slug}.",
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
        async with self._sessionmaker() as session:
            proj = await _resolve_project(
                session,
                principal,
                project_slug,
                min_role=ProjectRole.OPERATOR.value,
                required_scope="deploy",
            )
            dev = await _resolve_device(session, project_id=proj.id, device_id=device_id)
            if command_type not in (dev.capabilities or ()):
                raise McpConflictError(
                    f"device {device_id} does not announce {command_type} capability"
                )
            cid = new_command_id()
            verb = CommandType.ROLLBACK if command_type == "rollback" else CommandType.REBOOT
            payload = verb_payload(command_id=cid, type=verb, cmd_id=None)
            await record_sent(
                session,
                command_id=cid,
                device_id=dev.device_id,
                type=verb.value,
                cmd_id=None,
                sent_by=await _sender_for(session, principal),
            )
            await session.commit()
            try:
                await self._publisher.publish(dev.device_id, payload)
            except CommandPublishError as exc:
                await mark_publish_failed(session, command_id=cid)
                await session.commit()
                raise McpUnavailableError(
                    f"broker could not accept {command_type} command"
                ) from exc
            online = is_online(dev, now=now_utc(), tolerance=self._settings.presence_tolerance)
        return {
            "project": proj.slug,
            "device_id": dev.device_id,
            "command_id": cid,
            "type": verb.value,
            "device_online": online,
        }
