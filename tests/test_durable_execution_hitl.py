"""
Sprint 3 Verification Suite — Durable Execution, Idempotency, HITL & Redis Streams DLQ
=======================================================================================
Proves all 5 Sprint 3 architectural invariants + 5 distributed-systems safeguards
against a real PostgreSQL instance with AsyncPostgresSaver:
1. Real PostgreSQL AsyncPostgresSaver crash-recovery skips already-checkpointed nodes
   across fresh graph + pool instances; concurrent setup() serialized via advisory lock.
2. Delimiter-safe `scope_thread_id` rejects `:` in caller-supplied `conversation_id`
   and blocks cross-tenant checkpoint access.
3. Transactional `IdempotencyLedger` enforces at-most-once execution, 409 on mutated
   args (`request_hash` mismatch) or active `IN_PROGRESS`, and atomic single-SQL
   reclamation for `FAILED` and stale `IN_PROGRESS` leases.
4. Native LangGraph `interrupt()` pauses Tier-2 `send_team_notification` with zero
   unapproved broadcasts, persists `approval_requests` outside the node (zero replay
   duplicates), blocks cross-tenant approval (`404`), rejects extra fields (`422`),
   enforces atomic single-decision (`409` on double-click), and cleanly handles both
   `approve` (executes once) and `reject` (executes zero times) paths.
5. Reconnect-safe SSE (`Last-Event-ID` & `after_event_id`) replays strictly unseen
   events within tenant boundaries, and Redis Streams `AgentStreamWorker` retries
   poison jobs before routing to `elevare:agent_jobs:dlq` and reclaims idle jobs via
   `XAUTOCLAIM`.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from config import settings
from exceptions import AuthorizationError, ConflictError
from models.durable_models import AgentRun, ApprovalRequest
from services.agent_tools import execute_idempotent_tool
from services.agent_workflow import (
    create_durable_workflow,
    dimensional_analysis_node,
    final_report_node,
    funding_analysis_node,
    idea_validation_node,
    legal_compliance_node,
    team_building_node,
)
from services.checkpointer import (
    CheckpointerManager,
    assert_thread_belongs_to_tenant,
    postgres_checkpointer,
    scope_thread_id,
)
from services.idempotency import IdempotencyLedger
from workers.agent_worker import AgentStreamWorker


def _parse_sse_events(raw_body: str) -> List[Dict[str, Any]]:
    """Parse standard SSE response text into a list of {id, event, data} dicts."""
    events: List[Dict[str, Any]] = []
    current: Dict[str, Any] = {}
    for line in raw_body.splitlines():
        line = line.rstrip("\r")
        if not line:
            if current:
                if "data" in current:
                    try:
                        current["data"] = json.loads(current["data"])
                    except Exception:
                        pass
                events.append(current)
                current = {}
            continue
        if line.startswith("id:"):
            current["id"] = line.split(":", 1)[1].strip()
        elif line.startswith("event:"):
            current["event"] = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            current["data"] = line.split(":", 1)[1].strip()
    if current:
        if "data" in current:
            try:
                current["data"] = json.loads(current["data"])
            except Exception:
                pass
        events.append(current)
    return events


# =============================================================================
# 1. FAIL-CLOSED AUTH & DELIMITER-SAFE THREAD SCOPING
# =============================================================================


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/api/v1/agent/runs", {"raw_idea": "An AI treasury copilot for SMB CFOs"}),
        ("GET", "/api/v1/agent/runs/nonexistent-run", None),
        ("GET", "/api/v1/agent/runs/nonexistent-run/stream", None),
        ("GET", "/api/v1/agent/approvals", None),
        ("POST", "/api/v1/agent/approvals/nonexistent/decision", {"decision": "approve"}),
    ],
)
def test_sprint3_endpoints_fail_closed_401(client: TestClient, method: str, path: str, body):
    resp = client.request(method, path, json=body)
    assert resp.status_code == 401


def test_scope_thread_id_delimiter_guard_and_cross_tenant_block(
    client: TestClient, founder_auth, other_tenant_auth
):
    tid_a = founder_auth["tenant_id"]
    tid_b = other_tenant_auth["tenant_id"]

    assert scope_thread_id(tid_a, "conv-123") == f"{tid_a}:conv-123"
    assert_thread_belongs_to_tenant(tid_a, f"{tid_a}:conv-123")

    # Reject ':' inside caller-supplied conversation_id
    with pytest.raises(AuthorizationError):
        scope_thread_id(tid_b, f"{tid_a}:conv-123")

    # Cross-tenant thread assertion must fail closed
    with pytest.raises(AuthorizationError):
        assert_thread_belongs_to_tenant(tid_b, f"{tid_a}:conv-123")

    # HTTP boundary rejects ':' in conversation_id with 403
    forged_resp = client.post(
        "/api/v1/agent/runs",
        headers=other_tenant_auth["headers"],
        json={
            "raw_idea": "Attempting cross-tenant checkpoint prefix injection via colon",
            "conversation_id": f"{tid_a}:hijacked",
        },
    )
    assert forged_resp.status_code == 403


# =============================================================================
# 2. REAL POSTGRES AsyncPostgresSaver CRASH RECOVERY & ADVISORY-LOCKED SETUP
# =============================================================================


def test_concurrent_checkpointer_setup_with_advisory_lock(db_session):
    """Concurrent API + worker checkpointer setups serialize safely via pg_advisory_lock."""

    async def _run_concurrent_setup():
        mgr1 = CheckpointerManager()
        mgr2 = CheckpointerManager()
        try:
            s1, s2 = await asyncio.gather(mgr1.open(), mgr2.open())
            assert s1 is not None and s2 is not None
        finally:
            await asyncio.gather(mgr1.close(), mgr2.close())

    asyncio.run(_run_concurrent_setup())


def test_real_postgres_crash_recovery_skips_completed_nodes(
    db_session, founder_auth, mock_external_apis
):
    """Inject crash after Node 2, discard graph & pool, resume from Postgres checkpoint.

    Proves Nodes 1 & 2 are NOT re-executed (exact call count == 1), while Node 3
    retries and Nodes 4-6 complete cleanly.
    """
    call_counts = {
        "idea_validation": 0,
        "dimensional_analysis": 0,
        "team_building": 0,
        "funding_analysis": 0,
        "legal_compliance": 0,
        "final_report": 0,
    }
    crash_state = {"should_crash": True}

    def _make_overrides():
        async def _n1(state):
            call_counts["idea_validation"] += 1
            return await idea_validation_node(state)

        async def _n2(state):
            call_counts["dimensional_analysis"] += 1
            return await dimensional_analysis_node(state)

        async def _n3(state):
            call_counts["team_building"] += 1
            if crash_state["should_crash"]:
                crash_state["should_crash"] = False
                raise RuntimeError("Simulated SIGKILL worker crash inside Node 3")
            return await team_building_node(state)

        async def _n4(state):
            call_counts["funding_analysis"] += 1
            return await funding_analysis_node(state)

        async def _n5(state):
            call_counts["legal_compliance"] += 1
            return await legal_compliance_node(state)

        async def _n6(state):
            call_counts["final_report"] += 1
            return await final_report_node(state)

        return {
            "idea_validation": _n1,
            "dimensional_analysis": _n2,
            "team_building": _n3,
            "funding_analysis": _n4,
            "legal_compliance": _n5,
            "final_report": _n6,
        }

    thread_id = scope_thread_id(founder_auth["tenant_id"], "crash-recovery-thread")
    config = {"configurable": {"thread_id": thread_id}}
    initial_state = {
        "raw_idea": "An automated B2B fintech treasury reconciliation platform for SaaS CFOs",
        "tenant_id": founder_auth["tenant_id"],
        "actor_id": founder_auth["user"].id,
        "team_id": f"{founder_auth['tenant_id']}:crash-team",
        "run_id": "crash-run-001",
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

    async def _run_crash_then_resume():
        # Run 1: crashes during Node 3 after Nodes 1 & 2 checkpointed to PostgreSQL
        async with postgres_checkpointer() as saver_1:
            graph_1 = create_durable_workflow(
                saver_1,
                include_hitl_gate=False,
                node_overrides=_make_overrides(),
            )
            with pytest.raises(RuntimeError, match="Simulated SIGKILL"):
                await graph_1.ainvoke(initial_state, config=config)

        # Verify exact call counts at moment of crash
        assert call_counts["idea_validation"] == 1
        assert call_counts["dimensional_analysis"] == 1
        assert call_counts["team_building"] == 1
        assert call_counts["funding_analysis"] == 0

        # Run 2: brand-new connection pool + brand-new compiled graph resuming from checkpoint
        async with postgres_checkpointer() as saver_2:
            graph_2 = create_durable_workflow(
                saver_2,
                include_hitl_gate=False,
                node_overrides=_make_overrides(),
            )
            resumed_state = await graph_2.ainvoke(None, config=config)
            return resumed_state

    final_state = asyncio.run(_run_crash_then_resume())

    # Nodes 1 & 2 MUST NOT have been re-executed!
    assert call_counts["idea_validation"] == 1
    assert call_counts["dimensional_analysis"] == 1
    # Node 3 ran once before crash + once on resume; Nodes 4-6 ran once each
    assert call_counts["team_building"] == 2
    assert call_counts["funding_analysis"] == 1
    assert call_counts["legal_compliance"] == 1
    assert call_counts["final_report"] == 1
    assert final_state["final_report"]


# =============================================================================
# 3. TRANSACTIONAL IDEMPOTENCY LEDGER + STALE LEASE RECOVERY
# =============================================================================


def test_idempotency_ledger_at_most_once_conflict_and_stale_lease_reclamation(
    db_session, founder_auth, other_tenant_auth
):
    tid_a = founder_auth["tenant_id"]
    tid_b = other_tenant_auth["tenant_id"]
    ledger = IdempotencyLedger(ttl_seconds=3600, lease_seconds=60)

    side_effect_calls = 0

    async def _run_checks():
        nonlocal side_effect_calls
        args_v1 = {"team_id": f"{tid_a}:room-1", "message": "Ship it!", "idempotency_key": "idem-key-001"}

        async def _side_effect():
            nonlocal side_effect_calls
            side_effect_calls += 1
            return {"ok": True, "tool_name": "send_team_notification", "data": {"delivered": True}}

        # 1) First call executes side effect once and stores COMPLETED payload
        res1 = await execute_idempotent_tool(
            db_session,
            tenant_id=tid_a,
            idempotency_key="idem-key-001",
            tool_name="send_team_notification",
            args=args_v1,
            executor_coro_factory=_side_effect,
            ledger=ledger,
        )
        assert res1["ok"] is True
        assert side_effect_calls == 1

        # 2) Replay with identical key + identical args returns cached result WITHOUT re-executing
        res2 = await execute_idempotent_tool(
            db_session,
            tenant_id=tid_a,
            idempotency_key="idem-key-001",
            tool_name="send_team_notification",
            args=args_v1,
            executor_coro_factory=_side_effect,
            ledger=ledger,
        )
        assert res2 == res1
        assert side_effect_calls == 1

        # 3) Same key + mutated args MUST fail closed with 409 ConflictError
        mutated_args = {**args_v1, "message": "Tampered broadcast message!"}
        with pytest.raises(ConflictError) as exc_mismatch:
            await execute_idempotent_tool(
                db_session,
                tenant_id=tid_a,
                idempotency_key="idem-key-001",
                tool_name="send_team_notification",
                args=mutated_args,
                executor_coro_factory=_side_effect,
                ledger=ledger,
            )
        assert exc_mismatch.value.status_code == 409
        assert exc_mismatch.value.details["reason"] == "request_hash_mismatch"
        assert side_effect_calls == 1

        # 4) Tenant B using the same key string is isolated in its own namespace
        res_b = await execute_idempotent_tool(
            db_session,
            tenant_id=tid_b,
            idempotency_key="idem-key-001",
            tool_name="send_team_notification",
            args=args_v1,
            executor_coro_factory=_side_effect,
            ledger=ledger,
        )
        assert res_b["ok"] is True
        assert side_effect_calls == 2

        # 5) Active IN_PROGRESS lease raises 409 retryable conflict; stale lease is atomically reclaimed
        args_lease = {"team_id": f"{tid_a}:room-1", "message": "Lease test", "idempotency_key": "idem-lease-01"}
        acq = ledger.acquire(
            db_session,
            tenant_id=tid_a,
            idempotency_key="idem-lease-01",
            tool_name="send_team_notification",
            args=args_lease,
        )
        assert acq.acquired is True

        # Active lease -> 409 retryable
        with pytest.raises(ConflictError) as exc_inflight:
            ledger.acquire(
                db_session,
                tenant_id=tid_a,
                idempotency_key="idem-lease-01",
                tool_name="send_team_notification",
                args=args_lease,
            )
        assert exc_inflight.value.status_code == 409
        assert exc_inflight.value.details["retryable"] is True

        # Simulate worker SIGKILL by aging updated_at past lease_seconds -> atomic SQL reclaim succeeds
        db_session.execute(
            text(
                "UPDATE idempotency_keys "
                "SET updated_at = NOW() - INTERVAL '120 seconds' "
                "WHERE tenant_id = :tid AND idempotency_key = 'idem-lease-01'"
            ),
            {"tid": tid_a},
        )
        db_session.commit()

        reclaimed_res = await execute_idempotent_tool(
            db_session,
            tenant_id=tid_a,
            idempotency_key="idem-lease-01",
            tool_name="send_team_notification",
            args=args_lease,
            executor_coro_factory=_side_effect,
            ledger=ledger,
        )
        assert reclaimed_res["ok"] is True
        assert side_effect_calls == 3

        # 6) FAILED row is atomically reclaimed on retry
        args_fail = {"team_id": f"{tid_a}:room-1", "message": "Retry after fail", "idempotency_key": "idem-fail-01"}

        async def _boom():
            raise RuntimeError("Transient WS disconnect")

        with pytest.raises(RuntimeError, match="Transient WS disconnect"):
            await execute_idempotent_tool(
                db_session,
                tenant_id=tid_a,
                idempotency_key="idem-fail-01",
                tool_name="send_team_notification",
                args=args_fail,
                executor_coro_factory=_boom,
                ledger=ledger,
            )

        recovered = await execute_idempotent_tool(
            db_session,
            tenant_id=tid_a,
            idempotency_key="idem-fail-01",
            tool_name="send_team_notification",
            args=args_fail,
            executor_coro_factory=_side_effect,
            ledger=ledger,
        )
        assert recovered["ok"] is True
        assert side_effect_calls == 4

    asyncio.run(_run_checks())


# =============================================================================
# 4. NATIVE interrupt() HITL APPROVALS E2E (APPROVE, REJECT, 409, CROSS-TENANT 404)
# =============================================================================


def test_hitl_interrupt_approve_reject_double_decision_and_tenant_isolation(
    client: TestClient,
    db_session,
    mock_redis,
    founder_auth,
    other_tenant_auth,
    mocker,
):
    broadcast_spy = AsyncMock()
    mocker.patch("services.agent_tools.ws_manager.broadcast_message", broadcast_spy)
    mocker.patch("services.agent_workflow.manager.broadcast_message", broadcast_spy)

    # --- RUN 1: APPROVE PATH ---
    submit_resp = client.post(
        "/api/v1/agent/runs",
        headers=founder_auth["headers"],
        json={
            "raw_idea": "An automated B2B fintech treasury reconciliation platform for SaaS CFOs",
            "conversation_id": "hitl-approve-conv",
            "team_id": "founders-room",
        },
    )
    assert submit_resp.status_code == 202
    run_id = submit_resp.json()["run_id"]
    assert submit_resp.json()["status"] == "QUEUED"

    # Worker processes stream job up to native LangGraph interrupt() before Tier-2 tool
    async def _run_worker_once():
        async with postgres_checkpointer() as saver:
            worker = AgentStreamWorker(redis_client=mock_redis, checkpointer=saver)
            processed = await worker.process_one_batch()
            return processed

    assert asyncio.run(_run_worker_once()) == 1

    # ZERO external broadcasts before human approval!
    assert broadcast_spy.await_count == 0

    # Tenant A sees AWAITING_APPROVAL + 1 PENDING approval request
    run_resp = client.get(f"/api/v1/agent/runs/{run_id}", headers=founder_auth["headers"])
    assert run_resp.status_code == 200
    run_body = run_resp.json()
    assert run_body["status"] == "AWAITING_APPROVAL"
    assert len(run_body["approvals"]) == 1
    approval = run_body["approvals"][0]
    approval_id = approval["id"]
    assert approval["status"] == "PENDING"
    assert approval["tool_name"] == "send_team_notification"
    # Canonical `<run_id>:<tool_name>` key (identical to the SLM training data rule)
    assert approval["idempotency_key"] == f"{run_id}:send_team_notification"

    # Tenant B cannot read Tenant A's run, list approvals, or decide approval (404)
    assert client.get(f"/api/v1/agent/runs/{run_id}", headers=other_tenant_auth["headers"]).status_code == 404
    assert client.get("/api/v1/agent/approvals", headers=other_tenant_auth["headers"]).json()["approvals"] == []
    cross_decide = client.post(
        f"/api/v1/agent/approvals/{approval_id}/decision",
        headers=other_tenant_auth["headers"],
        json={"decision": "approve"},
    )
    assert cross_decide.status_code == 404

    # Strict schema check (extra="forbid" -> 422)
    bad_schema = client.post(
        f"/api/v1/agent/approvals/{approval_id}/decision",
        headers=founder_auth["headers"],
        json={"decision": "approve", "unexpected_field": "forged"},
    )
    assert bad_schema.status_code == 422

    # Tenant A approves -> resumes via Command(resume=...) -> executes external broadcast ONCE
    approve_resp = client.post(
        f"/api/v1/agent/approvals/{approval_id}/decision",
        headers=founder_auth["headers"],
        json={"decision": "approve", "reason": "Verified by founder"},
    )
    assert approve_resp.status_code == 200
    approve_body = approve_resp.json()
    assert approve_body["approval"]["status"] == "APPROVED"
    assert approve_body["approval"]["decided_by"] == founder_auth["user"].id
    assert approve_body["run_status"] == "COMPLETED"
    assert approve_body["result_payload"]["approval_outcome"]["executed"] is True
    assert broadcast_spy.await_count == 1

    # Duplicate decision (double-click) MUST return 409 Conflict and NOT re-execute broadcast
    dup_resp = client.post(
        f"/api/v1/agent/approvals/{approval_id}/decision",
        headers=founder_auth["headers"],
        json={"decision": "approve"},
    )
    assert dup_resp.status_code == 409
    assert broadcast_spy.await_count == 1

    # Verify zero duplicate approval_requests created during Command(resume=...) node replay
    db_session.expire_all()
    rows_for_run = list(
        db_session.scalars(select(ApprovalRequest).where(ApprovalRequest.run_id == run_id)).all()
    )
    assert len(rows_for_run) == 1

    # --- RUN 2: REJECT PATH ---
    submit_2 = client.post(
        "/api/v1/agent/runs",
        headers=founder_auth["headers"],
        json={
            "raw_idea": "A B2B healthcare claims triage copilot for regional outpatient clinics",
            "conversation_id": "hitl-reject-conv",
            "team_id": "founders-room",
        },
    )
    assert submit_2.status_code == 202
    run_2_id = submit_2.json()["run_id"]
    assert asyncio.run(_run_worker_once()) == 1

    run_2_body = client.get(f"/api/v1/agent/runs/{run_2_id}", headers=founder_auth["headers"]).json()
    assert run_2_body["status"] == "AWAITING_APPROVAL"
    approval_2_id = run_2_body["approvals"][0]["id"]

    reject_resp = client.post(
        f"/api/v1/agent/approvals/{approval_2_id}/decision",
        headers=founder_auth["headers"],
        json={"decision": "reject", "reason": "Hold broadcast until Q2"},
    )
    assert reject_resp.status_code == 200
    reject_body = reject_resp.json()
    assert reject_body["approval"]["status"] == "REJECTED"
    assert reject_body["run_status"] == "COMPLETED"
    assert reject_body["result_payload"]["approval_outcome"]["status"] == "rejected"
    assert reject_body["result_payload"]["approval_outcome"]["executed"] is False
    # Broadcast count STILL 1 (rejected run executed zero broadcasts)
    assert broadcast_spy.await_count == 1


# =============================================================================
# 5. RECONNECT-SAFE SSE REPLAY (`Last-Event-ID` & `after_event_id`)
# =============================================================================


def test_reconnect_safe_sse_replay_with_last_event_id_and_tenant_isolation(
    client: TestClient,
    mock_redis,
    founder_auth,
    other_tenant_auth,
):
    submit_resp = client.post(
        "/api/v1/agent/runs",
        headers=founder_auth["headers"],
        json={
            "raw_idea": "A climate supply-chain emissions ledger for European manufacturers",
            "conversation_id": "sse-replay-conv",
        },
    )
    assert submit_resp.status_code == 202
    run_id = submit_resp.json()["run_id"]

    async def _run_worker_once():
        async with postgres_checkpointer() as saver:
            worker = AgentStreamWorker(redis_client=mock_redis, checkpointer=saver)
            await worker.process_one_batch()

    asyncio.run(_run_worker_once())

    # 1) Full stream returns all events (`run_queued`, `run_started`, `approval_requested`)
    full_resp = client.get(
        f"/api/v1/agent/runs/{run_id}/stream", headers=founder_auth["headers"]
    )
    assert full_resp.status_code == 200
    all_events = _parse_sse_events(full_resp.text)
    assert len(all_events) >= 3
    event_ids = [int(ev["id"]) for ev in all_events]
    assert event_ids == sorted(event_ids)

    # 2) Reconnect via standard Last-Event-ID header replays ONLY unseen events
    first_id = event_ids[0]
    reconnect_resp = client.get(
        f"/api/v1/agent/runs/{run_id}/stream",
        headers={**founder_auth["headers"], "Last-Event-ID": str(first_id)},
    )
    assert reconnect_resp.status_code == 200
    replayed_events = _parse_sse_events(reconnect_resp.text)
    assert [int(ev["id"]) for ev in replayed_events] == event_ids[1:]

    # 3) Reconnect via after_event_id query param replays ONLY later events
    second_id = event_ids[1]
    query_resp = client.get(
        f"/api/v1/agent/runs/{run_id}/stream?after_event_id={second_id}",
        headers=founder_auth["headers"],
    )
    assert query_resp.status_code == 200
    query_events = _parse_sse_events(query_resp.text)
    assert [int(ev["id"]) for ev in query_events] == event_ids[2:]

    # 4) Malformed Last-Event-ID header rejected with 400
    bad_hdr = client.get(
        f"/api/v1/agent/runs/{run_id}/stream",
        headers={**founder_auth["headers"], "Last-Event-ID": "not-an-int"},
    )
    assert bad_hdr.status_code == 400

    # 5) Tenant B gets 404 on Tenant A's SSE stream
    cross_sse = client.get(
        f"/api/v1/agent/runs/{run_id}/stream",
        headers=other_tenant_auth["headers"],
    )
    assert cross_sse.status_code == 404


# =============================================================================
# 6. REDIS STREAMS WORKER RETRIES, DLQ ROUTING & XAUTOCLAIM RECOVERY
# =============================================================================


def test_redis_streams_worker_retries_and_routes_poison_job_to_dlq(
    client: TestClient,
    db_session,
    mock_redis,
    founder_auth,
):
    submit_resp = client.post(
        "/api/v1/agent/runs",
        headers=founder_auth["headers"],
        json={
            "raw_idea": "Poison job test payload for verifying Redis Streams DLQ routing",
            "conversation_id": "poison-dlq-conv",
        },
    )
    assert submit_resp.status_code == 202
    run_id = submit_resp.json()["run_id"]

    class _PoisonGraph:
        async def ainvoke(self, *args, **kwargs):
            raise RuntimeError("Deterministic poison worker failure")

    async def _drain_retries():
        async with postgres_checkpointer() as saver:
            worker = AgentStreamWorker(
                redis_client=mock_redis,
                checkpointer=saver,
                graph_factory=lambda _cp: _PoisonGraph(),
                max_retries=3,
            )

            # Attempt 1 -> retry_count=1, re-queued
            assert await worker.process_one_batch(count=1) == 1
            db_session.expire_all()
            r1 = db_session.get(AgentRun, run_id)
            assert r1 is not None and r1.status == "QUEUED" and r1.retry_count == 1
            assert mock_redis.xlen(settings.AGENT_DLQ_STREAM_KEY) == 0

            # Attempt 2 -> retry_count=2, re-queued
            assert await worker.process_one_batch(count=1) == 1
            db_session.expire_all()
            r2 = db_session.get(AgentRun, run_id)
            assert r2 is not None and r2.status == "QUEUED" and r2.retry_count == 2
            assert mock_redis.xlen(settings.AGENT_DLQ_STREAM_KEY) == 0

            # Attempt 3 -> exhausted -> routed to DLQ & ACKed
            assert await worker.process_one_batch(count=1) == 1
            db_session.expire_all()
            r3 = db_session.get(AgentRun, run_id)
            assert r3 is not None and r3.status == "DEAD_LETTERED" and r3.retry_count == 3

    asyncio.run(_drain_retries())

    # Assert poison job landed in elevare:agent_jobs:dlq with full diagnostics & 0 pending
    assert mock_redis.xlen(settings.AGENT_DLQ_STREAM_KEY) == 1
    dlq_entries = mock_redis.xrange(settings.AGENT_DLQ_STREAM_KEY)
    _, dlq_fields = dlq_entries[0]
    assert dlq_fields["run_id"] == run_id
    assert dlq_fields["attempts"] == "3"
    assert "Deterministic poison worker failure" in dlq_fields["error"]
    assert mock_redis.xpending(settings.AGENT_STREAM_KEY, settings.AGENT_CONSUMER_GROUP)["pending"] == 0


def test_redis_streams_xautoclaim_recovers_orphaned_worker_message(
    client: TestClient,
    db_session,
    mock_redis,
    founder_auth,
):
    submit_resp = client.post(
        "/api/v1/agent/runs",
        headers=founder_auth["headers"],
        json={
            "raw_idea": "Orphaned worker crash recovery test via Redis Streams XAUTOCLAIM",
            "conversation_id": "xautoclaim-conv",
        },
    )
    assert submit_resp.status_code == 202
    run_id = submit_resp.json()["run_id"]

    # Simulate dead worker-1 reading the message and crashing before XACK
    mock_redis.xgroup_create(settings.AGENT_STREAM_KEY, settings.AGENT_CONSUMER_GROUP, id="0", mkstream=True)
    read = mock_redis.xreadgroup(
        settings.AGENT_CONSUMER_GROUP,
        "dead-worker-1",
        {settings.AGENT_STREAM_KEY: ">"},
        count=1,
    )
    assert len(read) == 1
    orphaned_id = read[0][1][0][0]
    # Backdate pending delivery timestamp so it exceeds claim_idle_ms
    group_meta = mock_redis.stream_groups[settings.AGENT_STREAM_KEY][settings.AGENT_CONSUMER_GROUP]
    group_meta["pending"][orphaned_id]["delivered_ms"] = int(time.time() * 1000) - 120_000

    # Healthy worker-2 reclaims via XAUTOCLAIM and executes up to HITL interrupt
    async def _reclaim_and_process():
        async with postgres_checkpointer() as saver:
            worker_2 = AgentStreamWorker(
                redis_client=mock_redis,
                checkpointer=saver,
                consumer_name="healthy-worker-2",
                claim_idle_ms=60_000,
            )
            return await worker_2.process_one_batch()

    assert asyncio.run(_reclaim_and_process()) == 1
    db_session.expire_all()
    run = db_session.get(AgentRun, run_id)
    assert run is not None
    assert run.status == "AWAITING_APPROVAL"
    assert mock_redis.xpending(settings.AGENT_STREAM_KEY, settings.AGENT_CONSUMER_GROUP)["pending"] == 0
