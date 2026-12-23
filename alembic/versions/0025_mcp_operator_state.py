"""Opt-in MCP `2026-07-28` operator tables (`mcp_mrtr_nonces`, `mcp_tasks`) (`P-2`).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-23

Adds two opt-in tables backing `FF_MCP_ENABLED=true` without altering any core OTA table:
- `mcp_mrtr_nonces`: single-use `SEP-2322` MRTR confirmation nonces.
- `mcp_tasks`: persisted `SEP-2663` async task state machines.

**This file is a CRITICAL.md path** ("Alembic migrations — irreversible schema/data
changes"), so `downgrade()` reverses `upgrade()` cleanly.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0025"
down_revision: str | Sequence[str] | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "mcp_mrtr_nonces",
        sa.Column("jti", sa.Text(), nullable=False),
        sa.Column("token_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("args_sha256", sa.Text(), nullable=False),
        sa.Column(
            "consumed_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.CheckConstraint(
            "args_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_mcp_mrtr_nonces_args_sha256_format"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_mcp_mrtr_nonces_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("jti", name=op.f("pk_mcp_mrtr_nonces")),
    )
    op.create_index(
        op.f("ix_mcp_mrtr_nonces_expires_at"),
        "mcp_mrtr_nonces",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "mcp_tasks",
        sa.Column(
            "task_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("owner_token_id", sa.Uuid(), nullable=False),
        sa.Column("owner_subject", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("status_message", sa.Text(), nullable=True),
        sa.Column("args_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("args_sha256", sa.Text(), nullable=False),
        sa.Column("request_state", sa.Text(), nullable=True),
        sa.Column("input_requests", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("result_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("rollout_ref", sa.Text(), nullable=True),
        sa.Column(
            "poll_interval_ms",
            sa.Integer(),
            server_default=sa.text("2000"),
            nullable=False,
        ),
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
        sa.Column("expires_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('working', 'input_required', 'completed', 'failed', 'cancelled')",
            name=op.f("ck_mcp_tasks_status_allowed"),
        ),
        sa.CheckConstraint(
            "args_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_mcp_tasks_args_sha256_format"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_mcp_tasks_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("task_id", name=op.f("pk_mcp_tasks")),
    )
    op.create_index(
        op.f("ix_mcp_tasks_project_id"),
        "mcp_tasks",
        ["project_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_mcp_tasks_expires_at"),
        "mcp_tasks",
        ["expires_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema — exact reverse of upgrade()."""
    op.drop_index(op.f("ix_mcp_tasks_expires_at"), table_name="mcp_tasks")
    op.drop_index(op.f("ix_mcp_tasks_project_id"), table_name="mcp_tasks")
    op.drop_table("mcp_tasks")
    op.drop_index(op.f("ix_mcp_mrtr_nonces_expires_at"), table_name="mcp_mrtr_nonces")
    op.drop_table("mcp_mrtr_nonces")
