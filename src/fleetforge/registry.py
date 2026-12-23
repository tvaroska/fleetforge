"""The device registry's one write path. **The only `INSERT` into `devices`.**

Its counterpart, `ingestor/store.py`, exists in order *not* to do this: "an
`INSERT … ON CONFLICT` there would be an enrollment bypass — anyone who can publish to
the broker joins the fleet". The only way into the registry is a burned single-use
enrollment token, and this module is the function that burn calls.

Transport-agnostic and **it does not commit** — the caller owns the transaction,
because the insert and the burn (`auth.enrollment.BURN_SQL`) must be atomic with each
other: `enrollment_tokens.used_by_device_id` is a real FK to `devices.device_id`, so
burning first is an `IntegrityError` on the happy path, and a refused burn must roll
the device row back rather than leave a half-enrolled board behind.

The upsert is deliberate. A re-flashed board legitimately re-enrolls with a *new*
token, and a caller holding a valid unburned token can already enroll any `device_id`
it likes — so refusing a known `device_id` buys no security and costs the bench a
manual `DELETE`.
"""

import datetime as dt
import logging
import uuid
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from fleetforge.db.models import DEFAULT_PROJECT_ID, Device
from fleetforge.device_certs import revoke_all_device_certificates
from fleetforge.surface_store import purge_device_surfaces

logger = logging.getLogger(__name__)


class CrossProjectEnrollError(RuntimeError):
    """Raised when a concurrent enrollment attempts to overwrite a live device in another project."""


# Everything the freshly flashed agent is authoritative about. Overwritten on
# re-enrollment: firmware genuinely changes a board's `power_class`, its partition
# layout and its capabilities, and a stale value silently selects the wrong presence
# rule or the wrong OTA slot size. `ssid` / `known_networks` follow the same rule, so
# a re-enrolment without them (an older agent, an ethernet board) stores NULL — the
# spec's "not reported", never a stale network. So do the three board measurements
# (R2b-be-6): a re-flash may have changed the bootloader and the partition table, so a
# re-enrolment without them stores NULL ("unknown"), never the old reading.
IDENTITY_FIELDS = (
    "platform_type",
    "proto",
    "fw_version",
    "agent_version",
    "link_type",
    "ssid",
    "known_networks",
    "power_class",
    "expected_wake_interval_s",
    "parent_device_id",
    "partition_layout",
    "ota_slot_size",
    "flash_chip_size",
    "partition_table_sha256",
    "rollback_capable",
    "capabilities",
    "sub_versions",
    "safe_mode",
)


async def enroll_device(
    session: AsyncSession,
    *,
    device_id: str,
    group_id: Any,
    identity: dict[str, Any],
    enrolled_at: dt.datetime,
    project_id: uuid.UUID = DEFAULT_PROJECT_ID,
    mqtt_password_hash: str | None = None,
) -> Device:
    """Insert (or re-enroll) `device_id` and return the row. Does not commit.

    `identity` holds the announced facts (`IDENTITY_FIELDS`); `device_id` and
    `group_id` are passed separately because neither is a device claim — the group
    comes from the **token**, never from the request body, and the device id has
    already been validated against `fleetforge.identity.DEVICE_ID_RE` (it is about to
    become an MQTT username that two `%u` pattern ACLs bind to).

    What the conflict branch does, and why:

    * `group_id = COALESCE(:group_id, devices.group_id)` — an ungrouped token must not
      un-group a device an operator already placed.
    * `enrolled_at = :enrolled_at` — this *is* a new enrollment.
    * `decommissioned_at = NULL` — re-enrolling a retired board revives it; otherwise
      the ingestor keeps dropping its messages forever with no visible cause.
    * `broker_provisioned_at = NULL` — not provisioned *yet*. The caller stamps it
      after the broker actually holds the credential.
    * `presence_reported = NULL` — the old retained presence describes a session that
      no longer exists.
    * `name` is **untouched**: operator-set (`spec/flows.md` Flow 1 step 7).
    * `last_seen` is **untouched**: a historical fact, and monotonic everywhere else.
    * `created_at` is insert-only and must never appear in the update set.
    """
    values: dict[str, Any] = {
        "device_id": device_id,
        "project_id": project_id,
        "group_id": group_id,
        "enrolled_at": enrolled_at,
        "mqtt_password_hash": mqtt_password_hash,
        **{field: identity.get(field) for field in IDENTITY_FIELDS},
    }
    # `capabilities` is NOT NULL with a server default; an absent list means "empty",
    # never NULL.
    if values.get("capabilities") is None:
        values["capabilities"] = []
    if values.get("proto") is None:
        values["proto"] = 1
    values["safe_mode"] = bool(values.get("safe_mode"))

    existing = await session.scalar(
        select(Device).where(Device.device_id == device_id).with_for_update()
    )
    needs_surface_purge = existing is not None and (
        existing.project_id != project_id or existing.decommissioned_at is not None
    )

    statement = insert(Device).values(**values)
    same_live_project = (
        Device.project_id == statement.excluded.project_id
    ) & Device.decommissioned_at.is_(None)
    updates: dict[str, Any] = {field: statement.excluded[field] for field in IDENTITY_FIELDS}
    updates.update(
        {
            "project_id": statement.excluded.project_id,
            "group_id": case(
                (
                    same_live_project,
                    func.coalesce(statement.excluded.group_id, Device.group_id),
                ),
                else_=statement.excluded.group_id,
            ),
            "is_dev": case(
                (same_live_project, Device.is_dev),
                else_=False,
            ),
            "stay_awake": False,
            "secrets_rev": None,
            "enrolled_at": statement.excluded.enrolled_at,
            "mqtt_password_hash": statement.excluded.mqtt_password_hash,
            "decommissioned_at": None,
            "broker_provisioned_at": None,
            "presence_reported": None,
            "last_reset_reason": None,
            "health_at": None,
            "uptime_s": None,
            "rssi": None,
            "free_heap": None,
            "min_free_heap": None,
            "largest_free_block": None,
            "boot_ok": None,
            "updated_at": func.now(),
        }
    )
    statement = statement.on_conflict_do_update(
        index_elements=[Device.device_id],
        set_=updates,
        where=Device.decommissioned_at.is_not(None)
        | (Device.project_id == statement.excluded.project_id),
    )

    row = (
        await session.scalars(
            statement.returning(Device), execution_options={"populate_existing": True}
        )
    ).one_or_none()
    if row is None:
        raise CrossProjectEnrollError(device_id)
    await session.flush()
    if needs_surface_purge:
        await purge_device_surfaces(session, device_id)
    # Always revoke prior certs (covers concurrent first-enroll conflict when existing was None).
    await revoke_all_device_certificates(
        session, device_id=device_id, reason="re_enrolled", now=enrolled_at
    )
    return row
