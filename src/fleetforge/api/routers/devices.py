"""`GET /v1/devices` — the fleet read model — and `PATCH /v1/devices/{device_id}`.

Presence (`online`) is computed here on read via `fleetforge.presence.is_online` with
`settings.presence_tolerance`, using a single `now` across the entire response.
`arrivals`, `deploy`, and `last_command` ride on the same envelope so the dashboard's
SSE hint -> re-read cycle refreshes fleet state in one request.
"""

import datetime as dt
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fleetforge.api.deps import (
    AdminDep,
    AuthContext,
    BrokerDep,
    CommandPublisherDep,
    SessionMakerDep,
    SettingsDep,
    bearer_scheme,
    check_project_access,
    cookie_scheme,
    resolve_project_for_request,
)
from fleetforge.api.router_helpers import (
    command_summary as command_summary,
)
from fleetforge.api.router_helpers import (
    replay_dock_bundle,
)
from fleetforge.api.schemas import (
    PROJECT_SLUG_PATTERN,
    ArrivalSummary,
    CommandSummary,
    DeploySelfTest,
    DeploySender,
    DeployStep,
    DeploySummary,
    DeviceList,
    DeviceLogLine,
    DeviceLogTail,
    DeviceSummary,
    DeviceUpdate,
    DockSyncRequest,
    DockSyncResponse,
    FaultResets,
    HealthSnapshot,
    MetricValue,
    TelemetryPoint,
    TelemetrySeries,
)
from fleetforge.broker import BrokerProvisioningError, CommandPublishError, cfg_payload
from fleetforge.clock import now_utc
from fleetforge.db.models import Device, DeviceGroup, Project, ProjectRole
from fleetforge.deploys import DeploySnapshot, latest_deploys
from fleetforge.device_certs import refresh_crl_best_effort, revoke_all_device_certificates
from fleetforge.device_commands import latest_commands
from fleetforge.device_logs import read_tail
from fleetforge.events import DeviceEvent, EventType, emit
from fleetforge.faults import fault_counts
from fleetforge.ingest.handlers import handle_up_message
from fleetforge.presence import is_online
from fleetforge.progress import has_already_arrived, latest_progress
from fleetforge.retention import LOG_MAX_LINES_PER_DEVICE
from fleetforge.surface_store import purge_device_surfaces
from fleetforge.swarm_gateway import detach_device_swarm_links, revoke_device_gateway_acls
from fleetforge.telemetry_store import TELEMETRY_NAME_RE, latest_metrics, read_series

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/devices",
    tags=["devices"],
    dependencies=[Depends(bearer_scheme), Depends(cookie_scheme)],
)

# Same cap and same reason as `routers/enrollment.py`: a guard against an unbounded
# response, not real paging, at a fleet size of ~25.
LIST_LIMIT = 200

# The sub-resources' page sizes (R4-be-1). A log tail can ask for everything a device
# keeps; a series for at most as many points.
LOG_TAIL_DEFAULT = 200
SERIES_DEFAULT = 500
SERIES_MAX = 5_000


@dataclass(slots=True)
class _HealthExtras:
    """What R4-be-1 adds to each row, read once for all the ids a response holds."""

    window_s: int
    faults: dict[str, dict[str, int]] = field(default_factory=dict)
    metrics: dict[str, list[MetricValue]] = field(default_factory=dict)

    def fault_resets(self, device_id: str) -> FaultResets:
        counts = self.faults.get(device_id, {})
        return FaultResets(
            window_s=self.window_s,
            panic=counts.get("panic", 0),
            task_wdt=counts.get("task_wdt", 0),
            brownout=counts.get("brownout", 0),
        )


async def _health_extras(
    session: AsyncSession, *, device_ids: Sequence[str], now: dt.datetime, window_s: int
) -> _HealthExtras:
    """Fault counts and latest metrics for exactly `device_ids` (the `latest_deploys` rule)."""
    ids = list(device_ids)
    counts = await fault_counts(session, device_ids=ids, since=now - dt.timedelta(seconds=window_s))
    snapshots = await latest_metrics(session, device_ids=ids, now=now)
    return _HealthExtras(
        window_s=window_s,
        faults=counts,
        metrics={
            device_id: [MetricValue(name=m.name, value=m.value, at=m.at) for m in metrics]
            for device_id, metrics in snapshots.items()
        },
    )


