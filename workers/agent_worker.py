"""
Redis Streams Durable Agent Worker + Dead-Letter Queue (DLQ)
============================================================
Decouples long-running LangGraph workflows from HTTP API workers:
- Consumes jobs via Redis Streams consumer groups (`XGROUP CREATE ... MKSTREAM`,
  `XREADGROUP`, `XAUTOCLAIM`, `XACK`).
- Runs PostgreSQL-checkpointed `AsyncPostgresSaver` workflows.
- Inspects native LangGraph `__interrupt__` OUTSIDE nodes and persists `PENDING`
  `approval_requests` rows via `ApprovalService.create_or_get_pending` (idempotent
  unique guard on `(tenant_id, run_id, idempotency_key)`).
- Tracks retry counts per job; after `AGENT_JOB_MAX_RETRIES`, routes poison jobs
  to `elevare:agent_jobs:dlq` (`DEAD_LETTERED`) and ACKs the original message.
- Exposes deterministic `await worker.process_one_batch()` for unit/integration tests.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import redis
from langgraph.types import Command
from sqlalchemy.orm import Session

from config import settings
from db.database import SessionLocal
from models.durable_models import AgentRun, AgentRunEvent, ApprovalRequest

# Register every ORM table on Base.metadata before the first flush. Started on its own
# (`python -m workers.agent_worker`, as docker-compose does), this process otherwise never imports the
# `tenants`/`users` tables, and every job failed with NoReferencedTableError on agent_runs.user_id.
import models.memory_models  # noqa: E402,F401
import models.policy_models  # noqa: E402,F401
import models.user_models  # noqa: E402,F401
from services.agent_workflow import create_durable_workflow
from services.approval_service import ApprovalService
from services.checkpointer import CheckpointerManager, assert_thread_belongs_to_tenant

logger = logging.getLogger(__name__)


# =============================================================================
# SHARED EVENT LOG, STREAM PRODUCERS & INTERRUPT PERSISTENCE HELPERS
# =============================================================================


def append_run_event(
    db: Session,
    *,
    run_id: str,
    tenant_id: str,
    event_type: str,
    node_name: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> AgentRunEvent:
    """Append an ordered, tenant-scoped event for reconnect-safe SSE replay."""
    ev = AgentRunEvent(
        run_id=run_id,
        tenant_id=tenant_id,
        event_type=event_type,
        node_name=node_name,
        payload=payload or {},
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def enqueue_agent_run(
    redis_client: Any,
    *,
    run_id: str,
    tenant_id: str,
    thread_id: str,
    user_id: int,
    attempt: int = 0,
    stream_key: Optional[str] = None,
) -> str:
    """Enqueue an async workflow start job onto Redis Streams."""
    key = stream_key or settings.AGENT_STREAM_KEY
    msg_id = redis_client.xadd(
        key,
        {
            "job_type": "start",
            "run_id": run_id,
            "tenant_id": tenant_id,
            "thread_id": thread_id,
            "user_id": str(user_id),
            "attempt": str(attempt),
        },
    )
    return msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)


def enqueue_resume_run(
    redis_client: Any,
    *,
    run_id: str,
    tenant_id: str,
    thread_id: str,
    user_id: int,
    approval_id: str,
    decision: str,
    decided_by: int,
    reason: Optional[str] = None,
    attempt: int = 0,
    stream_key: Optional[str] = None,
) -> str:
    """Enqueue a HITL resume job (`Command(resume=...)`) onto Redis Streams."""
    key = stream_key or settings.AGENT_STREAM_KEY
    msg_id = redis_client.xadd(
        key,
        {
            "job_type": "resume",
            "run_id": run_id,
            "tenant_id": tenant_id,
            "thread_id": thread_id,
            "user_id": str(user_id),
            "approval_id": approval_id,
            "decision": decision,
            "decided_by": str(decided_by),
            "reason": reason or "",
            "attempt": str(attempt),
        },
    )
    return msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)


def build_durable_initial_state(run: AgentRun) -> Dict[str, Any]:
    """Build JSON/msgpack-serializable initial LangGraph state for a durable HITL run."""
    return {
        "raw_idea": run.raw_idea,
        "tenant_id": run.tenant_id,
        "actor_id": run.user_id,
        "team_id": run.team_id,
        "run_id": run.id,
        "hitl_enabled": True,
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


def extract_interrupt_payloads(result: Any) -> List[Dict[str, Any]]:
    """Extract normalized dict payloads from LangGraph's `__interrupt__` output."""
    if not isinstance(result, dict):
        return []
    raw_interrupts = result.get("__interrupt__")
    if not raw_interrupts:
        return []
    items = raw_interrupts if isinstance(raw_interrupts, (list, tuple)) else [raw_interrupts]
    normalized: List[Dict[str, Any]] = []
    for item in items:
        val = getattr(item, "value", item)
        if isinstance(val, dict):
            normalized.append(val)
        else:
            normalized.append({"value": val})
    return normalized


