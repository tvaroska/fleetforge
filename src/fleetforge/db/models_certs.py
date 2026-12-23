"""Optional per-device X.509 mTLS certificate ORM model (`S-3`).

Stores issued client-certificate metadata, public PEM, and revocation timestamps.
Device private keys never leave the device and are never stored here.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from fleetforge.db.base import Base
from fleetforge.db.models_core import TimestampTZ


class DeviceCertificate(Base):
    """One CA-issued X.509 client certificate bound to a single enrolled device."""

    __tablename__ = "device_certificates"
    __table_args__ = (
        CheckConstraint("serial_hex ~ '^[1-9a-f][0-9a-f]{0,63}$'", name="serial_hex_format"),
        CheckConstraint("fingerprint_sha256 ~ '^[0-9a-f]{64}$'", name="fingerprint_format"),
        CheckConstraint("subject_cn = device_id", name="subject_cn_matches_device_id"),
        CheckConstraint("not_after > not_before", name="validity_window"),
        CheckConstraint(
            "revoked_reason IS NULL OR revoked_at IS NOT NULL",
            name="revoked_reason_requires_revoked_at",
        ),
        UniqueConstraint("serial_hex"),
        UniqueConstraint("fingerprint_sha256"),
        Index("ix_device_certificates_device_active", "device_id", "revoked_at", "not_after"),
        Index("ix_device_certificates_revoked_at", "revoked_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    device_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("devices.device_id", ondelete="RESTRICT"),
        nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    serial_hex: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    subject_cn: Mapped[str] = mapped_column(Text, nullable=False)
    cert_pem: Mapped[str] = mapped_column(Text, nullable=False)
    not_before: Mapped[dt.datetime] = mapped_column(TimestampTZ, nullable=False)
    not_after: Mapped[dt.datetime] = mapped_column(TimestampTZ, nullable=False)
    issued_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(TimestampTZ, nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()")
    )
