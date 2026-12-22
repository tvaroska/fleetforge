"""`SurfaceStore` Port and PostgreSQL / in-memory Adapters (`UI-1`)."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Sequence
from typing import Any, Protocol

from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fleetforge.clock import now_utc
from fleetforge.db.models import Device
from fleetforge.db.models_surfaces import DeviceSurface, SurfaceAction, SurfaceIdem
from fleetforge.surfaces import (
    ALLOWED_SOURCE_PROTOCOLS,
    ActionSubmitResult,
    SurfaceActionRecord,
    SurfaceDocument,
    SurfaceNotFoundError,
    SurfaceReadOnlyError,
    SurfaceRecord,
    SurfaceStaleGenerationError,
    SurfaceValidationError,
    compute_visual_etag,
    document_from_storage_payload,
    document_to_storage_payload,
    validate_action_against_surface,
    validate_action_inputs,
    validate_surface_document,
)


class SurfaceStore(Protocol):
    """Persistence Port for MicroSurface v1 state, inbox actions, and idempotency ledger."""

    async def put_surface(
        self,
        *,
        device_id: str,
        project_id: uuid.UUID,
        document: SurfaceDocument,
        source_protocol: str = "micro_surface",
        updated_by: str | None = None,
    ) -> SurfaceRecord: ...

    async def get_surface(
        self, device_id: str, *, project_id: uuid.UUID
    ) -> SurfaceRecord | None: ...

    async def submit_action(
        self,
        *,
        device_id: str,
        project_id: uuid.UUID,
        idem_key: str,
        gen: int,
        verb: str,
        target: str = "",
        params: dict[str, Any] | None = None,
    ) -> ActionSubmitResult: ...

    async def list_inbox(
        self,
        device_id: str,
        *,
        project_id: uuid.UUID,
        include_acked: bool = False,
        limit: int = 100,
    ) -> list[SurfaceActionRecord]: ...

    async def ack_actions(
        self,
        device_id: str,
        action_ids: Sequence[uuid.UUID],
        *,
        project_id: uuid.UUID,
        acked_by: str | None = None,
    ) -> int: ...

    async def purge_device(self, device_id: str) -> None: ...


async def purge_device_surfaces(session: AsyncSession, device_id: str) -> None:
    """Purge MicroSurface v1 rows (`device_surfaces`, `surface_idem`, `surface_actions`) for `device_id`.

    Deletes `device_surfaces` first so concurrent `submit_action` transactions holding a
    `DeviceSurface` `FOR UPDATE` lock commit before `surface_idem`/`surface_actions` are purged.
    No-op when the optional `0023` tables have not been migrated (`FF_SURFACES_ENABLED=false`).
    """
    has_surfaces = await session.scalar(text("SELECT to_regclass('device_surfaces')"))
    if has_surfaces is None:
        return
    await session.execute(delete(DeviceSurface).where(DeviceSurface.device_id == device_id))
    await session.execute(delete(SurfaceIdem).where(SurfaceIdem.device_id == device_id))
    await session.execute(delete(SurfaceAction).where(SurfaceAction.device_id == device_id))


def _record_from_row(row: DeviceSurface, *, changed: bool = False) -> SurfaceRecord:
    return SurfaceRecord(
        device_id=row.device_id,
        project_id=row.project_id,
        gen=int(row.gen),
        etag=row.etag,
        document=document_from_storage_payload(row.payload),
        source_protocol=row.source_protocol,
        updated_by=row.updated_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        changed=changed,
    )


def _action_record_from_row(row: SurfaceAction) -> SurfaceActionRecord:
    return SurfaceActionRecord(
        id=row.id,
        device_id=row.device_id,
        project_id=row.project_id,
        idem_key=row.idem_key,
        gen=int(row.gen),
        verb=row.verb,
        target=row.target,
        params=copy.deepcopy(row.params) if row.params is not None else None,
        created_at=row.created_at,
        acked_at=row.acked_at,
        acked_by=row.acked_by,
    )


def _clone_action_record(act: SurfaceActionRecord) -> SurfaceActionRecord:
    return SurfaceActionRecord(
        id=act.id,
        device_id=act.device_id,
        project_id=act.project_id,
        idem_key=act.idem_key,
        gen=act.gen,
        verb=act.verb,
        target=act.target,
        params=copy.deepcopy(act.params) if act.params is not None else None,
        created_at=act.created_at,
        acked_at=act.acked_at,
        acked_by=act.acked_by,
    )


class PostgresSurfaceStore:
    """PostgreSQL Adapter implementing `SurfaceStore` with row-level locking."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def put_surface(
        self,
        *,
        device_id: str,
        project_id: uuid.UUID,
        document: SurfaceDocument,
        source_protocol: str = "micro_surface",
        updated_by: str | None = None,
    ) -> SurfaceRecord:
        if source_protocol not in ALLOWED_SOURCE_PROTOCOLS:
            raise SurfaceValidationError(f"invalid source_protocol {source_protocol!r}")
        normalized_doc = validate_surface_document(document_to_storage_payload(document))
        new_etag = compute_visual_etag(normalized_doc)
        payload = document_to_storage_payload(normalized_doc)

        async with self._sessionmaker() as session:
            await session.scalar(
                select(Device.device_id)
                .where(Device.device_id == device_id)
                .with_for_update(key_share=True)
            )
            existing = await session.scalar(
                select(DeviceSurface).where(DeviceSurface.device_id == device_id).with_for_update()
            )
            now = now_utc()
            if existing is None:
                stale_action_ids = select(SurfaceAction.id).where(
                    SurfaceAction.device_id == device_id,
                    SurfaceAction.project_id != project_id,
                )
                await session.execute(
                    delete(SurfaceIdem).where(
                        SurfaceIdem.device_id == device_id,
                        SurfaceIdem.action_id.in_(stale_action_ids),
                    )
                )
                await session.execute(
                    delete(SurfaceAction).where(
                        SurfaceAction.device_id == device_id,
                        SurfaceAction.project_id != project_id,
                    )
                )
                row = DeviceSurface(
                    device_id=device_id,
                    project_id=project_id,
                    gen=1,
                    etag=new_etag,
                    title=normalized_doc.title,
                    refresh_s=normalized_doc.refresh_s,
                    ui_readonly=normalized_doc.ui_readonly,
                    payload=payload,
                    source_protocol=source_protocol,
                    updated_by=updated_by,
                    created_at=now,
                    updated_at=now,
                )
                try:
                    async with session.begin_nested():
                        session.add(row)
                        await session.flush()
                except IntegrityError:
                    existing = await session.scalar(
                        select(DeviceSurface)
                        .where(DeviceSurface.device_id == device_id)
                        .with_for_update()
                    )
                    if existing is None:
                        raise
                    now = now_utc()
                else:
                    record = _record_from_row(row, changed=True)
                    await session.commit()
                    return record

            if existing.project_id != project_id:
                await session.execute(delete(SurfaceIdem).where(SurfaceIdem.device_id == device_id))
                await session.execute(
                    delete(SurfaceAction).where(SurfaceAction.device_id == device_id)
                )
                existing.project_id = project_id
                existing.gen = 1
                existing.etag = new_etag
                existing.title = normalized_doc.title
                existing.refresh_s = normalized_doc.refresh_s
                existing.ui_readonly = normalized_doc.ui_readonly
                existing.payload = payload
                existing.source_protocol = source_protocol
                existing.updated_by = updated_by
                existing.created_at = now
                existing.updated_at = now
                record = _record_from_row(existing, changed=True)
                await session.commit()
                return record

            # Visual-content ETag match keeps `gen` stable so unchanged polls do not invalidate actions.
            if existing.etag == new_etag:
                existing.project_id = project_id
                existing.refresh_s = normalized_doc.refresh_s
                existing.payload = payload
                existing.source_protocol = source_protocol
                existing.updated_by = updated_by
                existing.updated_at = now
                record = _record_from_row(existing, changed=False)
                await session.commit()
                return record

            existing.project_id = project_id
            existing.gen = int(existing.gen) + 1
            existing.etag = new_etag
            existing.title = normalized_doc.title
            existing.refresh_s = normalized_doc.refresh_s
            existing.ui_readonly = normalized_doc.ui_readonly
            existing.payload = payload
            existing.source_protocol = source_protocol
            existing.updated_by = updated_by
            existing.updated_at = now
            record = _record_from_row(existing, changed=True)
            await session.commit()
            return record

    async def get_surface(self, device_id: str, *, project_id: uuid.UUID) -> SurfaceRecord | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(
                select(DeviceSurface).where(
                    DeviceSurface.device_id == device_id,
                    DeviceSurface.project_id == project_id,
                )
            )
            if row is None:
                return None
            return _record_from_row(row, changed=False)

    async def submit_action(
        self,
        *,
        device_id: str,
        project_id: uuid.UUID,
        idem_key: str,
        gen: int,
        verb: str,
        target: str = "",
        params: dict[str, Any] | None = None,
    ) -> ActionSubmitResult:
        clean_idem, clean_gen, clean_verb, clean_target, clean_params = validate_action_inputs(
            idem_key=idem_key,
            gen=gen,
            verb=verb,
            target=target,
            params=params,
        )

        async with self._sessionmaker() as session:
            # Lock `devices` before `device_surfaces` to match `ON DELETE CASCADE` lock ordering.
            await session.scalar(
                select(Device.device_id)
                .where(Device.device_id == device_id)
                .with_for_update(key_share=True)
            )
            surface_row = await session.scalar(
                select(DeviceSurface)
                .where(
                    DeviceSurface.device_id == device_id,
                    DeviceSurface.project_id == project_id,
                )
                .with_for_update()
            )
            if surface_row is None:
                raise SurfaceNotFoundError(f"no surface for device {device_id}")

            # Check `surface_idem` BEFORE `ui_readonly` and `gen` so retries of committed actions deduplicate cleanly.
            seen = await session.get(SurfaceIdem, (device_id, clean_idem))
            if seen is not None:
                prior = await session.get(SurfaceAction, seen.action_id)
                if prior is not None and prior.project_id == project_id:
                    return ActionSubmitResult(
                        action=_action_record_from_row(prior),
                        deduplicated=True,
                    )

            doc = document_from_storage_payload(surface_row.payload)
            if doc.ui_readonly:
                raise SurfaceReadOnlyError("surface is read-only")

            if clean_gen != int(surface_row.gen):
                raise SurfaceStaleGenerationError(
                    current_gen=int(surface_row.gen),
                    current_etag=surface_row.etag,
                )

            validate_action_against_surface(doc, verb=clean_verb, target=clean_target)

            now = now_utc()
            action_id = uuid.uuid4()
            action_row = SurfaceAction(
                id=action_id,
                device_id=device_id,
                project_id=surface_row.project_id,
                idem_key=clean_idem,
                gen=clean_gen,
                verb=clean_verb,
                target=clean_target,
                params=copy.deepcopy(clean_params) if clean_params is not None else None,
                created_at=now,
            )
            idem_row = SurfaceIdem(
                device_id=device_id,
                idem_key=clean_idem,
                action_id=action_id,
                gen=clean_gen,
                verb=clean_verb,
                target=clean_target,
                created_at=now,
            )
            try:
                async with session.begin_nested():
                    session.add(action_row)
                    await session.flush()
                    session.add(idem_row)
                    await session.flush()
            except IntegrityError:
                seen_retry = await session.get(SurfaceIdem, (device_id, clean_idem))
                if seen_retry is not None:
                    prior_retry = await session.get(SurfaceAction, seen_retry.action_id)
                    if prior_retry is not None and prior_retry.project_id == project_id:
                        return ActionSubmitResult(
                            action=_action_record_from_row(prior_retry),
                            deduplicated=True,
                        )
                prior_by_key = await session.scalar(
                    select(SurfaceAction).where(
                        SurfaceAction.device_id == device_id,
                        SurfaceAction.project_id == project_id,
                        SurfaceAction.idem_key == clean_idem,
                    )
                )
                if prior_by_key is not None:
                    return ActionSubmitResult(
                        action=_action_record_from_row(prior_by_key),
                        deduplicated=True,
                    )
                raise

            result = ActionSubmitResult(
                action=_action_record_from_row(action_row),
                deduplicated=False,
            )
            await session.commit()
            return result

    async def list_inbox(
        self,
        device_id: str,
        *,
        project_id: uuid.UUID,
        include_acked: bool = False,
        limit: int = 100,
    ) -> list[SurfaceActionRecord]:
        capped = max(1, min(limit, 200))
        async with self._sessionmaker() as session:
            stmt = select(SurfaceAction).where(
                SurfaceAction.device_id == device_id,
                SurfaceAction.project_id == project_id,
            )
            if not include_acked:
                stmt = stmt.where(SurfaceAction.acked_at.is_(None))
            stmt = stmt.order_by(SurfaceAction.created_at.asc(), SurfaceAction.id.asc()).limit(
                capped
            )
            rows = (await session.scalars(stmt)).all()
            return [_action_record_from_row(r) for r in rows]

    async def ack_actions(
        self,
        device_id: str,
        action_ids: Sequence[uuid.UUID],
        *,
        project_id: uuid.UUID,
        acked_by: str | None = None,
    ) -> int:
        ids = list(dict.fromkeys(action_ids))
        if not ids:
            return 0
        now = now_utc()
        async with self._sessionmaker() as session:
            result = await session.execute(
                update(SurfaceAction)
                .where(
                    SurfaceAction.device_id == device_id,
                    SurfaceAction.project_id == project_id,
                    SurfaceAction.id.in_(ids),
                    SurfaceAction.acked_at.is_(None),
                )
                .values(acked_at=now, acked_by=acked_by)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    async def purge_device(self, device_id: str) -> None:
        async with self._sessionmaker() as session:
            await purge_device_surfaces(session, device_id)
            await session.commit()


class MemorySurfaceStore:
    """In-memory `SurfaceStore` double enforcing the exact same invariants as `PostgresSurfaceStore`."""

    def __init__(self) -> None:
        self._surfaces: dict[str, SurfaceRecord] = {}
        self._actions: dict[uuid.UUID, SurfaceActionRecord] = {}
        self._device_actions: dict[str, list[uuid.UUID]] = {}
        self._idem: dict[tuple[str, str], uuid.UUID] = {}

    async def put_surface(
        self,
        *,
        device_id: str,
        project_id: uuid.UUID,
        document: SurfaceDocument,
        source_protocol: str = "micro_surface",
        updated_by: str | None = None,
    ) -> SurfaceRecord:
        if source_protocol not in ALLOWED_SOURCE_PROTOCOLS:
            raise SurfaceValidationError(f"invalid source_protocol {source_protocol!r}")
        normalized_doc = validate_surface_document(document_to_storage_payload(document))
        new_etag = compute_visual_etag(normalized_doc)
        now = now_utc()
        existing = self._surfaces.get(device_id)
        if existing is not None and existing.project_id != project_id:
            await self.purge_device(device_id)
            existing = None
        if existing is None:
            record = SurfaceRecord(
                device_id=device_id,
                project_id=project_id,
                gen=1,
                etag=new_etag,
                document=normalized_doc,
                source_protocol=source_protocol,
                updated_by=updated_by,
                created_at=now,
                updated_at=now,
                changed=True,
            )
            self._surfaces[device_id] = record
            return record

        if existing.etag == new_etag:
            record = SurfaceRecord(
                device_id=device_id,
                project_id=project_id,
                gen=existing.gen,
                etag=existing.etag,
                document=normalized_doc,
                source_protocol=source_protocol,
                updated_by=updated_by,
                created_at=existing.created_at,
                updated_at=now,
                changed=False,
            )
            self._surfaces[device_id] = record
            return record

        record = SurfaceRecord(
            device_id=device_id,
            project_id=project_id,
            gen=existing.gen + 1,
            etag=new_etag,
            document=normalized_doc,
            source_protocol=source_protocol,
            updated_by=updated_by,
            created_at=existing.created_at,
            updated_at=now,
            changed=True,
        )
        self._surfaces[device_id] = record
        return record

    async def get_surface(self, device_id: str, *, project_id: uuid.UUID) -> SurfaceRecord | None:
        rec = self._surfaces.get(device_id)
        if rec is None or rec.project_id != project_id:
            return None
        return SurfaceRecord(
            device_id=rec.device_id,
            project_id=rec.project_id,
            gen=rec.gen,
            etag=rec.etag,
            document=rec.document,
            source_protocol=rec.source_protocol,
            updated_by=rec.updated_by,
            created_at=rec.created_at,
            updated_at=rec.updated_at,
            changed=False,
        )

    async def submit_action(
        self,
        *,
        device_id: str,
        project_id: uuid.UUID,
        idem_key: str,
        gen: int,
        verb: str,
        target: str = "",
        params: dict[str, Any] | None = None,
    ) -> ActionSubmitResult:
        clean_idem, clean_gen, clean_verb, clean_target, clean_params = validate_action_inputs(
            idem_key=idem_key,
            gen=gen,
            verb=verb,
            target=target,
            params=params,
        )
        surface = self._surfaces.get(device_id)
        if surface is None or surface.project_id != project_id:
            raise SurfaceNotFoundError(f"no surface for device {device_id}")

        prior_id = self._idem.get((device_id, clean_idem))
        if prior_id is not None:
            prior = self._actions.get(prior_id)
            if prior is not None and prior.project_id == project_id:
                return ActionSubmitResult(action=_clone_action_record(prior), deduplicated=True)

        if surface.document.ui_readonly:
            raise SurfaceReadOnlyError("surface is read-only")

        if clean_gen != surface.gen:
            raise SurfaceStaleGenerationError(
                current_gen=surface.gen,
                current_etag=surface.etag,
            )

        validate_action_against_surface(surface.document, verb=clean_verb, target=clean_target)

        now = now_utc()
        action = SurfaceActionRecord(
            id=uuid.uuid4(),
            device_id=device_id,
            project_id=surface.project_id,
            idem_key=clean_idem,
            gen=clean_gen,
            verb=clean_verb,
            target=clean_target,
            params=copy.deepcopy(clean_params) if clean_params is not None else None,
            created_at=now,
            acked_at=None,
            acked_by=None,
        )
        self._actions[action.id] = action
        self._device_actions.setdefault(device_id, []).append(action.id)
        self._idem[(device_id, clean_idem)] = action.id
        return ActionSubmitResult(action=_clone_action_record(action), deduplicated=False)

    async def list_inbox(
        self,
        device_id: str,
        *,
        project_id: uuid.UUID,
        include_acked: bool = False,
        limit: int = 100,
    ) -> list[SurfaceActionRecord]:
        capped = max(1, min(limit, 200))
        candidates = [
            self._actions[aid]
            for aid in self._device_actions.get(device_id, ())
            if self._actions[aid].project_id == project_id
            and (include_acked or self._actions[aid].acked_at is None)
        ]
        candidates.sort(key=lambda act: (act.created_at, act.id))
        return [_clone_action_record(act) for act in candidates[:capped]]

    async def ack_actions(
        self,
        device_id: str,
        action_ids: Sequence[uuid.UUID],
        *,
        project_id: uuid.UUID,
        acked_by: str | None = None,
    ) -> int:
        now = now_utc()
        acked = 0
        for aid in dict.fromkeys(action_ids):
            act = self._actions.get(aid)
            if (
                act is None
                or act.device_id != device_id
                or act.project_id != project_id
                or act.acked_at is not None
            ):
                continue
            self._actions[aid] = SurfaceActionRecord(
                id=act.id,
                device_id=act.device_id,
                project_id=act.project_id,
                idem_key=act.idem_key,
                gen=act.gen,
                verb=act.verb,
                target=act.target,
                params=act.params,
                created_at=act.created_at,
                acked_at=now,
                acked_by=acked_by,
            )
            acked += 1
        return acked

    async def purge_device(self, device_id: str) -> None:
        self._surfaces.pop(device_id, None)
        for aid in self._device_actions.pop(device_id, ()):
            self._actions.pop(aid, None)
        for key in [k for k in self._idem if k[0] == device_id]:
            self._idem.pop(key, None)