def _health_snapshot(row: Device) -> HealthSnapshot | None:
    """The stored heartbeat snapshot, or `None` when no live heartbeat ever arrived."""
    if row.health_at is None:
        return None
    return HealthSnapshot(
        at=row.health_at,
        uptime_s=row.uptime_s,
        rssi=row.rssi,
        free_heap=row.free_heap,
        min_free_heap=row.min_free_heap,
        largest_free_block=row.largest_free_block,
        boot_ok=row.boot_ok,
    )


def _deploy_summary(
    snapshot: DeploySnapshot | None, *, confirm_timeout_s: int
) -> DeploySummary | None:
    """A board's newest deploy state, or `None` when it has never been deployed to.

    A field-by-field copy rather than `model_validate`, the `DeviceSummary` rule: a
    column added to `deploy_events` must not leak into a response by default.
    """
    if snapshot is None:
        return None
    return DeploySummary(
        cmd_id=snapshot.cmd_id,
        state=snapshot.state,
        at=snapshot.at,
        is_terminal=snapshot.is_terminal,
        artifact_version=snapshot.artifact_version,
        from_version=snapshot.from_version,
        pct=snapshot.pct,
        detail=snapshot.detail,
        steps=[DeployStep(state=step.state, at=step.at) for step in snapshot.steps],
        confirm_timeout_s=confirm_timeout_s,
        sent_by=(
            DeploySender(subject=snapshot.sent_by.subject, credential=snapshot.sent_by.credential)
            if snapshot.sent_by is not None
            else None
        ),
        selftest=(
            DeploySelfTest(
                outcome=snapshot.selftest.outcome,
                reason=snapshot.selftest.reason,
                returned_to=snapshot.selftest.returned_to,
            )
            if snapshot.selftest is not None
            else None
        ),
    )


def _device_summary(
    row: Device,
    *,
    online: bool,
    deploy: DeploySummary | None,
    extras: _HealthExtras,
    last_command: CommandSummary | None = None,
) -> DeviceSummary:
    """One row as the fleet view sees it. Field by field, `from_attributes` stays off."""
    return DeviceSummary(
        device_id=row.device_id,
        name=row.name,
        group_id=row.group_id,
        platform_type=row.platform_type,
        fw_version=row.fw_version,
        agent_version=row.agent_version,
        link_type=row.link_type,
        ssid=row.ssid,
        known_networks=row.known_networks,
        power_class=row.power_class,
        expected_wake_interval_s=row.expected_wake_interval_s,
        parent_device_id=row.parent_device_id,
        partition_layout=row.partition_layout,
        ota_slot_size=row.ota_slot_size,
        flash_chip_size=row.flash_chip_size,
        partition_table_sha256=row.partition_table_sha256,
        rollback_capable=row.rollback_capable,
        capabilities=list(row.capabilities),
        last_seen=row.last_seen,
        enrolled_at=row.enrolled_at,
        broker_provisioned_at=row.broker_provisioned_at,
        online=online,
        last_reset_reason=row.last_reset_reason,
        fault_resets=extras.fault_resets(row.device_id),
        health=_health_snapshot(row),
        metrics=extras.metrics.get(row.device_id, []),
        last_command=last_command,
        is_dev=row.is_dev,
        stay_awake=row.stay_awake,
        secrets_rev=row.secrets_rev,
        sub_versions=row.sub_versions,
        safe_mode=bool(row.safe_mode),
        deploy=deploy,
    )


