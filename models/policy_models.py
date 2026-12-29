"""
Policy-as-Code audit model (Sprint 5)
=====================================
`policy_decisions` is an append-only audit log of every deterministic policy decision.

- Rate limits count rows with `counts_toward_rate_limit = TRUE` (admitted calls only).
- Tier-2 calls carry `(run_id, idempotency_key)`; a partial UNIQUE index on
  `(tenant_id, run_id, idempotency_key)` makes the LangGraph `Command(resume=...)` replay of
  an interrupted node reuse the original decision instead of inserting / re-counting.
- A trigger forbids DELETE and any UPDATE except setting `resolution` / `resolved_at` once.
- No FK to `tenants`: audit history must outlive tenant rows.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    DDL,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db.database import Base


class PolicyDecisionRecord(Base):
    __tablename__ = "policy_decisions"
    __table_args__ = (
        CheckConstraint("effect IN ('allow', 'deny', 'require_approval')", name="ck_policy_decisions_effect"),
        CheckConstraint(
            "resolution IS NULL OR resolution IN ('approved', 'rejected', 'executed', 'failed')",
            name="ck_policy_decisions_resolution",
        ),
        Index(
            "uq_policy_decisions_tenant_run_key",
            "tenant_id", "run_id", "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL AND run_id IS NOT NULL"),
        ),
        Index("ix_policy_decisions_rate", "tenant_id", "actor_id", "tool_name", "created_at"),
        Index("ix_policy_decisions_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    actor_role: Mapped[str] = mapped_column(String(32), nullable=False)
    run_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    node: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    args_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    effect: Mapped[str] = mapped_column(String(20), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(80), nullable=False)
    reasons: Mapped[List[Any]] = mapped_column(JSONB, nullable=False, default=list)
    error_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(40), nullable=False)
    counts_toward_rate_limit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    resolution: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        server_default=text("NOW()"),
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "tenant_id": self.tenant_id, "actor_id": self.actor_id, "actor_role": self.actor_role,
            "run_id": self.run_id, "node": self.node, "tool_name": self.tool_name,
            "idempotency_key": self.idempotency_key, "args_sha256": self.args_sha256, "effect": self.effect,
            "rule_id": self.rule_id, "reasons": self.reasons, "error_code": self.error_code,
            "policy_version": self.policy_version, "counts_toward_rate_limit": self.counts_toward_rate_limit,
            "resolution": self.resolution,
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# Same append-only trigger as migration 20261229_04, installed when the table is created via
# `Base.metadata.create_all` (test bootstrap) so both schema paths enforce it.
APPEND_ONLY_FUNCTION_SQL = """
        CREATE OR REPLACE FUNCTION policy_decisions_append_only() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'policy_decisions is append-only (DELETE forbidden)';
            END IF;
            IF (NEW.id, NEW.tenant_id, NEW.actor_id, NEW.actor_role, NEW.run_id, NEW.node, NEW.tool_name,
                NEW.idempotency_key, NEW.args_sha256, NEW.effect, NEW.rule_id, NEW.reasons, NEW.error_code,
                NEW.policy_version, NEW.counts_toward_rate_limit, NEW.created_at)
               IS DISTINCT FROM
               (OLD.id, OLD.tenant_id, OLD.actor_id, OLD.actor_role, OLD.run_id, OLD.node, OLD.tool_name,
                OLD.idempotency_key, OLD.args_sha256, OLD.effect, OLD.rule_id, OLD.reasons, OLD.error_code,
                OLD.policy_version, OLD.counts_toward_rate_limit, OLD.created_at) THEN
                RAISE EXCEPTION 'policy_decisions is append-only (only resolution may change)';
            END IF;
            IF OLD.resolution IN ('rejected', 'executed', 'failed') AND NEW.resolution IS DISTINCT FROM OLD.resolution THEN
                RAISE EXCEPTION 'policy_decisions resolution % is final', OLD.resolution;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
"""
APPEND_ONLY_TRIGGER_SQL = """
        CREATE TRIGGER trg_policy_decisions_append_only
        BEFORE UPDATE OR DELETE ON policy_decisions
        FOR EACH ROW EXECUTE FUNCTION policy_decisions_append_only();
"""
event.listen(PolicyDecisionRecord.__table__, "after_create", DDL(APPEND_ONLY_FUNCTION_SQL.replace("%", "%%")))
event.listen(PolicyDecisionRecord.__table__, "after_create", DDL(APPEND_ONLY_TRIGGER_SQL))
