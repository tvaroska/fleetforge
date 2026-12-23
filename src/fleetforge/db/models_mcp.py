"""Opt-in MCP `2026-07-28` operator adapter ORM models (`P-2`).

Stores single-use `SEP-2322` MRTR confirmation nonces (`mcp_mrtr_nonces`) and
`SEP-2663` async task state machines (`mcp_tasks`). Core OTA routes never read or
write these tables when `FF_MCP_ENABLED=false`.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Text, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from fleetforge.db.base import Base
from fleetforge.db.models_core import TimestampTZ


class McpMrtrNonce(Base):
    """Single-use `SEP-2322` MRTR confirmation nonce ledger for atomic replay prevention."""

    __tablename__ = "mcp_mrtr_nonces"
    __table_args__ = (CheckConstraint("args_sha256 ~ '^[0-9a-f]{64}$'", name="args_sha256_format"),)

    jti: Mapped[str] = mapped_column(Text, primary_key=True)
    token_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    tool_name: Mapped[str] = mapped_column(Text, nullable=False)
    args_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    consumed_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[dt.datetime] = mapped_column(TimestampTZ, nullable=False, index=True)


class McpTask(Base):
    """Persisted `SEP-2663` async MCP task (`io.modelcontextprotocol/tasks`)."""

    __tablename__ = "mcp_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('working', 'input_required', 'completed', 'failed', 'cancelled')",
            name="status_allowed",
        ),
        CheckConstraint("args_sha256 ~ '^[0-9a-f]{64}$'", name="args_sha256_format"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    owner_token_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    owner_subject: Mapped[str] = mapped_column(Text, nullable=False)
    tool_name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    status_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    args_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    args_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    request_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_requests: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    rollout_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    poll_interval_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("2000")
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        TimestampTZ, nullable=False, server_default=text("now()"), onupdate=text("now()")
    )
    expires_at: Mapped[dt.datetime] = mapped_column(TimestampTZ, nullable=False, index=True)