@router.get("", response_model=DeviceList, summary="Enrolled devices, with derived presence")
async def list_devices(
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
    project: Annotated[
        str | None,
        Query(pattern=PROJECT_SLUG_PATTERN, description="Project slug (defaults to token/default)"),
    ] = None,
    include_decommissioned: Annotated[
        bool,
        Query(description="Include soft-deleted (decommissioned) devices"),
    ] = False,
) -> DeviceList:
    """The fleet, newest enrollment first, with `online` derived per row."""
    now = now_utc()
    async with sessionmaker() as session:
        target_project = await resolve_project_for_request(
            session,
            admin,
            project_slug=project,
            min_role=ProjectRole.VIEWER,
            required_scope="read",
        )
        filters = [Device.project_id == target_project.id]
        if not include_decommissioned:
            filters.append(Device.decommissioned_at.is_(None))
        rows = (
            await session.scalars(
                select(Device)
                .where(*filters)
                .order_by(Device.enrolled_at.desc(), Device.device_id)
                .limit(LIST_LIMIT)
            )
        ).all()
        arrivals = await latest_progress(
            session,
            now=now,
            window_s=settings.progress_window_s,
            stall_s=settings.progress_stall_s,
            project_id=target_project.id,
        )
        # Handed the ids this response already read, so there is no second unbounded
        # scan and the deploy read inherits `LIST_LIMIT` for free.
        deploys = await latest_deploys(session, device_ids=[row.device_id for row in rows])
        # R5-be-2: the newest verb per board, bounded by the same ids.
        commands = await latest_commands(session, device_ids=[row.device_id for row in rows])
        extras = await _health_extras(
            session,
            device_ids=[row.device_id for row in rows],
            now=now,
            window_s=settings.fault_window_s,
        )

    online_now = {
        row.device_id
        for row in rows
        if row.decommissioned_at is None
        and is_online(row, now=now, tolerance=settings.presence_tolerance)
    }
    # The same rows the fleet list is built from — the arrivals filter needs their
    # `broker_provisioned_at` and `last_seen`, and re-querying for them would be a
    # second read of a list this endpoint already holds.
    by_device_id = {row.device_id: row for row in rows if row.decommissioned_at is None}

    return DeviceList(
        devices=[
            _device_summary(
                row,
                online=row.device_id in online_now,
                deploy=_deploy_summary(
                    deploys.get(row.device_id), confirm_timeout_s=settings.confirm_timeout_s
                ),
                extras=extras,
                last_command=command_summary(commands.get(row.device_id)),
            )
            for row in rows
        ],
        # A board still arriving is one that has reported a stage and has not made it
        # into the fleet yet. Not filtered by `decommissioned_at`: a retired board
        # being re-flashed reports stages again, and hiding that is the gap all over —
        # and since such a board is absent from `by_device_id`, `has_already_arrived`
        # returns False for it and that stays true.
        arrivals=[
            ArrivalSummary(
                device_id=arrival.device_id,
                stage=arrival.stage,
                detail=arrival.detail,
                at=arrival.at,
                stalled=arrival.stalled,
            )
            for arrival in arrivals
            if arrival.device_id not in online_now
            and not has_already_arrived(by_device_id.get(arrival.device_id), stage_at=arrival.at)
        ],
    )


async def _resolve_target_project_id(
    session: AsyncSession,
    device: Device,
    body: DeviceUpdate,
    admin: AuthContext,
) -> uuid.UUID:
    if body.project is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "project cannot be null")
    # Check source-project OWNER before looking up destination slug so an operator
    # cannot distinguish existing vs nonexistent destination slugs via 403 vs 404.
    await check_project_access(
        session,
        admin,
        device.project_id,
        min_role=ProjectRole.OWNER,
    )
    dest_project = await session.scalar(select(Project).where(Project.slug == body.project))
    if dest_project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no such project: {body.project}")
    await check_project_access(
        session,
        admin,
        dest_project.id,
        min_role=ProjectRole.OWNER,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, f"no such project: {body.project}"),
    )
    return dest_project.id


async def _validate_device_patch(
    session: AsyncSession,
    *,
    device_id: str,
    device: Device,
    body: DeviceUpdate,
    fields: set[str],
    target_project_id: uuid.UUID,
) -> None:
    effective_name = body.name if "name" in fields else device.name
    if effective_name is not None and ("name" in fields or target_project_id != device.project_id):
        other = await session.scalar(
            select(Device.device_id)
            .where(
                func.lower(Device.name) == effective_name.lower(),
                Device.project_id == target_project_id,
                Device.device_id != device_id,
                Device.decommissioned_at.is_(None),
            )
            .limit(1)
        )
        if other is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"name already used by device {other}: {effective_name}",
            )
    if "group_id" in fields and body.group_id is not None:
        group = await session.get(DeviceGroup, body.group_id)
        if group is None or group.project_id != target_project_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no such group: {body.group_id}")
    if "is_dev" in fields and body.is_dev is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "is_dev cannot be null")
    if "stay_awake" in fields and body.stay_awake is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "stay_awake cannot be null")


