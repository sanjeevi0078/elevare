"""
Tool Interceptor: the single checkpoint for every agent tool call (Sprint 5)
============================================================================
    contract validation -> Policy-as-Code decision (+ audit row) -> HITL interrupt
    -> execution (Tier 2 through the PostgreSQL IdempotencyLedger) -> resolution -> ToolResult

Replay safety (Sprint 3 rule, preserved): LangGraph re-executes an interrupted node from the
top on `Command(resume=...)`. A Tier-2 call is keyed by `(tenant_id, run_id, idempotency_key)`
with the canonical `<run_id>:<tool_name>` key, so on replay:
  - the original `policy_decisions` row is found and REUSED (no second row, no second
    rate-limit count; a changed payload under the same key is denied as `idempotency_conflict`);
  - `approval_requests` are still created only by the worker OUTSIDE the node, idempotently
    on the same key (`ApprovalService.create_or_get_pending`);
  - execution goes through `execute_idempotent_tool`, so the external side effect happens once.
The only write before `interrupt()` is that idempotent decision insert.

Fail closed: an unloadable policy, an unreachable audit store, or a missing executor denies.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Literal, Optional

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from contracts.policy import PolicyDecision, PolicyRequest
from contracts.tools import (
    TOOL_REGISTRY,
    ToolErrorCode,
    ToolResult,
    ToolRiskTier,
    sanitize_error_summary,
)
from services.policy_engine import (
    PolicyConfigurationError,
    PolicyEngine,
    args_sha256,
    get_policy_engine,
)

logger = logging.getLogger(__name__)

InterceptStatus = Literal["executed", "failed", "denied", "rejected"]
Executor = Callable[[Dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class CallerContext:
    """Authoritative caller identity: always from verified JWT claims / durable run state,
    never from model output or request text."""

    tenant_id: str
    actor_role: str = "founder"
    actor_id: Optional[int] = None
    run_id: Optional[str] = None
    node: Optional[str] = None
    hitl_enabled: bool = True

    @classmethod
    def from_state(cls, state: Dict[str, Any], node: str) -> "CallerContext":
        actor = state.get("actor_id")
        return cls(
            tenant_id=str(state.get("tenant_id") or "default"),
            actor_role=str(state.get("actor_role") or "founder"),
            actor_id=int(actor) if isinstance(actor, int) and actor >= 1 else None,
            run_id=state.get("run_id") or None,
            node=node,
            hitl_enabled=bool(state.get("hitl_enabled", False)),
        )


@dataclass
class InterceptedCall:
    status: InterceptStatus
    envelope: Dict[str, Any]
    decision: PolicyDecision
    approval_response: Any = None

    @property
    def ok(self) -> bool:
        return self.status == "executed" and bool(self.envelope.get("ok"))


# =============================================================================
# FACTS + AUDIT STORE (PostgreSQL)
# =============================================================================


class DbPolicyFacts:
    def __init__(self, db: Session) -> None:
        self.db = db

    def user_tenant(self, user_id: int) -> Optional[str]:
        row = self.db.execute(text("SELECT tenant_id FROM users WHERE id = :id"), {"id": user_id}).fetchone()
        return row[0] if row else None

    def artifact_tenant(self, artifact_id: str) -> Optional[str]:
        row = self.db.execute(
            text("SELECT tenant_id FROM artifacts WHERE id = :id AND (expires_at IS NULL OR expires_at > NOW())"),
            {"id": artifact_id},
        ).fetchone()
        return row[0] if row else None


class PolicyAuditStore:
    """Append-only `policy_decisions` repository (see models/policy_models.py)."""

    @staticmethod
    def find_keyed(db: Session, *, tenant_id: str, run_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        row = db.execute(
            text(
                "SELECT id, effect, rule_id, reasons, error_code, policy_version, args_sha256, resolution "
                "FROM policy_decisions WHERE tenant_id = :tid AND run_id = :rid AND idempotency_key = :key"
            ),
            {"tid": tenant_id, "rid": run_id, "key": idempotency_key},
        ).mappings().fetchone()
        return dict(row) if row else None

    @staticmethod
    def count_admitted(db: Session, *, tenant_id: str, actor_id: Optional[int], tool_name: str, window_seconds: int) -> int:
        actor_clause = "actor_id = :aid" if actor_id is not None else "actor_id IS NULL"
        return int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM policy_decisions WHERE tenant_id = :tid AND tool_name = :tool "
                    f"AND {actor_clause} AND counts_toward_rate_limit "
                    "AND created_at > NOW() - make_interval(secs => :win)"
                ),
                {"tid": tenant_id, "tool": tool_name, "aid": actor_id, "win": window_seconds},
            ).scalar_one()
        )

    @staticmethod
    def lock_bucket(db: Session, *, tenant_id: str, actor_id: Optional[int], tool_name: str) -> None:
        """Serialize count-then-insert per (tenant, actor, tool) for the rest of the transaction."""
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"policy-rate:{tenant_id}:{actor_id}:{tool_name}"},
        )

    @staticmethod
    def insert(db: Session, *, req: PolicyRequest, decision: PolicyDecision, idempotency_key: Optional[str],
               digest: str, counts: bool) -> str:
        import uuid

        new_id = str(uuid.uuid4())
        keyed = idempotency_key is not None and req.run_id is not None
        conflict = (
            " ON CONFLICT (tenant_id, run_id, idempotency_key) "
            "WHERE idempotency_key IS NOT NULL AND run_id IS NOT NULL DO NOTHING"
            if keyed else ""
        )
        inserted = db.execute(
            text(
                "INSERT INTO policy_decisions (id, tenant_id, actor_id, actor_role, run_id, node, tool_name, "
                "idempotency_key, args_sha256, effect, rule_id, reasons, error_code, policy_version, "
                "counts_toward_rate_limit, created_at) VALUES (:id, :tid, :aid, :role, :rid, :node, :tool, "
                ":key, :sha, :effect, :rule, CAST(:reasons AS jsonb), :code, :ver, :counts, NOW())"
                + conflict + " RETURNING id"
            ),
            {
                "id": new_id, "tid": req.tenant_id, "aid": req.actor_id, "role": req.actor_role[:32],
                "rid": req.run_id, "node": req.node, "tool": req.tool_name[:100],
                "key": idempotency_key if keyed else None, "sha": digest, "effect": decision.effect,
                "rule": decision.rule_id, "reasons": json.dumps(decision.reasons),
                "code": decision.error_code.value if decision.error_code else None,
                "ver": decision.policy_version, "counts": counts,
            },
        ).fetchone()
        if inserted is not None:
            return str(inserted[0])
        existing = PolicyAuditStore.find_keyed(db, tenant_id=req.tenant_id, run_id=req.run_id or "",
                                               idempotency_key=idempotency_key or "")
        assert existing is not None
        return str(existing["id"])

    @staticmethod
    def resolve(db: Session, *, decision_id: str, resolution: str) -> None:
        db.execute(
            text(
                "UPDATE policy_decisions SET resolution = :res, resolved_at = NOW() "
                "WHERE id = :id AND (resolution IS NULL OR (resolution = 'approved' AND :res <> 'approved'))"
            ),
            {"id": decision_id, "res": resolution},
        )
        db.commit()


def decide(db: Session, engine: PolicyEngine, req: PolicyRequest) -> PolicyDecision:
    """Evaluate + persist one decision atomically (replay-safe for keyed Tier-2 calls)."""
    spec = TOOL_REGISTRY.get(req.tool_name)
    pol = engine.tool_policy(req.tool_name)
    digest = args_sha256(req.args)
    key = req.args.get("idempotency_key") if spec and spec.annotations.risk_tier == ToolRiskTier.EXTERNAL_MUTATING else None
    key = key if isinstance(key, str) and key else None

    if key and req.run_id:
        existing = PolicyAuditStore.find_keyed(db, tenant_id=req.tenant_id, run_id=req.run_id, idempotency_key=key)
        if existing is not None:
            if existing["args_sha256"] == digest:
                return PolicyDecision(
                    effect=existing["effect"], rule_id=existing["rule_id"], reasons=list(existing["reasons"] or []),
                    error_code=ToolErrorCode(existing["error_code"]) if existing["error_code"] else None,
                    policy_version=existing["policy_version"], tool_name=req.tool_name,
                    tier=spec.annotations.risk_tier if spec else None,
                    decision_id=str(existing["id"]), replayed=True,
                )
            conflict = engine._deny(req, "idempotency_conflict",
                                    f"idempotency_key {key} was already used for a different payload in this run")
            decision_id = PolicyAuditStore.insert(db, req=req, decision=conflict, idempotency_key=None,
                                                  digest=digest, counts=False)
            db.commit()
            return conflict.model_copy(update={"decision_id": decision_id})

    if pol is not None and pol.rate_limit is not None:
        PolicyAuditStore.lock_bucket(db, tenant_id=req.tenant_id, actor_id=req.actor_id, tool_name=req.tool_name)
    decision = engine.evaluate(
        req,
        DbPolicyFacts(db),
        rate_counter=lambda p: PolicyAuditStore.count_admitted(
            db, tenant_id=req.tenant_id, actor_id=req.actor_id, tool_name=req.tool_name,
            window_seconds=p.rate_limit.window_seconds if p.rate_limit else 0,
        ),
    )
    admitted = decision.effect in ("allow", "require_approval")
    decision_id = PolicyAuditStore.insert(
        db, req=req, decision=decision, idempotency_key=key if admitted else None, digest=digest, counts=admitted
    )
    db.commit()
    return decision.model_copy(update={"decision_id": decision_id})


# =============================================================================
# EXECUTORS (contract args -> agent tool implementation; platform params injected)
# =============================================================================


def _coerce_envelope(tool_name: str, raw: Any) -> Dict[str, Any]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {"ok": True, "tool_name": tool_name, "data": {"text": raw[:4000]}}
        return parsed if isinstance(parsed, dict) else {"ok": True, "tool_name": tool_name, "data": parsed}
    if isinstance(raw, BaseModel):
        return raw.model_dump(mode="json")
    if isinstance(raw, dict):
        return raw
    return {"ok": True, "tool_name": tool_name, "data": raw}


def default_executor(tool_name: str, ctx: CallerContext) -> Executor:
    """Bind a contract-shaped argument dict to the agent tool implementation."""
    from services import agent_tools as at

    async def via_tool(tool_obj: Any, payload: Dict[str, Any]) -> Any:
        return await tool_obj.ainvoke(payload)

    if tool_name == "analyze_legal_requirements":
        return lambda a: via_tool(at.analyze_legal_requirements, {"domain": a["domain"], "location": a["jurisdiction"]})
    if tool_name in {"find_compatible_cofounders", "ecosystem_discovery_tool", "extract_document_text"}:
        return lambda a: via_tool(getattr(at, tool_name), {**a, "tenant_id": ctx.tenant_id})
    if tool_name == "score_idea_dimensions":
        async def score(a: Dict[str, Any]) -> Any:
            from contracts.tools import ScoreDimensionsOutput
            from services.dimensional_analyzer import DimensionalAnalyzer

            analyzer = DimensionalAnalyzer()
            context = {"raw_idea": a["raw_idea_text"], "problem_statement": a.get("problem_statement") or "",
                       "solution_concept": a.get("solution_concept") or ""}
            res = await asyncio.to_thread(analyzer.analyze_dimensions, context, tenant_id=ctx.tenant_id)
            out = ScoreDimensionsOutput(
                scores=res.get("scores", {}), explanations=res.get("explanations", {}),
                domains=list(res.get("domain", [])), domain_confidence=float(res.get("domain_confidence", 0.0)),
                overall_score=float(analyzer.calculate_overall_score(res.get("scores", {}))),
            )
            return ToolResult.success(tool_name=tool_name, data=out)
        return score
    if tool_name == "send_team_notification":
        from security.auth import scope_room_to_tenant

        # Bare room names are bound inside the caller's tenant; `other:room` was already denied
        # by the team_in_tenant policy rule (scope_room_to_tenant re-checks, defense in depth).
        return lambda a: via_tool(at.send_team_notification,
                                  {**a, "team_id": scope_room_to_tenant(ctx.tenant_id, a["team_id"])})
    if tool_name == "send_connection_email":
        async def connect(a: Dict[str, Any]) -> Any:
            from contracts.tools import SendConnectionEmailOutput
            from db.database import SessionLocal
            from exceptions import UserNotFoundError
            from services.connection_service import deliver_connection_request

            if ctx.actor_id is None:
                return ToolResult.failure(tool_name=tool_name, error_code=ToolErrorCode.AUTH_REQUIRED,
                                          error_summary="send_connection_email requires an authenticated sender")

            def run_sync() -> Any:
                with SessionLocal() as db:
                    return deliver_connection_request(
                        db, tenant_id=ctx.tenant_id, sender_id=ctx.actor_id, recipient_id=a["recipient_user_id"],
                        message=a["message"], idea_context=a.get("idea_context"),
                    )

            try:
                outcome = await asyncio.to_thread(run_sync)
            except UserNotFoundError:
                return ToolResult.failure(tool_name=tool_name, error_code=ToolErrorCode.NOT_FOUND,
                                          error_summary="recipient not found in your workspace")
            out = SendConnectionEmailOutput(recipient_user_id=outcome.recipient_id, connection_method=outcome.method,
                                            dispatched=outcome.dispatched, idempotency_key=a["idempotency_key"])
            return ToolResult.success(tool_name=tool_name, data=out, idempotency_key=a["idempotency_key"])
        return connect
    impl = getattr(at, tool_name, None)
    if impl is None or not hasattr(impl, "ainvoke"):
        async def unbound(_a: Dict[str, Any]) -> Any:
            return ToolResult.failure(tool_name=tool_name, error_code=ToolErrorCode.NOT_FOUND,
                                      error_summary=f"{tool_name} has no executor bound in this deployment")
        return unbound
    return lambda a: via_tool(impl, a)


# =============================================================================
# ENTRY POINT
# =============================================================================


def _failure(tool_name: str, code: ToolErrorCode, summary: str, *, retryable: bool = False,
             idempotency_key: Optional[str] = None, latency_ms: float = 0.0) -> Dict[str, Any]:
    return ToolResult.failure(tool_name=tool_name, error_code=code, error_summary=summary, retryable=retryable,
                              idempotency_key=idempotency_key, latency_ms=latency_ms).model_dump(mode="json")


def _deny_without_store(req: PolicyRequest, rule_id: str, reason: str, version: str) -> PolicyDecision:
    return PolicyDecision(effect="deny", rule_id=rule_id, reasons=[sanitize_error_summary(reason, 300)],
                          error_code=ToolErrorCode.POLICY_DENIED, policy_version=version, tool_name=req.tool_name)


async def guarded_tool_call(
    ctx: CallerContext,
    tool_name: str,
    args: Dict[str, Any],
    executor: Optional[Executor] = None,
    *,
    engine: Optional[PolicyEngine] = None,
    session_factory: Optional[Callable[[], Session]] = None,
    interrupt_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> InterceptedCall:
    started = time.perf_counter()
    elapsed = lambda: round((time.perf_counter() - started) * 1000.0, 2)
    if session_factory is None:
        from db.database import SessionLocal

        session_factory = SessionLocal
    req = PolicyRequest(
        tenant_id=ctx.tenant_id, actor_id=ctx.actor_id, actor_role=ctx.actor_role, tool_name=tool_name,
        args=dict(args or {}), run_id=ctx.run_id, node=ctx.node, hitl_available=ctx.hitl_enabled,
    )

    try:
        engine = engine or get_policy_engine()
    except PolicyConfigurationError as exc:
        logger.error("Policy engine unavailable; denying %s: %s", tool_name, exc)
        decision = _deny_without_store(req, "policy_unavailable", str(exc), "unloaded")
        return InterceptedCall("denied", _failure(tool_name, ToolErrorCode.POLICY_DENIED, decision.summary()), decision)

    try:
        with session_factory() as db:
            decision = decide(db, engine, req)
    except Exception as exc:  # audit store unreachable -> no unaudited tool calls
        logger.error("Policy audit store unavailable; denying %s: %s", tool_name, exc)
        decision = _deny_without_store(req, "audit_unavailable", "policy audit store unavailable", engine.version)
        return InterceptedCall("denied", _failure(tool_name, ToolErrorCode.POLICY_DENIED, decision.summary(),
                                                  retryable=True, latency_ms=elapsed()), decision)

    key = req.args.get("idempotency_key") if decision.tier == ToolRiskTier.EXTERNAL_MUTATING else None
    if decision.effect == "deny":
        return InterceptedCall(
            "denied",
            _failure(tool_name, decision.error_code or ToolErrorCode.POLICY_DENIED, decision.summary(),
                     retryable=decision.retryable, idempotency_key=key, latency_ms=elapsed()),
            decision,
        )

    response: Any = None
    if decision.requires_approval:
        from langgraph.types import interrupt

        spec = TOOL_REGISTRY[tool_name]
        response = (interrupt_fn or interrupt)(
            {
                "type": "hitl_approval_required",
                "tool_name": tool_name,
                "risk_tier": spec.annotations.risk_tier.value,
                "args": req.args,
                "idempotency_key": key,
                "run_id": req.run_id,
                "tenant_id": req.tenant_id,
                "policy_decision_id": decision.decision_id,
                "policy_rule_id": decision.rule_id,
                "policy_version": decision.policy_version,
            }
        )
        approved = isinstance(response, dict) and response.get("approved") is True
        with session_factory() as db:
            PolicyAuditStore.resolve(db, decision_id=decision.decision_id or "", resolution="approved" if approved else "rejected")
        if not approved:
            reason = response.get("reason") if isinstance(response, dict) else None
            return InterceptedCall(
                "rejected",
                _failure(tool_name, ToolErrorCode.POLICY_DENIED,
                         "rejected by human reviewer" + (f": {reason}" if reason else ""), idempotency_key=key,
                         latency_ms=elapsed()),
                decision,
                response,
            )

    run = executor or default_executor(tool_name, ctx)
    spec = TOOL_REGISTRY[tool_name]
    try:
        if decision.tier == ToolRiskTier.EXTERNAL_MUTATING:
            from services.agent_tools import execute_idempotent_tool

            with session_factory() as db:
                envelope = await execute_idempotent_tool(
                    db, tenant_id=req.tenant_id, idempotency_key=str(key), tool_name=tool_name, args=req.args,
                    executor_coro_factory=lambda: run(req.args),
                )
        else:
            envelope = _coerce_envelope(
                tool_name, await asyncio.wait_for(run(req.args), timeout=spec.annotations.timeout_seconds)
            )
    except asyncio.TimeoutError:
        envelope = _failure(tool_name, ToolErrorCode.TIMEOUT,
                            f"{tool_name} exceeded {spec.annotations.timeout_seconds:g}s", retryable=True,
                            latency_ms=elapsed())
    except Exception as exc:
        from exceptions import ConflictError

        if isinstance(exc, ConflictError):
            raise  # idempotency lease conflicts must surface to the worker (Sprint 3 contract)
        envelope = _failure(tool_name, ToolErrorCode.INTERNAL_ERROR, str(exc), retryable=True, idempotency_key=key,
                            latency_ms=elapsed())

    ok = bool(envelope.get("ok"))
    with session_factory() as db:
        PolicyAuditStore.resolve(db, decision_id=decision.decision_id or "", resolution="executed" if ok else "failed")
    return InterceptedCall("executed" if ok else "failed", envelope, decision, response)
