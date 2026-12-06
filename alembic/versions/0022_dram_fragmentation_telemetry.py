"""DRAM fragmentation telemetry (`largest_free_block`) on devices and deploy policies (`F-2`).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-06

Adds:
- `devices.largest_free_block` (`BIGINT`, nullable) for `heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL)`.
- `deploy_policies.min_largest_free_block_bytes` (`BIGINT`, nullable) for cohort promotion gating.

**This file is a CRITICAL.md path** ("Alembic migrations — irreversible schema/data
changes"), so `downgrade()` reverses `upgrade()` cleanly.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("devices", sa.Column("largest_free_block", sa.BigInteger(), nullable=True))
    op.add_column(
        "deploy_policies",
        sa.Column("min_largest_free_block_bytes", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema — exact reverse of upgrade()."""
    op.drop_column("deploy_policies", "min_largest_free_block_bytes")
    op.drop_column("devices", "largest_free_block")