def _apply_device_patch(
    device: Device,
    body: DeviceUpdate,
    fields: set[str],
    target_project_id: uuid.UUID,
) -> set[str]:
    changed: set[str] = set()
    if "name" in fields and device.name != body.name:
        device.name = body.name
        changed.add("name")
    if "group_id" in fields and device.group_id != body.group_id:
        device.group_id = body.group_id
        changed.add("group_id")
    if "is_dev" in fields and body.is_dev is not None and device.is_dev != body.is_dev:
        device.is_dev = body.is_dev
        changed.add("is_dev")
    if (
        "stay_awake" in fields
        and body.stay_awake is not None
        and device.stay_awake != body.stay_awake
    ):
        device.stay_awake = body.stay_awake
        changed.add("stay_awake")
    if "project" in fields and device.project_id != target_project_id:
        device.project_id = target_project_id
        changed.add("project")
        if "group_id" not in fields and device.group_id is not None:
            device.group_id = None
            changed.add("group_id")
    return changed


async def _load_single_device_summary(
    session: AsyncSession,
    device: Device,
    *,
    now: dt.datetime,
    online: bool,
    window_s: int,
    confirm_timeout_s: int,
) -> DeviceSummary:
    deploys = await latest_deploys(session, device_ids=[device.device_id])
    commands = await latest_commands(session, device_ids=[device.device_id])
    extras = await _health_extras(
        session, device_ids=[device.device_id], now=now, window_s=window_s
    )
    return _device_summary(
        device,
        online=online,
        deploy=_deploy_summary(deploys.get(device.device_id), confirm_timeout_s=confirm_timeout_s),
        extras=extras,
        last_command=command_summary(commands.get(device.device_id)),
    )


@router.patch(
    "/{device_id}",
    response_model=DeviceSummary,
    summary="Set a device's name and group",
)
async def update_device(
    device_id: str,
    body: DeviceUpdate,
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
    provisioner: BrokerDep,
    publisher: CommandPublisherDep,
) -> DeviceSummary:
    """Merge-patch `name` / `group_id`; returns the updated row as the list shows it.

    Atomic: every check runs before any assignment, so a refused PATCH changes
    nothing and emits nothing. Only field *names* are logged, never the name text.
    """
    now = now_utc()
    fields = body.model_fields_set
    cfg_publish_args: tuple[int, bool] | None = None
    changed: set[str] = set()
    revoked_certs = 0

    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id, for_update=True)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            required_scope="deploy",
            not_found=_no_such_device(device_id),
        )
        old_parent_id = device.parent_device_id
        target_project_id = (
            await _resolve_target_project_id(session, device, body, admin)
            if "project" in fields
            else device.project_id
        )
        await _validate_device_patch(
            session,
            device_id=device_id,
            device=device,
            body=body,
            fields=fields,
            target_project_id=target_project_id,
        )
        changed = _apply_device_patch(device, body, fields, target_project_id)

        if changed:
            await emit(
                session,
                DeviceEvent(
                    type=EventType.DEVICE_UPDATED,
                    device_id=device_id,
                    project_id=device.project_id,
                    at=now,
                    online=is_online(device, now=now, tolerance=settings.presence_tolerance),
                    fw_version=device.fw_version,
                ),
            )
            if "project" in changed:
                try:
                    await revoke_device_gateway_acls(
                        provisioner, device_id=device_id, parent_id=old_parent_id
                    )
                except BrokerProvisioningError as exc:
                    await session.rollback()
                    logger.warning("broker ACL cleanup failed transferring %s: %s", device_id, exc)
                    raise HTTPException(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "broker unavailable during project transfer",
                        headers={"Retry-After": "5"},
                    ) from exc
                await detach_device_swarm_links(session, device)
                await purge_device_surfaces(session, device_id)
                revoked_certs = await revoke_all_device_certificates(
                    session, device_id=device_id, reason="project_transfer", now=now
                )
            if "stay_awake" in changed or "project" in changed:
                proj = await session.get(Project, device.project_id)
                cfg_publish_args = (proj.secrets_rev if proj is not None else 0, device.stay_awake)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                orig_text = str(getattr(exc, "orig", exc)).lower()
                constraint = str(
                    getattr(getattr(exc, "orig", None), "constraint_name", "") or ""
                ).lower()
                if "group_id" in constraint or "group_id" in orig_text:
                    raise HTTPException(
                        status.HTTP_404_NOT_FOUND, f"no such group: {body.group_id}"
                    ) from None
                raise HTTPException(status.HTTP_409_CONFLICT, "device update conflict") from None

    if revoked_certs:
        # Separate session so a CRL-publish rollback cannot expire the detached `device` row.
        async with sessionmaker() as crl_session:
            await refresh_crl_best_effort(crl_session, settings=settings, now=now)

    if cfg_publish_args is not None:
        secrets_rev, stay_awake = cfg_publish_args
        try:
            await publisher.publish_cfg(
                device_id, cfg_payload(secrets_rev=secrets_rev, stay_awake=stay_awake)
            )
        except CommandPublishError:
            logger.warning(
                "dn/cfg publish skipped or failed for %s (stay_awake=%s)",
                device_id,
                stay_awake,
            )

    async with sessionmaker() as session:
        summary = await _load_single_device_summary(
            session,
            device,
            now=now,
            online=is_online(device, now=now, tolerance=settings.presence_tolerance),
            window_s=settings.fault_window_s,
            confirm_timeout_s=settings.confirm_timeout_s,
        )

    logger.info(
        "device %s updated by %s: %s", device_id, admin.token_id, sorted(changed) or "no change"
    )
    return summary