def serialize_workflow_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """Convert LangGraph state dict into clean JSONB-serializable run output."""
    serialized_msgs: List[Dict[str, str]] = []
    for msg in result.get("messages") or []:
        role = getattr(msg, "type", None) or (
            "ai" if msg.__class__.__name__.startswith("AI") else "user"
        )
        content = getattr(msg, "content", "")
        serialized_msgs.append({"role": str(role), "content": str(content)})

    return {
        "final_report": result.get("final_report", ""),
        "validation_profile": result.get("validation_profile", {}),
        "dimensions": result.get("dimensions", {}),
        "dimension_explanations": result.get("dimension_explanations", {}),
        "domain": result.get("domain", []),
        "domain_confidence": result.get("domain_confidence", 0.0),
        "overall_score": result.get("overall_score", 0.0),
        "cofounder_matches": result.get("cofounder_matches", []),
        "funding_report": result.get("funding_report", ""),
        "legal_report": result.get("legal_report", ""),
        "approval_outcome": result.get("approval_outcome", {}),
        "messages": serialized_msgs,
    }


def apply_graph_outcome(
    db: Session,
    *,
    run: AgentRun,
    result: Dict[str, Any],
) -> Tuple[str, List[ApprovalRequest]]:
    """Inspect graph output OUTSIDE nodes: persist HITL approvals on interrupt or finalize run."""
    interrupts = extract_interrupt_payloads(result)
    now = datetime.now(timezone.utc)

    if interrupts:
        created_approvals: List[ApprovalRequest] = []
        for idx, payload in enumerate(interrupts):
            tool_name = str(payload.get("tool_name") or "unknown_tool")
            args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            idempotency_key = str(
                payload.get("idempotency_key") or f"hitl-{run.id}-{tool_name}-{idx}"
            )
            approval = ApprovalService.create_or_get_pending(
                db,
                tenant_id=run.tenant_id,
                thread_id=run.thread_id,
                run_id=run.id,
                tool_name=tool_name,
                args=args,
                idempotency_key=idempotency_key,
                requested_by=run.user_id,
            )
            created_approvals.append(approval)
            append_run_event(
                db,
                run_id=run.id,
                tenant_id=run.tenant_id,
                event_type="approval_requested",
                node_name="dispatch_notifications",
                payload={
                    "approval_id": approval.id,
                    "tool_name": approval.tool_name,
                    "idempotency_key": approval.idempotency_key,
                    "sanitized_args": approval.sanitized_args,
                    "status": approval.status,
                },
            )

        run.status = "AWAITING_APPROVAL"
        run.current_node = "dispatch_notifications"
        run.result_payload = serialize_workflow_result(result)
        run.updated_at = now
        db.commit()
        db.refresh(run)
        return "AWAITING_APPROVAL", created_approvals

    serialized = serialize_workflow_result(result)
    run.status = "COMPLETED"
    run.current_node = "completed"
    run.result_payload = serialized
    run.error_message = None
    run.updated_at = now
    run.completed_at = now
    db.commit()
    db.refresh(run)

    append_run_event(
        db,
        run_id=run.id,
        tenant_id=run.tenant_id,
        event_type="workflow_completed",
        node_name="completed",
        payload={
            "status": "COMPLETED",
            "overall_score": serialized.get("overall_score", 0.0),
            "approval_outcome": serialized.get("approval_outcome", {}),
        },
    )
    return "COMPLETED", []


# =============================================================================
# REDIS STREAMS WORKER
# =============================================================================


def _decode_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _decode_fields(raw_fields: Dict[Any, Any]) -> Dict[str, str]:
    return {_decode_str(k): _decode_str(v) for k, v in (raw_fields or {}).items()}


