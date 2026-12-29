"""
Autonomous Agent API (JWT-Authenticated, Durable Execution & Persistent HITL)
=============================================================================
Exposes:
- Legacy synchronous/SSE endpoints (`/invoke`, `/invoke/stream`, `/invoke-simple`)
- Durable Redis Streams async runs (`POST /runs`, `GET /runs/{run_id}`,
  reconnect-safe `GET /runs/{run_id}/stream` supporting `Last-Event-ID` & `after_event_id`)
- Persistent HITL approval endpoints (`GET /approvals`, `POST /approvals/{approval_id}/decision`)
  with atomic single-decision transitions and native LangGraph `Command(resume=...)`
- Delimiter-safe tenant thread scoping (`scope_thread_id` rejects `:` in `conversation_id`).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, List, Literal, Optional

import redis
from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile, status
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse

from config import settings
from db.database import get_sync_db
from exceptions import (
    BusinessLogicError,
    ElevareException,
    ExternalServiceError,
    NotFoundError,
    ValidationError as ElevareValidationError,
)
from models.durable_models import AgentRun, AgentRunEvent, ApprovalRequest
from security import Principal, get_current_principal, scope_room_to_tenant
from services.agent_workflow import app as workflow_app, create_durable_workflow
from services.approval_service import ApprovalService
from services.checkpointer import (
    assert_thread_belongs_to_tenant,
    get_checkpointer_manager,
    scope_thread_id,
)
from workers.agent_worker import (
    append_run_event,
    apply_graph_outcome,
    enqueue_agent_run,
    enqueue_resume_run,
)

# Legacy in-memory fallback retained only for stateless `/invoke` compatibility
CONVERSATIONS: dict[str, dict] = {}

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["Autonomous Agent"])


def get_redis():
    """Return Redis client for durable job stream enqueueing."""
    return redis.from_url(settings.REDIS_URL, decode_responses=True)


# ============================================================================
# REQUEST/RESPONSE MODELS (Strict Pydantic v2 with extra="forbid")
# ============================================================================


class AgentInvokeRequest(BaseModel):
    """Request model for invoking the autonomous agent workflow."""

    raw_idea: str = Field(
        ...,
        description="The raw, natural language description of the startup idea",
        min_length=10,
        max_length=5000,
        examples=["A mobile app that helps freelancers track time and generate invoices"],
    )
    conversation_id: str = Field(
        default="default",
        min_length=1,
        max_length=128,
        description="Unique ID for the user's conversation session",
    )
    team_id: str = Field(
        default="default",
        min_length=1,
        max_length=128,
        description="Team identifier for real-time collaboration and notifications",
    )
    stream: bool = Field(
        default=True,
        description="Whether to stream results in real-time via SSE",
    )

    model_config = ConfigDict(extra="forbid")


class AgentRunCreateRequest(BaseModel):
    """Request model for enqueueing a durable async agent run via Redis Streams."""

    raw_idea: str = Field(..., min_length=10, max_length=5000)
    conversation_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    team_id: str = Field(default="default", min_length=1, max_length=128)

    model_config = ConfigDict(extra="forbid")


class ApprovalDecisionRequest(BaseModel):
    """Strict HITL decision schema rejecting unexpected fields."""

    decision: Literal["approve", "reject"]
    reason: Optional[str] = Field(default=None, max_length=500)
    async_resume: bool = Field(
        default=False,
        description="When true, enqueue resume onto Redis Streams worker instead of resuming inline.",
    )

    model_config = ConfigDict(extra="forbid")


class AgentStatusResponse(BaseModel):
    """Response model for agent status."""

    status: str
    available_agents: list[str]
    version: str


def _scoped_conversation_key(tenant_id: str, conversation_id: str) -> str:
    return scope_thread_id(tenant_id, conversation_id)


def _tool_risk(tool_name: str) -> Dict[str, Any]:
    """Registry risk metadata for the operator console (unknown tools are shown as unknown)."""
    from contracts.tools import TOOL_REGISTRY

    spec = TOOL_REGISTRY.get(tool_name)
    if spec is None:
        return {"risk_tier": "unknown", "requires_hitl": True, "tool_version": None}
    return {"risk_tier": spec.annotations.risk_tier.value, "requires_hitl": bool(spec.annotations.requires_hitl),
            "tool_version": spec.version}


def _serialize_approval(approval: ApprovalRequest) -> Dict[str, Any]:
    return {
        "id": approval.id,
        "tenant_id": approval.tenant_id,
        "thread_id": approval.thread_id,
        "run_id": approval.run_id,
        "source": approval.source,
        "mcp_run_id": approval.mcp_run_id,
        "request_hash": approval.request_hash,
        "tool_name": approval.tool_name,
        **_tool_risk(approval.tool_name),
        "sanitized_args": approval.sanitized_args,
        "idempotency_key": approval.idempotency_key,
        "status": approval.status,
        "decision_reason": approval.decision_reason,
        "requested_by": approval.requested_by,
        "decided_by": approval.decided_by,
        "created_at": approval.created_at.isoformat() if approval.created_at else None,
        "decided_at": approval.decided_at.isoformat() if approval.decided_at else None,
    }


def _build_initial_state(
    raw_idea: str,
    *,
    tenant_id: str,
    actor_id: int,
    scoped_team_id: str,
) -> dict:
    return {
        "raw_idea": raw_idea,
        "tenant_id": tenant_id,
        "actor_id": actor_id,
        "team_id": scoped_team_id,
        "hitl_enabled": False,
        "messages": [],
        "validation_profile": {},
        "dimensions": {},
        "dimension_explanations": {},
        "domain": [],
        "domain_confidence": 0.0,
        "overall_score": 0.0,
        "cofounder_matches": [],
        "market_insights": {},
        "funding_report": "",
        "legal_report": "",
        "final_report": "",
        "approval_outcome": {},
        "next_action": "start",
    }


# ============================================================================
# DURABLE EXECUTION & HITL ENDPOINTS (SPRINT 3)
# ============================================================================


@router.post("/runs", status_code=status.HTTP_202_ACCEPTED)
async def create_durable_agent_run(
    request: AgentRunCreateRequest,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Create a durable PostgreSQL `AgentRun` and enqueue execution onto Redis Streams."""
    conversation_id = request.conversation_id or f"conv-{uuid.uuid4().hex[:12]}"
    thread_id = scope_thread_id(principal.tenant_id, conversation_id)
    scoped_team = scope_room_to_tenant(principal.tenant_id, request.team_id)

    run = AgentRun(
        id=str(uuid.uuid4()),
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        conversation_id=conversation_id,
        thread_id=thread_id,
        team_id=scoped_team,
        raw_idea=request.raw_idea,
        status="QUEUED",
        current_node="queued",
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    append_run_event(
        db,
        run_id=run.id,
        tenant_id=principal.tenant_id,
        event_type="run_queued",
        node_name="queued",
        payload={
            "conversation_id": run.conversation_id,
            "thread_id": run.thread_id,
            "status": run.status,
        },
    )

    stream_msg_id = enqueue_agent_run(
        get_redis(),
        run_id=run.id,
        tenant_id=principal.tenant_id,
        thread_id=run.thread_id,
        user_id=principal.user_id,
    )

    return {
        "run_id": run.id,
        "status": run.status,
        "tenant_id": run.tenant_id,
        "conversation_id": run.conversation_id,
        "thread_id": run.thread_id,
        "stream_message_id": stream_msg_id,
    }


@router.get("/runs/{run_id}")
async def get_durable_agent_run(
    run_id: str,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Fetch durable run state and any associated HITL approval requests (tenant-isolated)."""
    run = db.scalar(
        select(AgentRun).where(
            AgentRun.id == run_id,
            AgentRun.tenant_id == principal.tenant_id,
        )
    )
    if run is None:
        raise NotFoundError(
            message="Agent run not found",
            resource_type="agent_run",
            resource_id=run_id,
        )

    approvals = list(
        db.scalars(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.run_id == run.id,
                ApprovalRequest.tenant_id == principal.tenant_id,
            )
            .order_by(ApprovalRequest.created_at.asc())
        ).all()
    )

    return {
        "run_id": run.id,
        "tenant_id": run.tenant_id,
        "user_id": run.user_id,
        "conversation_id": run.conversation_id,
        "thread_id": run.thread_id,
        "status": run.status,
        "current_node": run.current_node,
        "retry_count": run.retry_count,
        "result_payload": run.result_payload,
        "error_message": run.error_message,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "approvals": [_serialize_approval(a) for a in approvals],
    }


@router.get("/runs/{run_id}/stream")
async def stream_durable_agent_run(
    run_id: str,
    after_event_id: Optional[int] = Query(default=None, ge=0),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Reconnect-safe SSE endpoint replaying only unseen events (`Last-Event-ID` / `after_event_id`)."""
    run = db.scalar(
        select(AgentRun).where(
            AgentRun.id == run_id,
            AgentRun.tenant_id == principal.tenant_id,
        )
    )
    if run is None:
        raise NotFoundError(
            message="Agent run not found",
            resource_type="agent_run",
            resource_id=run_id,
        )

    cursor = 0
    if after_event_id is not None:
        cursor = after_event_id
    elif last_event_id is not None and last_event_id.strip() != "":
        try:
            cursor = int(last_event_id.strip())
            if cursor < 0:
                raise ValueError("negative cursor")
        except ValueError:
            raise ElevareValidationError(
                message="Invalid Last-Event-ID header; expected non-negative integer"
            )

    events = list(
        db.scalars(
            select(AgentRunEvent)
            .where(
                AgentRunEvent.run_id == run.id,
                AgentRunEvent.tenant_id == principal.tenant_id,
                AgentRunEvent.id > cursor,
            )
            .order_by(AgentRunEvent.id.asc())
        ).all()
    )

    serialized_frames: List[Dict[str, str]] = [
        {
            "id": str(ev.id),
            "event": ev.event_type,
            "data": json.dumps(
                {
                    "id": ev.id,
                    "run_id": ev.run_id,
                    "event_type": ev.event_type,
                    "node_name": ev.node_name,
                    "payload": ev.payload,
                    "created_at": ev.created_at.isoformat() if ev.created_at else None,
                }
            ),
        }
        for ev in events
    ]

    async def _event_gen() -> AsyncGenerator[dict, None]:
        for frame in serialized_frames:
            yield frame

    return EventSourceResponse(_event_gen(), media_type="text/event-stream")


@router.get("/approvals")
async def list_pending_approvals(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """List HITL approval requests strictly inside the caller's tenant workspace."""
    rows = ApprovalService.list_for_tenant(
        db,
        tenant_id=principal.tenant_id,
        status=status_filter,
        limit=limit,
    )
    return {"approvals": [_serialize_approval(r) for r in rows]}


@router.post("/approvals/{approval_id}/decision")
async def decide_approval_request(
    approval_id: str,
    request: ApprovalDecisionRequest,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Atomically approve or reject a paused HITL tool call and resume LangGraph via Command(resume=...)."""
    approval = ApprovalService.record_decision(
        db,
        approval_id=approval_id,
        tenant_id=principal.tenant_id,
        decided_by=principal.user_id,
        decision=request.decision,
        reason=request.reason,
    )
    if approval.source == "mcp":
        # Stateless MCP call: there is no LangGraph checkpoint to resume. The MCP client repeats
        # the identical tools/call; the interceptor replays the keyed decision and the
        # IdempotencyLedger executes it at most once (request_hash must still match).
        return {
            "approval": _serialize_approval(approval),
            "run_id": None,
            "mcp_run_id": approval.mcp_run_id,
            "run_status": None,
            "resume_mode": "mcp_recall",
            "instructions": (
                "Repeat the identical MCP tools/call (same arguments, _meta.run_id and _meta.idempotency_key)."
                if approval.status == "APPROVED" else "Rejected: the MCP call will not execute."
            ),
        }
    assert_thread_belongs_to_tenant(principal.tenant_id, approval.thread_id)

    run = db.scalar(
        select(AgentRun).where(
            AgentRun.id == approval.run_id,
            AgentRun.tenant_id == principal.tenant_id,
        )
    )
    if run is None:
        raise NotFoundError(
            message="Associated agent run not found",
            resource_type="agent_run",
            resource_id=approval.run_id,
        )

    append_run_event(
        db,
        run_id=run.id,
        tenant_id=principal.tenant_id,
        event_type="approval_decided",
        node_name="dispatch_notifications",
        payload={
            "approval_id": approval.id,
            "decision": request.decision,
            "status": approval.status,
            "decided_by": principal.user_id,
            "reason": request.reason,
        },
    )

    if request.async_resume:
        run.status = "QUEUED"
        run.updated_at = datetime.now(timezone.utc)
        db.commit()
        msg_id = enqueue_resume_run(
            get_redis(),
            run_id=run.id,
            tenant_id=principal.tenant_id,
            thread_id=approval.thread_id,
            user_id=run.user_id,
            approval_id=approval.id,
            decision=request.decision,
            decided_by=principal.user_id,
            reason=request.reason,
        )
        return {
            "approval": _serialize_approval(approval),
            "run_id": run.id,
            "run_status": run.status,
            "resume_mode": "async_stream",
            "stream_message_id": msg_id,
        }

    # Inline resume directly via PostgreSQL AsyncPostgresSaver + Command(resume=...)
    cp_mgr = get_checkpointer_manager()
    saver = await cp_mgr.open()
    durable_graph = create_durable_workflow(saver, include_hitl_gate=True)

    run.status = "RUNNING"
    run.updated_at = datetime.now(timezone.utc)
    db.commit()

    resume_payload = {
        "approved": request.decision == "approve",
        "approval_id": approval.id,
        "decided_by": principal.user_id,
        "reason": request.reason,
    }
    result = await durable_graph.ainvoke(
        Command(resume=resume_payload),
        config={"configurable": {"thread_id": approval.thread_id}},
    )
    final_status, _ = apply_graph_outcome(db, run=run, result=result)

    return {
        "approval": _serialize_approval(approval),
        "run_id": run.id,
        "run_status": final_status,
        "resume_mode": "inline",
        "result_payload": run.result_payload,
    }


# ============================================================================
# LEGACY / INTERACTIVE ENDPOINTS (TENANT-SCOPED & DELIMITER-SAFE)
# ============================================================================


# ============================================================================
# TIERED MEMORY & ARTIFACTS (tenant-scoped; founders see only their own memories)
# ============================================================================


class MemoryCreateRequest(BaseModel):
    """Founder-authored preference / feedback correction stored as episodic memory."""

    summary: str = Field(..., min_length=5, max_length=4000)
    memory_type: Literal["founder_preference", "feedback"] = Field(default="founder_preference")
    ttl_seconds: Optional[int] = Field(default=None, ge=60, le=60 * 60 * 24 * 365)

    model_config = ConfigDict(extra="forbid")


def _memory_owner_filter(principal: Principal) -> Optional[int]:
    """Admins manage the whole tenant; founders only their own memories."""
    return None if principal.is_admin else principal.user_id


@router.get("/memory")
async def list_episodic_memories(
    q: Optional[str] = Query(default=None, min_length=2, max_length=500),
    k: int = Query(default=10, ge=1, le=50),
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """List (or hybrid-search with `q`) the caller's episodic memories. Quarantined rows never surface."""
    from services.memory_store import EpisodicMemoryStore

    store = EpisodicMemoryStore()
    owner = _memory_owner_filter(principal)
    if q:
        hits = store.recall(db, tenant_id=principal.tenant_id, query=q, k=50)
        if owner is not None:
            allowed = {m.id for m in store.list(db, tenant_id=principal.tenant_id, user_id=owner, limit=500)}
            hits = [h for h in hits if h.citation_id in allowed]
        return {
            "query": q,
            "results": [
                {"memory_id": h.citation_id, "summary": h.content, "memory_type": h.source, "score": h.score}
                for h in hits[:k]
            ],
        }
    records = store.list(db, tenant_id=principal.tenant_id, user_id=owner, limit=k)
    return {"results": [r.model_dump(mode="json") for r in records]}


@router.post("/memory", status_code=status.HTTP_201_CREATED)
async def create_episodic_memory(
    request: MemoryCreateRequest,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Store a founder preference / feedback memory (injection-scanned; flagged text is quarantined)."""
    from services.memory_store import EpisodicMemoryStore

    record = EpisodicMemoryStore().remember(
        db,
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        summary=request.summary,
        memory_type=request.memory_type,
        ttl_seconds=request.ttl_seconds,
    )
    return record.model_dump(mode="json")


@router.delete("/memory/{memory_id}")
async def delete_episodic_memory(
    memory_id: str,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Hard-delete (purge) one memory. Returns 404 for missing, foreign-tenant, or other users' memories."""
    from services.memory_store import EpisodicMemoryStore

    deleted = EpisodicMemoryStore().delete(
        db,
        tenant_id=principal.tenant_id,
        memory_id=memory_id,
        user_id=_memory_owner_filter(principal),
    )
    if not deleted:
        raise NotFoundError(message="Memory not found", resource_type="memory", resource_id=memory_id)
    return {"success": True, "memory_id": memory_id, "purged": True}


CITATION_VERIFY_MAX_CHARS = 50_000
CITATION_VERIFY_MAX_IDS = 100


class CitationVerifyRequest(BaseModel):
    """Verify `[cit:...]` provenance in an answer against the caller's tenant knowledge base."""

    answer: str = Field(..., min_length=1, max_length=CITATION_VERIFY_MAX_CHARS)
    allowed_citation_ids: Optional[List[str]] = Field(
        default=None, max_length=CITATION_VERIFY_MAX_IDS,
        description="The exact retrieval set the answer was generated from. Omitted: every "
                    "non-quarantined chunk of the caller's tenant counts as allowed.",
    )
    require_citation: bool = False
    model_config = ConfigDict(extra="forbid")


@router.post("/citations/verify")
async def verify_answer_citations(
    request: CitationVerifyRequest,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Citation & provenance inspector. Content is only ever returned for the caller's own
    tenant: ids owned by another tenant are reported as `cross_tenant` with no excerpt."""
    from models.memory_models import KnowledgeChunk
    from services.hybrid_retriever import verify_citations_against_db
    from services.prompt_injection import extract_citation_ids

    cited = list(dict.fromkeys(extract_citation_ids(request.answer)))
    if len(cited) > CITATION_VERIFY_MAX_IDS:
        raise ElevareValidationError(message=f"answer cites more than {CITATION_VERIFY_MAX_IDS} sources")
    own = {
        c.citation_id: c
        for c in db.scalars(
            select(KnowledgeChunk).where(
                KnowledgeChunk.tenant_id == principal.tenant_id,
                KnowledgeChunk.citation_id.in_(cited or [""]),
            )
        )
    }
    if request.allowed_citation_ids is not None:
        allowed = [c for c in request.allowed_citation_ids if c not in own or not own[c].quarantined]
    else:
        allowed = [cid for cid, c in own.items() if not c.quarantined]
    result = verify_citations_against_db(db, tenant_id=principal.tenant_id, answer=request.answer,
                                         allowed_citation_ids=allowed, require_citation=request.require_citation)
    quarantined = [cid for cid in cited if cid in own and own[cid].quarantined]
    details = []
    for cid in cited:
        chunk = own.get(cid)
        status_ = ("quarantined" if cid in quarantined else "valid" if cid in result.valid
                   else "cross_tenant" if cid in result.cross_tenant else "fabricated")
        details.append({
            "citation_id": cid,
            "status": status_,
            "source": chunk.source_name if chunk else None,
            "document_id": chunk.document_id if chunk else None,
            "injection_flag": bool(chunk.injection_flag) if chunk else None,
            "excerpt": chunk.content[:280] if chunk and not chunk.quarantined else None,
        })
    return {
        "ok": result.ok and not quarantined,
        "cited": cited,
        "valid": [c for c in result.valid if c not in quarantined],
        "fabricated": [c for c in result.fabricated if c not in quarantined],
        "cross_tenant": result.cross_tenant,
        "quarantined": quarantined,
        "uncited_answer": result.uncited_answer,
        "citations": details,
    }


@router.post("/artifacts/pdf", status_code=status.HTTP_201_CREATED)
async def upload_pdf_artifact(
    file: UploadFile = File(...),
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Store an uploaded PDF as a tenant-scoped artifact for `extract_document_text`.

    The bytes are never parsed in the API process; extraction runs only in the sandbox.
    """
    from config import settings as app_settings
    from services.artifact_store import ArtifactStore

    max_bytes = int(app_settings.UPLOAD_MAX_SIZE_MB) * 1024 * 1024
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail=f"PDF exceeds the {app_settings.UPLOAD_MAX_SIZE_MB} MB limit")
    try:
        ref = ArtifactStore().put_pdf(
            db, tenant_id=principal.tenant_id, data=data, filename=file.filename or "upload.pdf"
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"artifact_id": ref.artifact_id, "size_bytes": ref.size_bytes, "deduplicated": ref.deduplicated}


@router.get("/artifacts/{artifact_id}")
async def get_artifact(
    artifact_id: str,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Dereference an `[artifact:<id>]` pointer within the caller's tenant only."""
    from services.artifact_store import ArtifactStore

    artifact = ArtifactStore().get(db, tenant_id=principal.tenant_id, artifact_id=artifact_id)
    if artifact is None:
        raise NotFoundError(message="Artifact not found", resource_type="artifact", resource_id=artifact_id)
    return artifact.model_dump(mode="json")


@router.get("/status", response_model=AgentStatusResponse)
async def get_agent_status(
    _principal: Principal = Depends(get_current_principal),
):
    """Get the status and capabilities of the autonomous agent system."""
    return AgentStatusResponse(
        status="active",
        available_agents=[
            "idea_validation_agent",
            "dimensional_analysis_agent",
            "team_building_agent",
            "funding_analysis_agent",
            "legal_compliance_agent",
            "recommendation_agent",
            "hitl_notification_gate",
        ],
        version="3.0.0-sprint3",
    )


@router.post("/invoke")
async def invoke_agent_workflow(
    request: AgentInvokeRequest,
    principal: Principal = Depends(get_current_principal),
):
    """Invoke the tenant-scoped autonomous agent workflow."""
    try:
        if not request.raw_idea or len(request.raw_idea.strip()) < 10:
            raise HTTPException(
                status_code=400,
                detail="Idea description must be at least 10 characters",
            )

        scoped_team = scope_room_to_tenant(principal.tenant_id, request.team_id)
        scoped_conv = _scoped_conversation_key(principal.tenant_id, request.conversation_id)

        initial_state = _build_initial_state(
            request.raw_idea,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            scoped_team_id=scoped_team,
        )

        config = {"configurable": {"thread_id": scoped_conv}}

        if request.stream:
            return EventSourceResponse(
                stream_workflow_events(initial_state, config),
                media_type="text/event-stream",
            )

        final_state = await execute_workflow(initial_state, config)

        msgs = []
        for m in final_state.get("messages", []):
            try:
                role = getattr(m, "type", None) or (
                    "ai" if m.__class__.__name__.startswith("AI") else "user"
                )
                content = getattr(m, "content", "")
                msgs.append({"role": role, "content": content})
            except Exception:
                pass
        CONVERSATIONS[scoped_conv] = {
            "tenant_id": principal.tenant_id,
            "user_id": principal.user_id,
            "messages": msgs,
        }

        return {
            "status": "completed",
            "conversation_id": request.conversation_id,
            "tenant_id": principal.tenant_id,
            "final_report": final_state.get("final_report", ""),
            "validation_profile": final_state.get("validation_profile", {}),
            "dimensions": final_state.get("dimensions", {}),
            "dimension_explanations": final_state.get("dimension_explanations", {}),
            "domain": final_state.get("domain", []),
            "domain_confidence": final_state.get("domain_confidence", 0.0),
            "overall_score": final_state.get("overall_score", 0.0),
            "cofounder_matches": final_state.get("cofounder_matches", []),
            "funding_report": final_state.get("funding_report", ""),
            "legal_report": final_state.get("legal_report", ""),
        }

    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.exception("Error invoking agent workflow")
        raise HTTPException(status_code=500, detail=f"Workflow execution failed: {str(e)}")


@router.get("/invoke/stream")
async def invoke_agent_workflow_stream(
    raw_idea: str,
    conversation_id: str = "default",
    team_id: str = "default",
    principal: Principal = Depends(get_current_principal),
):
    """Browser-friendly SSE endpoint for EventSource (JWT-authenticated)."""
    try:
        if not raw_idea or len(raw_idea.strip()) < 10:
            raise BusinessLogicError(message="Idea description must be at least 10 characters")

        scoped_team = scope_room_to_tenant(principal.tenant_id, team_id)
        scoped_conv = _scoped_conversation_key(principal.tenant_id, conversation_id)

        initial_state = _build_initial_state(
            raw_idea,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            scoped_team_id=scoped_team,
        )
        config = {"configurable": {"thread_id": scoped_conv}}

        return EventSourceResponse(
            stream_workflow_events(initial_state, config),
            media_type="text/event-stream",
        )
    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.error(f"Error invoking agent workflow (GET stream): {e}", exc_info=True)
        raise ExternalServiceError(
            service_name="Agent Workflow",
            message="Workflow execution failed",
            original_error=e,
        )


async def stream_workflow_events(
    initial_state: dict, config: dict
) -> AsyncGenerator[dict, None]:
    """Stream workflow execution events in real-time."""
    try:
        yield {
            "event": "workflow_started",
            "data": json.dumps(
                {
                    "status": "started",
                    "conversation_id": config["configurable"]["thread_id"],
                    "idea": initial_state["raw_idea"][:100] + "...",
                }
            ),
        }

        async for event in workflow_app.astream_events(
            initial_state, config=config, version="v1"
        ):
            event_type = event.get("event", "unknown")
            event_data = event.get("data", {})

            if event_type in [
                "on_chain_start",
                "on_chain_end",
                "on_tool_start",
                "on_tool_end",
            ]:
                yield {
                    "event": event_type,
                    "data": json.dumps(
                        {
                            "type": event_type,
                            "name": event.get("name", ""),
                            "data": str(event_data)[:500],
                        }
                    ),
                }

        yield {
            "event": "workflow_completed",
            "data": json.dumps({"status": "completed"}),
        }

    except Exception as e:
        logger.exception("Error streaming workflow events")
        yield {"event": "error", "data": json.dumps({"error": str(e)})}


async def execute_workflow(initial_state: dict, config: dict) -> dict:
    """Execute the workflow without streaming and return the final state."""
    return await workflow_app.ainvoke(initial_state, config=config)


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Return conversation history strictly inside the caller's tenant namespace (durable Postgres first)."""
    scoped_conv = _scoped_conversation_key(principal.tenant_id, conversation_id)

    durable_run = db.scalar(
        select(AgentRun)
        .where(
            AgentRun.tenant_id == principal.tenant_id,
            AgentRun.thread_id == scoped_conv,
        )
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    if durable_run is not None and isinstance(durable_run.result_payload, dict):
        msgs = durable_run.result_payload.get("messages") or []
        if msgs:
            return {"messages": msgs, "run_id": durable_run.id, "status": durable_run.status}

    payload = CONVERSATIONS.get(scoped_conv)
    if not payload:
        return {"messages": []}
    return {"messages": payload.get("messages", [])}


@router.post("/invoke-simple")
async def invoke_simple(
    request: AgentInvokeRequest,
    principal: Principal = Depends(get_current_principal),
):
    """Simplified endpoint returning just the final report."""
    try:
        scoped_team = scope_room_to_tenant(principal.tenant_id, request.team_id)
        scoped_conv = _scoped_conversation_key(principal.tenant_id, request.conversation_id)

        initial_state = _build_initial_state(
            request.raw_idea,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            scoped_team_id=scoped_team,
        )
        config = {"configurable": {"thread_id": scoped_conv}}

        final_state = await execute_workflow(initial_state, config)

        return {
            "idea": request.raw_idea,
            "tenant_id": principal.tenant_id,
            "report": final_state.get("final_report", "Analysis in progress..."),
            "overall_score": final_state.get("overall_score", 0.0),
        }

    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.error(f"Error in simple invoke: {e}", exc_info=True)
        raise ExternalServiceError(
            service_name="Agent Workflow",
            message="Analysis failed",
            original_error=e,
        )
