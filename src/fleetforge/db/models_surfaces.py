"""Opt-in HTTP MicroSurface v1 ORM models (`UI-1`).

Stores rendered semantic surfaces (`device_surfaces`), queued device actions (`surface_actions`),
and idempotency keys (`surface_idem`). Core OTA routes never read or write these tables when
`FF_SURFACES_ENABLED=false`.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from fleetforge.db.base import Base
from fleetforge.db.models_core import TimestampTZ


class DeviceSurface(Base):
    """Current canonical MicroSurface v1 document for an enrolled device."""

    __tablename__ = "device_surfaces"
    __table_args__ = (
        CheckConstraint("gen >= 1", name="gen_positive"),
        CheckConstraint("etag ~ '^[0-9a-f]{64}$'", name="etag_format"),
        CheckConstraint("refresh_s >= 10 AND refresh_s <= 86400", name="refresh_s_range"),
        CheckConstraint(
            "source_protocol IN ('micro_surface', 'a2ui_v08', 'a2ui_v10')",
            name="source_protocol",
        ),
    )

    device_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("devices.device_id", ondelete="CASCADE"),
        primary_key=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    gen: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    etag: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_s: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("900"))
    ui_readonly: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    source_protocol: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'micro_surface'")
    )
    updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()"), onupdate=text("now()")
    )


class SurfaceAction(Base):
    """Device-originated UI action queued for outbound agent inbox drain and ack."""

    __tablename__ = "surface_actions"
    __table_args__ = (
        CheckConstraint("gen >= 1", name="gen_positive"),
        CheckConstraint(
            "verb IN ('refresh', 'done', 'snooze', 'ack', 'view')",
            name="verb_allowed",
        ),
        UniqueConstraint("device_id", "idem_key"),
        Index("ix_surface_actions_device_inbox", "device_id", "acked_at", "created_at"),
        Index("ix_surface_actions_project_inbox", "project_id", "acked_at", "created_at"),
        Index("ix_surface_actions_acked_created", "acked_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    device_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("devices.device_id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    idem_key: Mapped[str] = mapped_column(Text, nullable=False)
    gen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    verb: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    params: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()")
    )
    acked_at: Mapped[dt.datetime | None] = mapped_column(TimestampTZ, nullable=True)
    acked_by: Mapped[str | None] = mapped_column(Text, nullable=True)


class SurfaceIdem(Base):
    """Idempotency ledger checked before surface generation so retries across `gen` return 200."""

    __tablename__ = "surface_idem"
    __table_args__ = (
        CheckConstraint("gen >= 1", name="gen_positive"),
        Index("ix_surface_idem_created_at", "created_at"),
        Index("ix_surface_idem_action_id", "action_id"),
    )

    device_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("devices.device_id", ondelete="CASCADE"),
        primary_key=True,
    )
    idem_key: Mapped[str] = mapped_column(Text, primary_key=True)
    action_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("surface_actions.id", ondelete="CASCADE"),
        nullable=False,
    )
    gen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    verb: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    created_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()")
    )
