"""
Durable Execution, Transactional Idempotency & Persistent HITL Models (PostgreSQL)
===================================================================================
Tables:
- `agent_runs`: Durable workflow run tracking (QUEUED -> RUNNING -> AWAITING_APPROVAL -> COMPLETED/FAILED/DEAD_LETTERED)
- `agent_run_events`: Append-only event log for reconnect-safe SSE replay (`Last-Event-ID`)
- `idempotency_keys`: Transactional idempotency ledger with unique `(tenant_id, idempotency_key)` & stale-lease recovery
- `approval_requests`: Persistent HITL approvals tied to LangGraph native `interrupt()` pauses
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db.database import Base


class AgentRun(Base):
    """Durable workflow job record backing async Redis Streams execution and SSE replay."""

    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'AWAITING_APPROVAL', 'COMPLETED', 'FAILED', 'DEAD_LETTERED')",
            name="ck_agent_runs_status_valid",
        ),
        Index("ix_agent_runs_tenant_status", "tenant_id", "status"),
        Index("ix_agent_runs_tenant_thread", "tenant_id", "thread_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    team_id: Mapped[str] = mapped_column(String(255), nullable=False)
    raw_idea: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="QUEUED", server_default="QUEUED"
    )
    current_node: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    result_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AgentRunEvent(Base):
    """Append-only event log enabling reconnect-safe SSE replay via `Last-Event-ID`."""

    __tablename__ = "agent_run_events"
    __table_args__ = (
        Index("ix_agent_run_events_run_id_id", "run_id", "id"),
        Index("ix_agent_run_events_tenant_run", "tenant_id", "run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    node_name: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    payload: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )


class IdempotencyRecord(Base):
    """Transactional idempotency ledger preventing duplicate mutating side effects."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_idempotency_tenant_key"),
        CheckConstraint(
            "status IN ('IN_PROGRESS', 'COMPLETED', 'FAILED')",
            name="ck_idempotency_status_valid",
        ),
        Index("ix_idempotency_expires_at", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="IN_PROGRESS", server_default="IN_PROGRESS"
    )
    response_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ApprovalRequest(Base):
    """Persistent HITL approval artifact created outside LangGraph nodes after `interrupt()`."""

    __tablename__ = "approval_requests"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "run_id",
            "idempotency_key",
            name="uq_approval_tenant_run_idempotency",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED')",
            name="ck_approval_status_valid",
        ),
        CheckConstraint("source IN ('agent_graph', 'mcp')", name="ck_approval_source_valid"),
        # Sprint 6: graph approvals keep their durable run + thread; MCP approvals have neither
        # (stateless HTTP) and are keyed on the caller-supplied run id + the request hash instead.
        CheckConstraint(
            "(source = 'agent_graph' AND run_id IS NOT NULL AND thread_id IS NOT NULL AND mcp_run_id IS NULL)"
            " OR (source = 'mcp' AND run_id IS NULL AND mcp_run_id IS NOT NULL AND request_hash IS NOT NULL)",
            name="ck_approval_source_shape",
        ),
        Index("ix_approval_tenant_status", "tenant_id", "status"),
        Index(
            "uq_approval_tenant_mcp_run_key",
            "tenant_id",
            "mcp_run_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("source = 'mcp'"),
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    thread_id: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    run_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True, nullable=True
    )
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="agent_graph", server_default="agent_graph"
    )
    mcp_run_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # SHA-256 of the canonical tool arguments the human saw (services.policy_engine.args_sha256).
    request_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    sanitized_args: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="PENDING", server_default="PENDING"
    )
    decision_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    requested_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    decided_by: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )
    decided_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
