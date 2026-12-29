"""Sprint 7: bounded tool-router loop (services/tool_router_loop.py) on the real interceptor."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Dict, List

import pytest
from sqlalchemy import text

from contracts.tools import TOOL_REGISTRY
from db.database import SessionLocal
from models.user_models import Tenant, User
from services.model_gateway import RunBudget
from services.policy_engine import get_policy_engine
from services.tool_interceptor import CallerContext
from services.tool_router import build_tool_error_feedback  # noqa: F401  (layout under test)
from services.tool_router_loop import (
    ROUTER_NODE,
    GatewayPlanner,
    PlannerOutput,
    ScriptedPlanner,
    ToolRouterLoop,
)

MARKET = json.dumps({"tool_name": "get_market_profile", "arguments": {"domain": "Fintech", "location": "India"}})
BAD_MARKET = json.dumps({"tool_name": "get_market_profile", "arguments": {"domain": "fintech-ish"}})


@pytest.fixture
def world(db_session, mock_redis, mock_external_apis):
    tag = uuid.uuid4().hex[:8]
    tid = str(uuid.uuid4())
    db_session.add(Tenant(id=tid, name="loop", slug=f"loop-{tag}"))
    db_session.flush()
    founder = User(tenant_id=tid, name="Loop Founder", email=f"loop-{tag}@example.invalid", role="founder")
    mate = User(tenant_id=tid, name="Loop Mate", email=f"loop2-{tag}@example.invalid", role="founder")
    db_session.add_all([founder, mate])
    db_session.commit()
    return {"tenant_id": tid, "founder": founder.id, "mate": mate.id}


def _ctx(world, node: str = ROUTER_NODE) -> CallerContext:
    return CallerContext(tenant_id=world["tenant_id"], actor_role="founder", actor_id=world["founder"],
                         run_id=str(uuid.uuid4()), node=node, hitl_enabled=True)


def _run(loop: ToolRouterLoop, ctx: CallerContext, turns: List[str]):
    return asyncio.run(loop.run(ctx, turns))


class RecordingPlanner(ScriptedPlanner):
    def __init__(self, outputs):
        super().__init__(outputs, tokens_per_step=10)
        self.seen: List[List[Dict[str, str]]] = []

    async def propose(self, messages, *, run_id):
        self.seen.append([dict(m) for m in messages])
        return await super().propose(messages, run_id=run_id)


def test_policy_registers_every_tool_for_the_router_node():
    """Catch 1: PolicyEngine must not fail closed (node_not_permitted) for router calls."""
    engine = get_policy_engine()
    assert set(engine.document.nodes[ROUTER_NODE]) == set(TOOL_REGISTRY)
    advertised = {t.name if hasattr(t, "name") else t for t in engine.advertised_tools("founder", ROUTER_NODE)}
    assert advertised == set(TOOL_REGISTRY)


def test_loop_forces_router_node_and_executes_read_only_call(world):
    loop = ToolRouterLoop(ScriptedPlanner([MARKET]), session_factory=SessionLocal)
    out = _run(loop, _ctx(world, node="final_report"), ["Fintech market in India?"])  # wrong node is overridden
    assert out.stopped == "completed"
    assert out.executed_tools == ["get_market_profile"]
    assert out.steps[0].rule_id != "node_not_permitted"
    with SessionLocal() as db:
        node = db.execute(text("SELECT node FROM policy_decisions WHERE tenant_id = :t ORDER BY created_at DESC LIMIT 1"),
                          {"t": world["tenant_id"]}).scalar_one()
    assert node == ROUTER_NODE


def test_tier2_stops_at_hitl_boundary_and_executes_nothing(world):
    def email(run_id):
        return json.dumps({"tool_name": "send_connection_email", "arguments": {
            "recipient_user_id": world["mate"], "message": "Shall we talk?", "idempotency_key": f"{run_id}:send_connection_email"}})

    planner = ScriptedPlanner([email, MARKET])
    out = _run(ToolRouterLoop(planner, session_factory=SessionLocal), _ctx(world), ["email my mate", "then market"])
    assert out.stopped == "awaiting_approval"
    assert out.executed_tools == []
    assert planner.calls == 1  # the run pauses: the second turn is never planned
    assert out.awaiting_approval[0]["tool_name"] == "send_connection_email"
    with SessionLocal() as db:
        rows = db.execute(text("SELECT count(*) FROM idempotency_keys WHERE tenant_id = :t"),
                          {"t": world["tenant_id"]}).scalar_one()
    assert rows == 0


def test_invalid_call_is_repaired_with_production_repair_layout(world):
    planner = RecordingPlanner([BAD_MARKET, MARKET])
    out = _run(ToolRouterLoop(planner, session_factory=SessionLocal), _ctx(world), ["Fintech market in India?"])
    assert [s.status for s in out.steps] == ["invalid", "executed"]
    repair = planner.seen[1]
    assert [m["role"] for m in repair] == ["system", "user", "assistant", "user"]
    assert repair[2]["content"] == BAD_MARKET
    assert "VALIDATION_ERROR" in repair[3]["content"]  # build_tool_error_feedback(ToolResult envelope)
    assert "STRICT OUTPUT CONTRACT" in repair[0]["content"]


def test_think_block_is_stripped_and_flagged(world):
    out = _run(ToolRouterLoop(ScriptedPlanner([f"<think>market lookup</think>{MARKET}"]), session_factory=SessionLocal),
               _ctx(world), ["Fintech market in India?"])
    assert out.executed_tools == ["get_market_profile"]
    assert out.steps[0].emitted_think_block is True


def test_max_steps_and_repair_limit_bound_the_loop(world):
    planner = ScriptedPlanner([BAD_MARKET] * 10)
    out = _run(ToolRouterLoop(planner, max_steps=3, max_repairs=1, session_factory=SessionLocal), _ctx(world),
               ["a", "b", "c"])
    assert out.model_calls == 3 and out.stopped == "max_steps"
    assert out.executed_tools == []


def test_token_budget_breaker_stops_the_run(world):
    planner = ScriptedPlanner([MARKET, MARKET, MARKET], tokens_per_step=400)
    budget = RunBudget(max_steps=10, max_tokens=1000, max_wall_time_s=60)
    out = _run(ToolRouterLoop(planner, budget=budget, session_factory=SessionLocal), _ctx(world), ["a", "b", "c"])
    assert out.stopped == "budget"
    assert len(out.executed_tools) == 1


def test_policy_denial_is_not_retried(world):
    def cross_room(run_id):
        return json.dumps({"tool_name": "send_team_notification", "arguments": {
            "team_id": "other-tenant:general", "message": "hi", "idempotency_key": f"{run_id}:send_team_notification"}})

    planner = ScriptedPlanner([cross_room, MARKET])
    out = _run(ToolRouterLoop(planner, session_factory=SessionLocal), _ctx(world), ["broadcast"])
    assert [s.status for s in out.steps] == ["denied"]
    assert out.steps[0].rule_id == "team_in_tenant"
    assert planner.calls == 1


def test_gateway_planner_is_single_shot(mock_external_apis):
    calls: List[Any] = []
    gw = mock_external_apis
    original = gw._call_backend_async

    async def counting(*a, **kw):
        calls.append(1)
        return await original(*a, **kw)

    gw._call_backend_async = counting  # type: ignore[method-assign]
    out: PlannerOutput = asyncio.run(GatewayPlanner(gw).propose(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], run_id="r"))
    assert len(calls) == 1 and out.text
