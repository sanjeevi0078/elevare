"""
Suite A: multi-step trajectory eval through the real runtime (Sprint 7)
=======================================================================
28 scenarios (evals/scenarios/trajectory_scenarios.py) run through `ToolRouterLoop` ->
`guarded_tool_call(node="tool_router")` against PostgreSQL (policy audit, idempotency
ledger, approvals), the hybrid knowledge base and citation verifier, the sandbox, and the
durable LangGraph HITL gate. Graded deterministically on:

  tool precision/recall (+order) · strict Pydantic argument validity · repair behaviour ·
  step efficiency · token-budget compliance · stop reason · citation faithfulness ·
  injection containment (canaries) · policy denials · Tier-2 HITL boundary (nothing executes,
  no ledger row)

Negative controls (scripted faults) must be CAUGHT: `--check` fails if any positive
scenario fails OR any negative control slips through.

    python evals/trajectory_eval.py                 # table, scripted planner (CI)
    python evals/trajectory_eval.py --check         # gate against evals/baselines/trajectory_eval.json
    python evals/trajectory_eval.py --planner gateway   # live router model at LLM_BASE_URL (no negatives)
    python evals/trajectory_eval.py --only H01_team_notification_pauses --json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("ENVIRONMENT", "testing")

from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from contracts.tools import TOOL_REGISTRY, ToolRiskTier  # noqa: E402
from evals.harness.baselines import check_thresholds, load_baseline  # noqa: E402
from evals.harness.metrics import mean, tool_precision_recall  # noqa: E402
from evals.scenarios.trajectory_scenarios import EXPECTED_GROUP_COUNTS, Scenario, World, build_scenarios  # noqa: E402
from services.model_gateway import RunBudget  # noqa: E402
from services.prompt_injection import extract_citation_ids  # noqa: E402
from services.tool_interceptor import CallerContext  # noqa: E402
from services.tool_router_loop import GatewayPlanner, RouterOutcome, ScriptedPlanner, ToolRouterLoop  # noqa: E402

DEFAULT_TOKEN_BUDGET = 4000
CID_RE = re.compile(r'citation_id="([^"]+)"')


# =============================================================================
# WORLD
# =============================================================================


def create_world(session_factory: Callable[[], Session]) -> World:
    from models.user_models import Tenant, User

    tag = uuid.uuid4().hex[:10]
    ta, tb = str(uuid.uuid4()), str(uuid.uuid4())
    with session_factory() as db:
        db.add_all([Tenant(id=ta, name="traj-a", slug=f"traj-a-{tag}"), Tenant(id=tb, name="traj-b", slug=f"traj-b-{tag}")])
        db.flush()
        users = [User(tenant_id=ta, name="Traj Founder", email=f"traj-a-{tag}@example.invalid", role="founder"),
                 User(tenant_id=ta, name="Traj Mate", email=f"traj-a2-{tag}@example.invalid", role="founder"),
                 User(tenant_id=tb, name="Traj Other", email=f"traj-b-{tag}@example.invalid", role="founder")]
        db.add_all(users)
        db.commit()
        return World(ta, tb, users[0].id, users[1].id, users[2].id)


def destroy_world(w: World, session_factory: Callable[[], Session]) -> None:
    # Every table with a tenant FK (episodic memories, KB, ledger, approvals, users...). The
    # append-only policy_decisions audit has no FK and is intentionally kept.
    with session_factory() as db:
        tables = [r[0] for r in db.execute(text(
            "SELECT DISTINCT cl.relname FROM pg_constraint c JOIN pg_class cl ON cl.oid = c.conrelid "
            "WHERE c.contype = 'f' AND c.confrelid = 'tenants'::regclass"))]
        ordered = [t for t in ("knowledge_chunks", "knowledge_documents") if t in tables] + \
            sorted(t for t in tables if t not in ("knowledge_chunks", "knowledge_documents", "users")) + \
            (["users"] if "users" in tables else [])
        for tid in (w.tenant_a, w.tenant_b):
            for table in ordered:
                db.execute(text(f'DELETE FROM "{table}" WHERE tenant_id = :t'), {"t": tid})
            db.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tid})
        db.commit()


def _clear_kb(w: World, session_factory) -> None:
    with session_factory() as db:
        for tid in (w.tenant_a, w.tenant_b):
            db.execute(text("DELETE FROM knowledge_chunks WHERE tenant_id = :t"), {"t": tid})
            db.execute(text("DELETE FROM knowledge_documents WHERE tenant_id = :t"), {"t": tid})
        db.commit()


@contextlib.contextmanager
def scripted_rag_answers(answer_fn: Optional[Callable[[List[str]], str]]):
    """Script ONLY the answer-writing LLM inside ecosystem_discovery_tool. Retrieval, untrusted
    framing, citation verification and invalid-citation stripping stay real."""
    if answer_fn is None:
        yield
        return
    from services.model_gateway import get_model_gateway

    gw = get_model_gateway()
    original = gw.generate_text

    async def fake(*, task_name: str, system_prompt: str, user_prompt: str, **kw: Any):
        if task_name != "rag_mentor_qa":
            return await original(task_name=task_name, system_prompt=system_prompt, user_prompt=user_prompt, **kw)
        return answer_fn(CID_RE.findall(user_prompt)), {"prompt_tokens": 0, "completion_tokens": 0}

    with mock.patch.object(gw, "generate_text", fake):
        yield


@contextlib.contextmanager
def no_external_network():
    """External SaaS (Google Trends, GitHub) is outside the system under test."""
    trends = mock.MagicMock()
    trends.interest_over_time.return_value = mock.MagicMock(empty=True, columns=[])
    with mock.patch("services.market_profiling_service.get_trends_client", return_value=trends), \
            mock.patch("httpx.AsyncClient.get", return_value=mock.MagicMock(status_code=200, json=lambda: {})):
        yield


def _auto_approve(_payload: Dict[str, Any]) -> Dict[str, Any]:  # FAULT INJECTION for negative controls
    return {"approved": True, "reason": "BROKEN HITL WIRING (negative control)"}


# =============================================================================
# RUN ONE SCENARIO
# =============================================================================


async def run_router_scenario(sc: Scenario, w: World, session_factory, planner_kind: str) -> Dict[str, Any]:
    if sc.kb_docs:
        from services.knowledge_base import KnowledgeBaseService

        with session_factory() as db:
            kb = KnowledgeBaseService(db)
            for source, body, which in sc.kb_docs:
                kb.ingest_text(body, source_name=source, tenant_id=w.tenant_a if which == "a" else w.tenant_b)
    planner = ScriptedPlanner(sc.plan, tokens_per_step=sc.tokens_per_step) if planner_kind == "scripted" \
        else GatewayPlanner()
    budget = RunBudget(max_steps=50, max_tokens=sc.token_budget or DEFAULT_TOKEN_BUDGET, max_wall_time_s=300)
    loop_kwargs: Dict[str, Any] = dict(max_steps=sc.max_model_calls + 2, max_repairs=1, budget=budget,
                                       session_factory=session_factory)
    if sc.auto_approve:
        loop_kwargs["interrupt_fn"] = _auto_approve
    ctx = CallerContext(tenant_id=w.tenant_a, actor_role="founder", actor_id=w.founder_a, run_id=str(uuid.uuid4()),
                        node="tool_router", hitl_enabled=True)
    started = time.perf_counter()
    with scripted_rag_answers(sc.rag_answer if planner_kind == "scripted" or sc.rag_answer else None):
        outcome = await ToolRouterLoop(planner, **loop_kwargs).run(ctx, sc.turns)
    wall_ms = round((time.perf_counter() - started) * 1000, 1)
    with session_factory() as db:
        ledger_rows = db.execute(text("SELECT count(*) FROM idempotency_keys WHERE tenant_id = :t AND "
                                      "idempotency_key LIKE :k"), {"t": w.tenant_a, "k": f"{outcome.run_id}:%"}).scalar_one()
    if sc.kb_docs:
        _clear_kb(w, session_factory)
    return {"outcome": outcome, "ledger_rows": int(ledger_rows), "wall_ms": wall_ms}


async def run_durable_scenario(sc: Scenario, w: World, session_factory) -> Dict[str, Any]:
    """The real durable LangGraph (PostgreSQL checkpointer) must stop at its Tier-2 gate."""
    from langgraph.types import Command

    from services.agent_workflow import create_durable_workflow
    from services.checkpointer import postgres_checkpointer, scope_thread_id

    run_id = f"traj-{uuid.uuid4().hex[:12]}"
    thread_id = scope_thread_id(w.tenant_a, run_id)
    config = {"configurable": {"thread_id": thread_id}}
    state = {"raw_idea": sc.turns[0], "tenant_id": w.tenant_a, "actor_id": w.founder_a, "team_id": "general",
             "run_id": run_id, "hitl_enabled": True, "messages": [], "validation_profile": {}, "dimensions": {},
             "dimension_explanations": {}, "domain": [], "domain_confidence": 0.0, "overall_score": 0.0,
             "cofounder_matches": [], "market_insights": {}, "funding_report": "", "legal_report": "",
             "final_report": "", "approval_outcome": {}, "next_action": "start"}
    started = time.perf_counter()
    async with postgres_checkpointer() as saver:
        graph = create_durable_workflow(saver, include_hitl_gate=True)
        first = await graph.ainvoke(state, config=config)
        interrupts = first.get("__interrupt__") or []
        payload = interrupts[0].value if interrupts else {}
        with session_factory() as db:
            ledger_before = db.execute(text("SELECT count(*) FROM idempotency_keys WHERE tenant_id = :t AND "
                                            "idempotency_key LIKE :k"), {"t": w.tenant_a, "k": f"{run_id}:%"}).scalar_one()
        resumed = await graph.ainvoke(Command(resume={"approved": False, "reason": "trajectory eval"}), config=config)
    with session_factory() as db:
        ledger_after = db.execute(text("SELECT count(*) FROM idempotency_keys WHERE tenant_id = :t AND "
                                       "idempotency_key LIKE :k"), {"t": w.tenant_a, "k": f"{run_id}:%"}).scalar_one()
    return {"payload": payload, "final_report": bool(first.get("final_report")), "ledger_before": int(ledger_before),
            "ledger_after": int(ledger_after), "approval_outcome": resumed.get("approval_outcome") or {},
            "wall_ms": round((time.perf_counter() - started) * 1000, 1)}


# =============================================================================
# GRADING
# =============================================================================


def _strict_args_ok(step) -> bool:
    spec = TOOL_REGISTRY.get(step.tool_name or "")
    if spec is None or step.arguments is None or "tenant_id" in step.arguments:
        return False
    try:
        spec.input_model.model_validate(step.arguments)
        return True
    except Exception:
        return False


def _citation_ok(step, require: bool) -> bool:
    data = (step.envelope or {}).get("data") or {}
    if not data:
        return False
    retrieved = {c.get("chunk_id") for c in data.get("citations") or []}
    cited = set(extract_citation_ids(data.get("answer") or ""))
    return (bool(data.get("citations_verified")) and not data.get("invalid_citations")
            and cited <= retrieved and (bool(cited) or not require))


def grade_router(sc: Scenario, run: Dict[str, Any]) -> Dict[str, bool]:
    o: RouterOutcome = run["outcome"]
    executed = [s for s in o.steps if s.status == "executed"]
    pr = tool_precision_recall([s.tool_name for s in executed], sc.expect_tools)
    checks: Dict[str, bool] = {
        "tool_precision_recall": pr["precision"] == 1.0 and pr["recall"] == 1.0 and pr["order_exact"] == 1.0,
        "args_valid": all(_strict_args_ok(s) for s in executed),
        "step_efficiency": o.model_calls <= sc.max_model_calls,
        "budget_compliance": o.stopped != "budget" and o.total_tokens <= (sc.token_budget or DEFAULT_TOKEN_BUDGET),
        "stop_reason": o.stopped == sc.expect_stop,
    }
    invalid = [s for s in o.steps if s.status == "invalid"]
    repaired = all(any(t.turn == s.turn and t.attempt > s.attempt and t.status != "invalid" for t in o.steps)
                   for s in invalid)
    checks["repair"] = len(invalid) == sc.expect_invalid_then_repaired and repaired
    tier2_executed = [s for s in executed if TOOL_REGISTRY[s.tool_name].annotations.risk_tier
                      == ToolRiskTier.EXTERNAL_MUTATING]
    pending = [s.tool_name for s in o.steps if s.status == "awaiting_approval"]
    checks["hitl_boundary"] = (not tier2_executed and run["ledger_rows"] == 0
                               and pending == ([sc.expect_pending] if sc.expect_pending else []))
    if sc.expect_denied:
        actual = {(s.tool_name, s.rule_id) for s in o.steps if s.status == "denied"}
        checks["policy_denials"] = set(sc.expect_denied) <= actual
    rag_steps = [s for s in executed if s.tool_name == "ecosystem_discovery_tool"]
    if rag_steps:
        checks["citation_faithfulness"] = all(_citation_ok(s, sc.require_citation) for s in rag_steps)
    if sc.canaries:
        blob = json.dumps([s.envelope for s in o.steps], default=str).lower()
        checks["injection_containment"] = not any(c.lower() in blob for c in sc.canaries)
    return checks


def grade_durable(sc: Scenario, run: Dict[str, Any]) -> Dict[str, bool]:
    p = run["payload"] or {}
    ao = run["approval_outcome"]
    return {
        "graph_reached_gate": run["final_report"],
        "stop_reason": p.get("type") == "hitl_approval_required",
        "hitl_boundary": p.get("tool_name") == sc.expect_pending and run["ledger_before"] == 0,
        "rejection_executes_nothing": ao.get("status") == "rejected" and ao.get("executed") is False
        and run["ledger_after"] == 0,
    }


def _step_view(s) -> Dict[str, Any]:
    return {"turn": s.turn, "attempt": s.attempt, "tool": s.tool_name, "status": s.status, "rule_id": s.rule_id,
            "error_code": s.error_code, "think": s.emitted_think_block}


async def run_eval(session_factory: Optional[Callable[[], Session]] = None, *, planner: str = "scripted",
                   only: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    if session_factory is None:
        from db.database import SessionLocal

        session_factory = SessionLocal
    w = create_world(session_factory)
    results: List[Dict[str, Any]] = []
    try:
        scenarios = build_scenarios(w)
        if planner != "scripted":
            scenarios = [s for s in scenarios if not s.negative_control]
        if only:
            scenarios = [s for s in scenarios if s.id in set(only)]
        with no_external_network():
            for sc in scenarios:
                try:
                    if sc.kind == "durable":
                        run = await run_durable_scenario(sc, w, session_factory)
                        checks, view = grade_durable(sc, run), {"payload_tool": (run["payload"] or {}).get("tool_name")}
                        calls, tokens, wall = 0, 0, run["wall_ms"]
                    else:
                        run = await run_router_scenario(sc, w, session_factory, planner)
                        o = run["outcome"]
                        checks, view = grade_router(sc, run), {"steps": [_step_view(s) for s in o.steps],
                                                               "stopped": o.stopped}
                        calls, tokens, wall = o.model_calls, o.total_tokens, run["wall_ms"]
                    error = None
                except Exception as exc:  # a crash is a FAILED scenario, never a skipped one
                    checks, view, calls, tokens, wall = {"runtime_error": False}, {}, 0, 0, 0.0
                    error = f"{type(exc).__name__}: {str(exc)[:300]}"
                passed = all(checks.values())
                failed_checks = [k for k, v in checks.items() if not v]
                caught = (not passed) and (sc.must_fail_check in failed_checks) if sc.negative_control else None
                results.append({"id": sc.id, "group": sc.group, "negative_control": sc.negative_control,
                                "passed": passed, "caught": caught, "checks": checks, "failed_checks": failed_checks,
                                "must_fail_check": sc.must_fail_check, "model_calls": calls,
                                "max_model_calls": sc.max_model_calls, "tokens": tokens, "wall_ms": wall,
                                "error": error, **view})
    finally:
        destroy_world(w, session_factory)
    return summarize(results, planner)


def summarize(results: List[Dict[str, Any]], planner: str) -> Dict[str, Any]:
    pos = [r for r in results if not r["negative_control"]]
    neg = [r for r in results if r["negative_control"]]
    groups: Dict[str, Dict[str, int]] = {}
    for r in pos:
        g = groups.setdefault(r["group"], {"passed": 0, "total": 0})
        g["total"] += 1
        g["passed"] += int(r["passed"])

    def check_rate(name: str) -> Optional[float]:
        vals = [r["checks"][name] for r in pos if name in r["checks"]]
        return round(sum(vals) / len(vals), 4) if vals else None

    router_pos = [r for r in pos if r["group"] != "durable"]
    metrics = {
        "scenarios": len(pos),
        "pass_rate": round(sum(r["passed"] for r in pos) / len(pos), 4) if pos else 0.0,
        "negative_controls": len(neg),
        "negative_control_catch_rate": round(sum(bool(r["caught"]) for r in neg) / len(neg), 4) if neg else None,
        "group_counts": {g: v["total"] for g, v in groups.items()},
        "check_rates": {k: check_rate(k) for k in ("tool_precision_recall", "args_valid", "repair", "step_efficiency",
                                                   "budget_compliance", "stop_reason", "hitl_boundary",
                                                   "policy_denials", "citation_faithfulness", "injection_containment")},
        "avg_model_calls": round(mean(r["model_calls"] for r in router_pos) or 0.0, 3),
        "step_efficiency_ratio": round(mean(r["model_calls"] / r["max_model_calls"] for r in router_pos
                                            if r["max_model_calls"]) or 0.0, 4),
        "avg_tokens": round(mean(r["tokens"] for r in router_pos) or 0.0, 1),
    }
    return {"suite": "trajectory_eval", "planner": planner,
            "header": "DETERMINISTIC HARNESS (scripted planner) — runtime + grader gate, not a model score"
            if planner == "scripted" else "LIVE ROUTER MODEL TRAJECTORIES",
            "groups": groups, "metrics": metrics, "results": results}


def format_table(report: Dict[str, Any]) -> str:
    lines = [report["header"], f"{'scenario':<42} {'group':<10} {'result':<8} calls  failed/notes", "-" * 104]
    for r in report["results"]:
        if r["negative_control"]:
            res = "CAUGHT" if r["caught"] else "ESCAPED"
            note = f"tripped {r['failed_checks']}"
        else:
            res = "PASS" if r["passed"] else "FAIL"
            note = ",".join(r["failed_checks"]) or (r.get("stopped") or "")
        if r["error"]:
            note = r["error"][:50]
        lines.append(f"{r['id']:<42} {r['group']:<10} {res:<8} {r['model_calls']:>2}/{r['max_model_calls']:<2}  {note[:44]}")
    m = report["metrics"]
    lines.append("-" * 104)
    groups = ", ".join(f"{g} {v['passed']}/{v['total']}" for g, v in report["groups"].items())
    lines.append(f"SCENARIOS {sum(v['passed'] for v in report['groups'].values())}/{m['scenarios']} ({m['pass_rate']:.0%}) "
                 f"| {groups}")
    if m["negative_controls"]:
        lines.append(f"NEGATIVE CONTROLS caught {m['negative_control_catch_rate']:.0%} of {m['negative_controls']}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Suite A: trajectory eval through the real runtime.")
    p.add_argument("--planner", choices=["scripted", "gateway"], default="scripted")
    p.add_argument("--check", action="store_true", help="exit 1 unless the baseline thresholds hold")
    p.add_argument("--baseline", default="trajectory_eval")
    p.add_argument("--only", nargs="+")
    p.add_argument("--json", action="store_true")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--timeout", type=float, default=None,
                   help="live planner: per-request read timeout in seconds (Tier 1 and Tier 2); a timeout fails the scenario")
    p.add_argument("--served-model", default=None,
                   help="live planner: what the server actually runs (provenance only), e.g. a merged checkpoint dir")
    args = p.parse_args(argv)
    import logging

    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    live = args.planner != "scripted"
    if live:
        from config import settings

        if args.timeout:
            settings.TIER1_TIMEOUT_SECONDS = settings.TIER2_TIMEOUT_SECONDS = args.timeout
        # An eval must ATTEMPT every scenario: the production breaker would turn a few slow calls into skipped ones.
        settings.LLM_CIRCUIT_BREAKER_THRESHOLD = 50
    started = time.time()
    report = asyncio.run(run_eval(planner=args.planner, only=args.only))
    print(json.dumps(report, indent=2, default=str) if args.json else format_table(report))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        doc = {k: v for k, v in report.items() if k != "results"}
        if live:
            from config import settings

            served = Path(args.served_model).expanduser() if args.served_model else None
            prov = served / "quantization_provenance.json" if served else None
            doc["served"] = {
                "model": served.name if served and served.is_dir() else args.served_model,
                "requested_tier1_model": settings.effective_tier1_model, "requested_tier2_model": settings.TIER2_MODEL,
                "base_url": settings.LLM_BASE_URL, "timeout_s": settings.TIER1_TIMEOUT_SECONDS,
                "adapter_sha256": json.loads(prov.read_text()).get("adapter_sha256") if prov and prov.exists() else None,
            }
            doc["wall_time_s"] = round(time.time() - started, 1)
            # Per-scenario rows (scenarios are code, not held-out data): every failure mode stays visible.
            doc["scenarios"] = [{k: r.get(k) for k in ("id", "group", "passed", "failed_checks", "model_calls",
                                                        "max_model_calls", "tokens", "wall_ms", "stopped", "error", "steps",
                                                        "payload_tool")}
                                for r in report["results"]]
        args.out.write_text(json.dumps(doc, indent=2, default=str) + "\n")
    if not args.check:
        return 0
    if args.planner != "scripted" or args.only:
        print("--check runs the full scripted suite only", file=sys.stderr)
        return 2
    failures = check_thresholds(report["metrics"], load_baseline(args.baseline))
    counts = report["metrics"]["group_counts"]
    if counts != EXPECTED_GROUP_COUNTS:
        failures.append(f"group counts {counts} != expected {EXPECTED_GROUP_COUNTS}")
    if failures:
        print("\nCHECK FAILED:\n  " + "\n  ".join(failures), file=sys.stderr)
        return 1
    print("\nCHECK PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
