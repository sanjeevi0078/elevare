"""
Persistent HITL Approval Service (Atomic Single-Decision & Tenant-Isolated)
===========================================================================
Manages `approval_requests` rows created OUTSIDE LangGraph nodes after native
`interrupt()` pauses, guaranteeing:
- Idempotent creation on `(tenant_id, run_id, idempotency_key)` (safe across node replays)
- Atomic single-decision transition via `UPDATE ... WHERE id=:id AND tenant_id=:tid AND status='PENDING' RETURNING *`
- Clear 404 (wrong tenant or missing) vs 409 (already decided) separation
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Literal, Optional

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from config import settings
from exceptions import AuthorizationError, ConflictError, NotFoundError
from models.durable_models import ApprovalRequest
from services.model_gateway import scrub_pii
from services.policy_engine import args_sha256


def _sanitize_args(args: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively scrub PII/secrets from approval preview arguments."""
    cleaned: Dict[str, Any] = {}
    for k, v in (args or {}).items():
        if isinstance(v, str):
            cleaned[k] = scrub_pii(v)[:1000]
        elif isinstance(v, dict):
            cleaned[k] = _sanitize_args(v)
        elif isinstance(v, list):
            cleaned[k] = [scrub_pii(x)[:500] if isinstance(x, str) else x for x in v[:20]]
        else:
            cleaned[k] = v
    return cleaned


