"""Opt-in MicroSurface v1 HTTP UI tables (`device_surfaces`, `surface_actions`, `surface_idem`) (`UI-1`).

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-08

Adds three opt-in tables backing `FF_SURFACES_ENABLED=true` without altering any core OTA table:
- `device_surfaces`: current canonical MicroSurface v1 visual document + generation + visual ETag.
- `surface_actions`: device action inbox queued for outbound publisher drain and ack.
- `surface_idem`: per-device idempotency ledger consulted before generation checks.

**This file is a CRITICAL.md path** ("Alembic migrations — irreversible schema/data
changes"), so `downgrade()` reverses `upgrade()` cleanly.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023"
down_revision: str | Sequence[str] | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "device_surfaces",
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("gen", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("etag", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("refresh_s", sa.Integer(), server_default=sa.text("900"), nullable=False),
        sa.Column("ui_readonly", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "source_protocol",
            sa.Text(),
            server_default=sa.text("'micro_surface'"),
            nullable=False,
        ),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("gen >= 1", name=op.f("ck_device_surfaces_gen_positive")),
        sa.CheckConstraint(
            "etag ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_device_surfaces_etag_format"),
        ),
        sa.CheckConstraint(
            "refresh_s >= 10 AND refresh_s <= 86400",
            name=op.f("ck_device_surfaces_refresh_s_range"),
        ),
        sa.CheckConstraint(
            "source_protocol IN ('micro_surface', 'a2ui_v08', 'a2ui_v10')",
            name=op.f("ck_device_surfaces_source_protocol"),
        ),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.device_id"],
            name=op.f("fk_device_surfaces_device_id_devices"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_device_surfaces_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("device_id", name=op.f("pk_device_surfaces")),
    )
    op.create_index(
        op.f("ix_device_surfaces_project_id"),
        "device_surfaces",
        ["project_id"],
        unique=False,
    )

    op.create_table(
        "surface_actions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("idem_key", sa.Text(), nullable=False),
        sa.Column("gen", sa.BigInteger(), nullable=False),
        sa.Column("verb", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("acked_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("acked_by", sa.Text(), nullable=True),
        sa.CheckConstraint("gen >= 1", name=op.f("ck_surface_actions_gen_positive")),
        sa.CheckConstraint(
            "verb IN ('refresh', 'done', 'snooze', 'ack', 'view')",
            name=op.f("ck_surface_actions_verb_allowed"),
        ),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.device_id"],
            name=op.f("fk_surface_actions_device_id_devices"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_surface_actions_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_surface_actions")),
        sa.UniqueConstraint(
            "device_id",
            "idem_key",
            name=op.f("uq_surface_actions_device_id_idem_key"),
        ),
    )
    op.create_index(
        "ix_surface_actions_device_inbox",
        "surface_actions",
        ["device_id", "acked_at", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_surface_actions_project_inbox",
        "surface_actions",
        ["project_id", "acked_at", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_surface_actions_acked_created",
        "surface_actions",
        ["acked_at", "created_at"],
        unique=False,
    )

    op.create_table(
        "surface_idem",
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("idem_key", sa.Text(), nullable=False),
        sa.Column("action_id", sa.Uuid(), nullable=False),
        sa.Column("gen", sa.BigInteger(), nullable=False),
        sa.Column("verb", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("gen >= 1", name=op.f("ck_surface_idem_gen_positive")),
        sa.ForeignKeyConstraint(
            ["action_id"],
            ["surface_actions.id"],
            name=op.f("fk_surface_idem_action_id_surface_actions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.device_id"],
            name=op.f("fk_surface_idem_device_id_devices"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("device_id", "idem_key", name=op.f("pk_surface_idem")),
    )
    op.create_index(
        "ix_surface_idem_created_at",
        "surface_idem",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_surface_idem_action_id",
        "surface_idem",
        ["action_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema — exact reverse of upgrade()."""
    op.drop_index("ix_surface_idem_action_id", table_name="surface_idem")
    op.drop_index("ix_surface_idem_created_at", table_name="surface_idem")
    op.drop_table("surface_idem")
    op.drop_index("ix_surface_actions_acked_created", table_name="surface_actions")
    op.drop_index("ix_surface_actions_project_inbox", table_name="surface_actions")
    op.drop_index("ix_surface_actions_device_inbox", table_name="surface_actions")
    op.drop_table("surface_actions")
    op.drop_index(op.f("ix_device_surfaces_project_id"), table_name="device_surfaces")
    op.drop_table("device_surfaces")