def _no_such_device(device_id: str) -> HTTPException:
    """The 404 for an unknown or decommissioned device, and for one in a project the
    caller cannot see (S0-sec-2), so the two are indistinguishable."""
    return HTTPException(status.HTTP_404_NOT_FOUND, f"no such device: {device_id}")


async def _live_device_or_404(
    session: AsyncSession, device_id: str, *, for_update: bool = False
) -> Device:
    """The device, or the PATCH route's 404 for an unknown or decommissioned one."""
    device = await session.get(Device, device_id, with_for_update=for_update)
    if device is None or device.decommissioned_at is not None:
        raise _no_such_device(device_id)
    return device


async def _decommission_device_impl(
    device_id: str,
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
    provisioner: BrokerDep,
    publisher: CommandPublisherDep,
) -> DeviceSummary:
    """Soft-delete `device_id`, remove its broker client, and clear retained topics."""
    now = now_utc()
    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            not_found=_no_such_device(device_id),
        )
        parent_id = device.parent_device_id

    try:
        await provisioner.remove_client(device_id)
        await revoke_device_gateway_acls(provisioner, device_id=device_id, parent_id=parent_id)
    except BrokerProvisioningError as exc:
        logger.warning("broker client removal failed for %s: %s", device_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="broker unavailable during decommission",
            headers={"Retry-After": "5"},
        ) from exc

    try:
        await publisher.clear_cfg(device_id)
    except CommandPublishError:
        logger.warning("dn/cfg retained clear skipped or failed for %s", device_id)

    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id, for_update=True)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            not_found=_no_such_device(device_id),
        )
        device.decommissioned_at = now
        device.presence_reported = None
        device.broker_provisioned_at = None
        device.mqtt_password_hash = None
        device.stay_awake = False
        device.is_dev = False
        device.group_id = None
        await detach_device_swarm_links(session, device)
        await purge_device_surfaces(session, device_id)
        revoked_certs = await revoke_all_device_certificates(
            session, device_id=device_id, reason="decommissioned", now=now
        )

        await emit(
            session,
            DeviceEvent(
                type=EventType.DEVICE_UPDATED,
                device_id=device_id,
                project_id=device.project_id,
                at=now,
                online=False,
                fw_version=device.fw_version,
            ),
        )
        await session.commit()
        summary = await _load_single_device_summary(
            session,
            device,
            now=now,
            online=False,
            window_s=settings.fault_window_s,
            confirm_timeout_s=settings.confirm_timeout_s,
        )

    if revoked_certs:
        async with sessionmaker() as crl_session:
            await refresh_crl_best_effort(crl_session, settings=settings, now=now)

    logger.info("device %s decommissioned by %s", device_id, admin.token_id)
    return summary


@router.post(
    "/{device_id}/decommission",
    response_model=DeviceSummary,
    summary="Decommission (soft-delete) a device, revoking its broker credential",
)
async def decommission_device(
    device_id: str,
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
    provisioner: BrokerDep,
    publisher: CommandPublisherDep,
) -> DeviceSummary:
    """Soft-delete `device_id`, delete its Mosquitto dynsec client, and clear retained topics."""
    return await _decommission_device_impl(
        device_id, admin, settings, sessionmaker, provisioner, publisher
    )


@router.delete(
    "/{device_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Decommission (soft-delete) a device",
)
async def delete_device(
    device_id: str,
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
    provisioner: BrokerDep,
    publisher: CommandPublisherDep,
) -> None:
    """REST alias for `POST /v1/devices/{device_id}/decommission`."""
    await _decommission_device_impl(
        device_id, admin, settings, sessionmaker, provisioner, publisher
    )


