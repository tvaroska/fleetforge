"""Optional per-device X.509 mTLS certificate registry (`device_certificates`) (`S-3`).

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-23

Tracks issued device client certificates (public PEM, serial, SHA-256 fingerprint,
validity window, and revocation state) for optional mTLS across Mosquitto and HTTPS
artifact downloads. Never stores private keys.

**This file is a CRITICAL.md path** ("Alembic migrations — irreversible schema/data
changes"), so `downgrade()` reverses `upgrade()` cleanly.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024"
down_revision: str | Sequence[str] | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "device_certificates",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("serial_hex", sa.Text(), nullable=False),
        sa.Column("fingerprint_sha256", sa.Text(), nullable=False),
        sa.Column("subject_cn", sa.Text(), nullable=False),
        sa.Column("cert_pem", sa.Text(), nullable=False),
        sa.Column("not_before", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("not_after", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("issued_by", sa.Text(), nullable=True),
        sa.Column("revoked_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "serial_hex ~ '^[1-9a-f][0-9a-f]{0,63}$'",
            name=op.f("ck_device_certificates_serial_hex_format"),
        ),
        sa.CheckConstraint(
            "fingerprint_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_device_certificates_fingerprint_format"),
        ),
        sa.CheckConstraint(
            "subject_cn = device_id",
            name=op.f("ck_device_certificates_subject_cn_matches_device_id"),
        ),
        sa.CheckConstraint(
            "not_after > not_before",
            name=op.f("ck_device_certificates_validity_window"),
        ),
        sa.CheckConstraint(
            "revoked_reason IS NULL OR revoked_at IS NOT NULL",
            name=op.f("ck_device_certificates_revoked_reason_requires_revoked_at"),
        ),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.device_id"],
            name=op.f("fk_device_certificates_device_id_devices"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_device_certificates_project_id_projects"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_certificates")),
        sa.UniqueConstraint(
            "fingerprint_sha256", name=op.f("uq_device_certificates_fingerprint_sha256")
        ),
        sa.UniqueConstraint("serial_hex", name=op.f("uq_device_certificates_serial_hex")),
    )
    op.create_index(
        "ix_device_certificates_device_active",
        "device_certificates",
        ["device_id", "revoked_at", "not_after"],
        unique=False,
    )
    op.create_index(
        op.f("ix_device_certificates_project_id"),
        "device_certificates",
        ["project_id"],
        unique=False,
    )
    op.create_index(
        "ix_device_certificates_revoked_at",
        "device_certificates",
        ["revoked_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_device_certificates_revoked_at", table_name="device_certificates")
    op.drop_index(op.f("ix_device_certificates_project_id"), table_name="device_certificates")
    op.drop_index("ix_device_certificates_device_active", table_name="device_certificates")
    op.drop_table("device_certificates")
