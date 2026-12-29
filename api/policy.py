"""
Policy-as-Code admin API (Sprint 5)
===================================
Admin-only, tenant-scoped views over the deterministic tool policy:

- GET  /api/v1/admin/policy            effective policy document + version + sha256
- POST /api/v1/admin/policy/dry-run    evaluate a hypothetical call (no audit row, no execution)
- GET  /api/v1/admin/policy/decisions  this tenant's append-only policy_decisions audit log
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from contracts.policy import PolicyRequest
from db.database import get_sync_db
from models.policy_models import PolicyDecisionRecord
from security import Principal, require_role
from services.policy_engine import get_policy_engine
from services.tool_interceptor import DbPolicyFacts, PolicyAuditStore

router = APIRouter(prefix="/admin/policy", tags=["Admin - Policy"])


class DryRunRequest(BaseModel):
    tool_name: str = Field(..., min_length=1, max_length=100)
    args: Dict[str, Any] = Field(default_factory=dict)
    node: Optional[str] = Field(default="tool_router", max_length=80)
    run_id: Optional[str] = Field(default=None, max_length=128)
    actor_role: Optional[str] = Field(default=None, max_length=32)
    hitl_available: bool = True
    model_config = ConfigDict(extra="forbid")


@router.get("")
async def get_effective_policy(principal: Principal = Depends(require_role("admin"))):
    engine = get_policy_engine()
    return {
        "version": engine.version,
        "sha256": engine.source_sha256,
        "document": engine.document.model_dump(mode="json"),
    }


@router.post("/dry-run")
async def dry_run(
    body: DryRunRequest,
    principal: Principal = Depends(require_role("admin")),
    db: Session = Depends(get_sync_db),
):
    """Evaluate exactly as the interceptor would for the caller's tenant, without side effects."""
    engine = get_policy_engine()
    req = PolicyRequest(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=body.actor_role or principal.role,
        tool_name=body.tool_name,
        args=body.args,
        run_id=body.run_id,
        node=body.node,
        hitl_available=body.hitl_available,
    )
    decision = engine.evaluate(
        req,
        DbPolicyFacts(db),
        rate_counter=lambda p: PolicyAuditStore.count_admitted(
            db, tenant_id=req.tenant_id, actor_id=req.actor_id, tool_name=req.tool_name,
            window_seconds=p.rate_limit.window_seconds if p.rate_limit else 0,
        ),
    )
    return {"dry_run": True, "decision": decision.model_dump(mode="json")}


@router.get("/decisions")
async def list_decisions(
    principal: Principal = Depends(require_role("admin")),
    db: Session = Depends(get_sync_db),
    tool_name: Optional[str] = Query(default=None, max_length=100),
    effect: Optional[str] = Query(default=None, pattern="^(allow|deny|require_approval)$"),
    run_id: Optional[str] = Query(default=None, max_length=128),
    limit: int = Query(default=50, ge=1, le=200),
):
    stmt = (
        select(PolicyDecisionRecord)
        .where(PolicyDecisionRecord.tenant_id == principal.tenant_id)
        .order_by(PolicyDecisionRecord.created_at.desc())
        .limit(limit)
    )
    if tool_name:
        stmt = stmt.where(PolicyDecisionRecord.tool_name == tool_name)
    if effect:
        stmt = stmt.where(PolicyDecisionRecord.effect == effect)
    if run_id:
        stmt = stmt.where(PolicyDecisionRecord.run_id == run_id)
    rows = db.scalars(stmt).all()
    return {"decisions": [r.to_dict() for r in rows], "count": len(rows)}