@router.get(
    "/{device_id}/logs",
    response_model=DeviceLogTail,
    summary="A device's newest firmware log lines (up/log), newest first",
)
async def device_log_tail(
    device_id: str,
    admin: AdminDep,
    sessionmaker: SessionMakerDep,
    limit: Annotated[int, Query(ge=1, le=LOG_MAX_LINES_PER_DEVICE)] = LOG_TAIL_DEFAULT,
) -> DeviceLogTail:
    """Stored lines inside the 7-day window. `text` is sanitised device text; never logged."""
    now = now_utc()
    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.VIEWER,
            required_scope="read",
            not_found=_no_such_device(device_id),
        )
        lines = await read_tail(session, device_id=device_id, now=now, limit=limit)
    return DeviceLogTail(
        device_id=device_id,
        lines=[
            DeviceLogLine(
                id=line.id,
                logged_at=line.logged_at,
                received_at=line.received_at,
                level=line.level,
                text=line.text,
                dropped=line.dropped,
                context=line.context,
            )
            for line in lines
        ],
    )


@router.get(
    "/{device_id}/telemetry",
    response_model=TelemetrySeries,
    summary="One metric's newest samples (up/telemetry), newest first",
)
async def device_telemetry_series(
    device_id: str,
    admin: AdminDep,
    sessionmaker: SessionMakerDep,
    name: Annotated[str, Query(pattern=f"^{TELEMETRY_NAME_RE.pattern}$")],
    limit: Annotated[int, Query(ge=1, le=SERIES_MAX)] = SERIES_DEFAULT,
) -> TelemetrySeries:
    """Samples inside the 30-day window; `name` is the ingestor's metric-name rule."""
    now = now_utc()
    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.VIEWER,
            required_scope="read",
            not_found=_no_such_device(device_id),
        )
        points = await read_series(session, device_id=device_id, name=name, now=now, limit=limit)
    return TelemetrySeries(
        device_id=device_id,
        name=name,
        samples=[TelemetryPoint(at=point.at, value=point.value) for point in points],
    )


@router.post(
    "/{device_id}/dock-sync",
    response_model=DockSyncResponse,
    summary="Ingest a pit-docked device's offline announce, status, telemetry, and log bundle",
)
async def dock_sync_device(
    device_id: str,
    body: DockSyncRequest,
    admin: AdminDep,
    settings: SettingsDep,
    sessionmaker: SessionMakerDep,
) -> DockSyncResponse:
    """Ingest a USB-C dock sync bundle (`link_type: "dock"`, CUJ-3 Steps 5-6).

    Replays the pit-docked device's `announce`, `statuses` (`up/status`), `telemetry`
    (`up/telemetry` with relative `age_ms`), and `logs` (`up/log` with relative `age_ms`)
    through `handle_up_message` so `deploy_events`, `device_telemetry`, `device_metrics`,
    `device_logs`, and OTel exporters share the exact same single-writer pipelines as
    live MQTT ingestion.
    """
    now = now_utc()
    async with sessionmaker() as session:
        device = await _live_device_or_404(session, device_id)
        await check_project_access(
            session,
            admin,
            device.project_id,
            min_role=ProjectRole.OPERATOR,
            required_scope="deploy",
            not_found=_no_such_device(device_id),
        )
        (
            statuses_recorded,
            telemetry_batches_recorded,
            log_batches_recorded,
        ) = await replay_dock_bundle(
            session,
            device=device,
            body=body,
            now=now,
            settings=settings,
            handle_up=handle_up_message,
        )
        await session.commit()
        await session.refresh(device)
        summary = await _load_single_device_summary(
            session,
            device,
            now=now,
            online=is_online(device, now=now, tolerance=settings.presence_tolerance),
            window_s=settings.fault_window_s,
            confirm_timeout_s=settings.confirm_timeout_s,
        )

    logger.info(
        "device %s dock-synced by %s: statuses=%d telemetry_batches=%d log_batches=%d",
        device_id,
        admin.token_id,
        statuses_recorded,
        telemetry_batches_recorded,
        log_batches_recorded,
    )
    return DockSyncResponse(
        device_id=device_id,
        link_type=device.link_type,
        fw_version=device.fw_version,
        sub_versions=device.sub_versions,
        statuses_recorded=statuses_recorded,
        telemetry_batches_recorded=telemetry_batches_recorded,
        log_batches_recorded=log_batches_recorded,
        device=summary,
    )
