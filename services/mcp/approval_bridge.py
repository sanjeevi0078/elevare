"""
HITL over stateless HTTP MCP (Sprint 6)
=======================================
`McpApprovalBridge` is the interceptor's `interrupt_fn` for MCP calls. It never blocks:

  no approval row yet / PENDING -> create-or-get the PENDING row (idempotent on
                                   (tenant_id, mcp_run_id, idempotency_key)), raise
                                   McpApprovalPending -> tool result APPROVAL_REQUIRED
  APPROVED                      -> verify request_hash == sha256(current args); mismatch raises
                                   McpApprovalConflict (fail closed, audited) BEFORE any executor
  REJECTED / EXPIRED            -> {"approved": False} -> interceptor records `rejected`

Raising out of `interrupt_fn` is the same contract a LangGraph GraphInterrupt uses: the keyed
policy decision is persisted, nothing executes, and the identical re-call replays the decision
(no new audit row, no second rate-limit count).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from sqlalchemy.orm import Session

from models.durable_models import ApprovalRequest
from services.approval_service import ApprovalService
from services.policy_engine import args_sha256

DECISION_ENDPOINT = "/api/v1/agent/approvals/{approval_id}/decision"


class McpApprovalPending(Exception):
    def __init__(self, approval: ApprovalRequest) -> None:
        super().__init__(f"approval {approval.id} is {approval.status}")
        self.approval_id = approval.id
        self.status = approval.status


class McpApprovalConflict(Exception):
    """The arguments being executed are not the arguments the human approved."""

    def __init__(self, approval: ApprovalRequest, current_hash: str) -> None:
        super().__init__(f"approval {approval.id} request_hash mismatch")
        self.approval_id = approval.id
        self.expected_hash = approval.request_hash
        self.current_hash = current_hash


class McpApprovalBridge:
    def __init__(self, *, tenant_id: str, actor_id: int, mcp_run_id: str,
                 session_factory: Callable[[], Session]) -> None:
        self.tenant_id = tenant_id
        self.actor_id = actor_id
        self.mcp_run_id = mcp_run_id
        self.session_factory = session_factory
        self.approval_id: Optional[str] = None

    def __call__(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        args = dict(payload.get("args") or {})
        key = str(payload.get("idempotency_key") or "")
        current_hash = args_sha256(args)
        with self.session_factory() as db:
            approval = ApprovalService.get_for_mcp(
                db, tenant_id=self.tenant_id, mcp_run_id=self.mcp_run_id, idempotency_key=key
            )
            if approval is None:
                approval = ApprovalService.create_or_get_pending_mcp(
                    db, tenant_id=self.tenant_id, mcp_run_id=self.mcp_run_id, tool_name=str(payload["tool_name"]),
                    args=args, idempotency_key=key, requested_by=self.actor_id,
                )
            self.approval_id = approval.id
            # Bait-and-switch guard: checked for EVERY status, including the first post-approval
            # recall before the IdempotencyLedger has a row for this key.
            if approval.tool_name != payload.get("tool_name") or approval.request_hash != current_hash:
                raise McpApprovalConflict(approval, current_hash)
            if approval.status == "PENDING":
                raise McpApprovalPending(approval)
            if approval.status == "APPROVED":
                return {"approved": True, "approval_id": approval.id, "decided_by": approval.decided_by}
            return {"approved": False, "approval_id": approval.id,
                    "reason": approval.decision_reason or approval.status.lower()}