class ApprovalService:
    """PostgreSQL repository for HITL approval requests."""

    @staticmethod
    def create_or_get_pending(
        db: Session,
        *,
        tenant_id: str,
        thread_id: str,
        run_id: str,
        tool_name: str,
        args: Dict[str, Any],
        idempotency_key: str,
        requested_by: int,
    ) -> ApprovalRequest:
        """Idempotently persist a PENDING approval request outside the LangGraph node."""
        new_id = str(uuid.uuid4())
        sanitized = _sanitize_args(args)

        db.execute(
            text(
                """
                INSERT INTO approval_requests (
                    id, tenant_id, thread_id, run_id, source, tool_name,
                    sanitized_args, request_hash, idempotency_key, status, requested_by, created_at
                )
                VALUES (
                    :id, :tenant_id, :thread_id, :run_id, 'agent_graph', :tool_name,
                    CAST(:sanitized_args AS jsonb), :request_hash, :idempotency_key, 'PENDING',
                    :requested_by, NOW()
                )
                ON CONFLICT (tenant_id, run_id, idempotency_key) DO NOTHING
                """
            ),
            {
                "id": new_id,
                "tenant_id": tenant_id,
                "thread_id": thread_id,
                "run_id": run_id,
                "tool_name": tool_name,
                "sanitized_args": json.dumps(sanitized, default=str),
                "request_hash": args_sha256(args or {}),
                "idempotency_key": idempotency_key,
                "requested_by": requested_by,
            },
        )
        db.commit()

        row = db.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.tenant_id == tenant_id,
                ApprovalRequest.run_id == run_id,
                ApprovalRequest.idempotency_key == idempotency_key,
            )
        )
        assert row is not None
        return row

    @staticmethod
    def create_or_get_pending_mcp(
        db: Session,
        *,
        tenant_id: str,
        mcp_run_id: str,
        tool_name: str,
        args: Dict[str, Any],
        idempotency_key: str,
        requested_by: int,
    ) -> ApprovalRequest:
        """Idempotently persist a PENDING approval for a stateless MCP `tools/call` (Sprint 6).

        Keyed on `(tenant_id, mcp_run_id, idempotency_key) WHERE source='mcp'`; a re-call before
        the decision returns the SAME row. `request_hash` pins the exact arguments approved.
        """
        db.execute(
            text(
                """
                INSERT INTO approval_requests (
                    id, tenant_id, thread_id, run_id, source, mcp_run_id, tool_name,
                    sanitized_args, request_hash, idempotency_key, status, requested_by, created_at
                )
                VALUES (
                    :id, :tenant_id, NULL, NULL, 'mcp', :mcp_run_id, :tool_name,
                    CAST(:sanitized_args AS jsonb), :request_hash, :idempotency_key, 'PENDING',
                    :requested_by, NOW()
                )
                ON CONFLICT (tenant_id, mcp_run_id, idempotency_key) WHERE source = 'mcp' DO NOTHING
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "tenant_id": tenant_id,
                "mcp_run_id": mcp_run_id,
                "tool_name": tool_name,
                "sanitized_args": json.dumps(_sanitize_args(args), default=str),
                "request_hash": args_sha256(args or {}),
                "idempotency_key": idempotency_key,
                "requested_by": requested_by,
            },
        )
        db.commit()
        row = ApprovalService.get_for_mcp(
            db, tenant_id=tenant_id, mcp_run_id=mcp_run_id, idempotency_key=idempotency_key
        )
        assert row is not None
        return row

    @staticmethod
    def get_for_mcp(
        db: Session, *, tenant_id: str, mcp_run_id: str, idempotency_key: str
    ) -> Optional[ApprovalRequest]:
        return db.scalar(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.tenant_id == tenant_id,
                ApprovalRequest.source == "mcp",
                ApprovalRequest.mcp_run_id == mcp_run_id,
                ApprovalRequest.idempotency_key == idempotency_key,
            )
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def list_for_tenant(
        db: Session,
        *,
        tenant_id: str,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[ApprovalRequest]:
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.tenant_id == tenant_id)
            .order_by(ApprovalRequest.created_at.desc())
            .limit(min(limit, 200))
        )
        if status:
            stmt = stmt.where(ApprovalRequest.status == status.upper())
        return list(db.scalars(stmt).all())

    @staticmethod
    def get_for_tenant(
        db: Session, *, approval_id: str, tenant_id: str
    ) -> Optional[ApprovalRequest]:
        return db.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.tenant_id == tenant_id,
            )
        )

    @staticmethod
    def record_decision(
        db: Session,
        *,
        approval_id: str,
        tenant_id: str,
        decided_by: int,
        decision: Literal["approve", "reject"],
        reason: Optional[str] = None,
    ) -> ApprovalRequest:
        """Atomically transition PENDING -> APPROVED | REJECTED in a single SQL UPDATE.

        - Returns updated row if transitioned cleanly.
        - Raises 404 NotFoundError if missing OR owned by a different tenant.
        - Raises 409 ConflictError if already decided (blocks concurrent double-click resumes).
        """
        new_status = "APPROVED" if decision == "approve" else "REJECTED"
        if settings.HITL_REQUIRE_DISTINCT_APPROVER:
            pending = db.scalar(
                select(ApprovalRequest).where(
                    ApprovalRequest.id == approval_id,
                    ApprovalRequest.tenant_id == tenant_id,
                )
            )
            if pending is not None and pending.status == "PENDING" and pending.requested_by == decided_by:
                raise AuthorizationError(
                    message="HITL_REQUIRE_DISTINCT_APPROVER is enabled: the requester cannot decide their own approval"
                )

        updated = db.execute(
            text(
                """
                UPDATE approval_requests
                SET status = :new_status,
                    decided_by = :decided_by,
                    decision_reason = :reason,
                    decided_at = NOW()
                WHERE id = :approval_id
                  AND tenant_id = :tenant_id
                  AND status = 'PENDING'
                RETURNING id
                """
            ),
            {
                "new_status": new_status,
                "decided_by": decided_by,
                "reason": reason,
                "approval_id": approval_id,
                "tenant_id": tenant_id,
            },
        ).fetchone()

        if updated is not None:
            db.commit()
            row = db.get(ApprovalRequest, approval_id)
            assert row is not None
            return row

        # 0 rows updated — distinguish 404 (wrong tenant or missing) vs 409 (already decided)
        existing = db.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.tenant_id == tenant_id,
            )
        )
        if existing is None:
            raise NotFoundError(
                message="Approval request not found",
                resource_type="approval_request",
                resource_id=approval_id,
            )

        raise ConflictError(
            message=f"Approval request has already been decided (status={existing.status})",
            details={
                "approval_id": approval_id,
                "current_status": existing.status,
            },
        )