class AgentStreamWorker:
    """Durable Redis Streams consumer-group worker with retries and DLQ routing."""

    def __init__(
        self,
        *,
        redis_client: Any,
        checkpointer: Any,
        session_factory: Callable[[], Session] = SessionLocal,
        graph_factory: Optional[Callable[[Any], Any]] = None,
        stream_key: Optional[str] = None,
        consumer_group: Optional[str] = None,
        dlq_stream_key: Optional[str] = None,
        consumer_name: Optional[str] = None,
        max_retries: Optional[int] = None,
        claim_idle_ms: Optional[int] = None,
    ) -> None:
        self.redis = redis_client
        self.checkpointer = checkpointer
        self.session_factory = session_factory
        self.graph_factory = graph_factory or (
            lambda cp: create_durable_workflow(cp, include_hitl_gate=True)
        )
        self.stream_key = stream_key or settings.AGENT_STREAM_KEY
        self.consumer_group = consumer_group or settings.AGENT_CONSUMER_GROUP
        self.dlq_stream_key = dlq_stream_key or settings.AGENT_DLQ_STREAM_KEY
        self.consumer_name = consumer_name or f"worker-{socket.gethostname()}-{os.getpid()}"
        self.max_retries = max_retries if max_retries is not None else settings.AGENT_JOB_MAX_RETRIES
        self.claim_idle_ms = (
            claim_idle_ms if claim_idle_ms is not None else settings.AGENT_CLAIM_IDLE_MS
        )
        self._group_ready = False

    def ensure_group(self) -> None:
        if self._group_ready:
            return
        try:
            self.redis.xgroup_create(
                self.stream_key,
                self.consumer_group,
                id="0",
                mkstream=True,
            )
        except Exception as exc:
            if "BUSYGROUP" not in str(exc).upper():
                raise
        self._group_ready = True

    def _fetch_messages(self, *, count: int, block_ms: int) -> List[Tuple[str, Dict[str, str]]]:
        messages: List[Tuple[str, Dict[str, str]]] = []
        seen_ids: set[str] = set()

        # 1) Reclaim stale/crashed worker messages via XAUTOCLAIM
        if hasattr(self.redis, "xautoclaim"):
            try:
                claimed = self.redis.xautoclaim(
                    self.stream_key,
                    self.consumer_group,
                    self.consumer_name,
                    min_idle_time=self.claim_idle_ms,
                    start_id="0-0",
                    count=count,
                )
                claimed_entries = claimed[1] if isinstance(claimed, (list, tuple)) and len(claimed) >= 2 else []
                for msg_id, raw_fields in claimed_entries:
                    mid = _decode_str(msg_id)
                    if mid not in seen_ids:
                        seen_ids.add(mid)
                        messages.append((mid, _decode_fields(raw_fields)))
            except Exception as exc:
                logger.debug("XAUTOCLAIM skipped: %s", exc)

        # 2) Read fresh messages via XREADGROUP
        remaining = max(0, count - len(messages))
        if remaining > 0:
            read_resp = self.redis.xreadgroup(
                self.consumer_group,
                self.consumer_name,
                {self.stream_key: ">"},
                count=remaining,
                block=block_ms,
            )
            if read_resp:
                for _stream_name, entries in read_resp:
                    for msg_id, raw_fields in entries:
                        mid = _decode_str(msg_id)
                        if mid not in seen_ids:
                            seen_ids.add(mid)
                            messages.append((mid, _decode_fields(raw_fields)))

        return messages

    async def process_one_batch(self, *, count: int = 10, block_ms: int = 10) -> int:
        """Process a single bounded batch deterministically (ideal for tests and loop ticks)."""
        self.ensure_group()
        batch = self._fetch_messages(count=count, block_ms=block_ms)
        for msg_id, fields in batch:
            await self._handle_message(msg_id, fields)
        return len(batch)

    async def _handle_message(self, msg_id: str, fields: Dict[str, str]) -> None:
        job_type = fields.get("job_type", "start")
        run_id = fields.get("run_id", "")
        tenant_id = fields.get("tenant_id", "")
        attempt = int(fields.get("attempt", "0") or 0)

        with self.session_factory() as db:
            run = db.get(AgentRun, run_id) if run_id else None
            if run is None or run.tenant_id != tenant_id:
                logger.warning(
                    "Discarding orphan or cross-tenant stream job msg_id=%s run_id=%s",
                    msg_id,
                    run_id,
                )
                self.redis.xack(self.stream_key, self.consumer_group, msg_id)
                return

            assert_thread_belongs_to_tenant(run.tenant_id, run.thread_id)

            run.status = "RUNNING"
            run.updated_at = datetime.now(timezone.utc)
            db.commit()

            append_run_event(
                db,
                run_id=run.id,
                tenant_id=run.tenant_id,
                event_type="run_started" if job_type == "start" else "run_resumed",
                node_name="idea_validation" if job_type == "start" else "dispatch_notifications",
                payload={"attempt": attempt, "job_type": job_type, "stream_msg_id": msg_id},
            )

            try:
                durable_graph = self.graph_factory(self.checkpointer)
                config = {"configurable": {"thread_id": run.thread_id}}

                if job_type == "resume":
                    approved = fields.get("decision") == "approve"
                    resume_payload = {
                        "approved": approved,
                        "approval_id": fields.get("approval_id"),
                        "decided_by": int(fields.get("decided_by", "0") or 0),
                        "reason": fields.get("reason") or None,
                    }
                    result = await durable_graph.ainvoke(Command(resume=resume_payload), config=config)
                else:
                    initial_state = build_durable_initial_state(run)
                    result = await durable_graph.ainvoke(initial_state, config=config)

                apply_graph_outcome(db, run=run, result=result)
                self.redis.xack(self.stream_key, self.consumer_group, msg_id)

            except Exception as exc:
                next_attempt = attempt + 1
                run.retry_count = next_attempt
                run.error_message = str(exc)[:1000]
                run.updated_at = datetime.now(timezone.utc)

                if next_attempt < self.max_retries:
                    run.status = "QUEUED"
                    db.commit()
                    append_run_event(
                        db,
                        run_id=run.id,
                        tenant_id=run.tenant_id,
                        event_type="job_retry_scheduled",
                        payload={
                            "attempt": next_attempt,
                            "max_retries": self.max_retries,
                            "error": str(exc)[:300],
                        },
                    )
                    retry_fields = {**fields, "attempt": str(next_attempt)}
                    self.redis.xadd(self.stream_key, retry_fields)
                    self.redis.xack(self.stream_key, self.consumer_group, msg_id)
                else:
                    run.status = "DEAD_LETTERED"
                    run.completed_at = datetime.now(timezone.utc)
                    db.commit()
                    append_run_event(
                        db,
                        run_id=run.id,
                        tenant_id=run.tenant_id,
                        event_type="job_dead_lettered",
                        payload={
                            "attempts": next_attempt,
                            "dlq_stream": self.dlq_stream_key,
                            "error": str(exc)[:500],
                        },
                    )
                    dlq_fields = {
                        **fields,
                        "original_msg_id": msg_id,
                        "attempts": str(next_attempt),
                        "error": str(exc)[:500],
                        "failed_at": datetime.now(timezone.utc).isoformat(),
                    }
                    self.redis.xadd(self.dlq_stream_key, dlq_fields)
                    self.redis.xack(self.stream_key, self.consumer_group, msg_id)
                    logger.error(
                        "Job routed to DLQ %s after %d attempts (run_id=%s): %s",
                        self.dlq_stream_key,
                        next_attempt,
                        run.id,
                        exc,
                    )

    async def run_forever(self, *, stop_event: Optional[asyncio.Event] = None) -> None:
        """Continuous worker loop for the dedicated container process."""
        self.ensure_group()
        logger.info(
            "🚀 AgentStreamWorker listening on stream=%s group=%s consumer=%s",
            self.stream_key,
            self.consumer_group,
            self.consumer_name,
        )
        while stop_event is None or not stop_event.is_set():
            try:
                processed = await self.process_one_batch(count=10, block_ms=500)
                if processed == 0:
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Worker loop tick failed: %s", exc)
                await asyncio.sleep(1.0)


async def _main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)
    cp_mgr = CheckpointerManager()
    saver = await cp_mgr.open()
    try:
        worker = AgentStreamWorker(redis_client=redis_client, checkpointer=saver)
        await worker.run_forever(stop_event=stop_event)
    finally:
        await cp_mgr.close()
        redis_client.close()


if __name__ == "__main__":
    asyncio.run(_main())
