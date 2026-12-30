"""
Bounded tool-router agent loop (Sprint 7, internal runtime: no API route)
=========================================================================
The execution path the fine-tuned router SLM was trained for, and the runtime that
`evals/trajectory_eval.py` grades:

  for each founder turn (one durable run_id):
      planner(router messages) -> raw text
      -> production parse (strip <think>/fences, extract JSON) -> validate_tool_call(run_id)
      -> services.tool_interceptor.guarded_tool_call(node="tool_router")   # policy + audit + ledger
      -> on a REPAIRABLE failure: production repair layout
         [system, user, assistant(failed call), user(ToolResult envelope)] and one more attempt

Hard limits: `max_steps` (model calls, repairs included), `max_repairs` per turn, and a
`RunBudget` token/wall-clock breaker. Tier-2 calls stop at the HITL boundary: the default
`interrupt_fn` raises `RouterApprovalPending`, the turn ends `awaiting_approval`, and NOTHING
executes. The loop never approves anything itself.

The router contract is one tool call per founder request (no "finish" action), so a
multi-step task is a sequence of founder turns inside the same run.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence

from pydantic import ValidationError

from contracts.tools import (
    TOOL_REGISTRY,
    ToolCallRequest,
    ToolErrorCode,
    ToolResult,
    ToolRiskTier,
)
from exceptions import BudgetExceededError
from services.model_gateway import (
    ModelGateway,
    ModelTier,
    RunBudget,
    extract_json_payload,
    format_validation_feedback,
    strip_thinking_and_fences,
)
from services.tool_interceptor import CallerContext, Executor, guarded_tool_call
from services.tool_router import (
    TOOL_ROUTER_SYSTEM_PROMPT,
    ToolRouterKeyError,
    build_router_user_prompt,
    build_tool_repair_messages,
    validate_tool_call,
)

logger = logging.getLogger(__name__)

ROUTER_NODE = "tool_router"
# Failures the model can fix by itself; everything else (policy denials, approval, tenant
# violations) ends the turn without a retry.
REPAIRABLE_CODES = {ToolErrorCode.VALIDATION_ERROR.value}


@dataclass
class PlannerOutput:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    fallback_triggered: bool = False


class RouterPlanner(Protocol):
    async def propose(self, messages: List[Dict[str, str]], *, run_id: str) -> PlannerOutput: ...


class GatewayPlanner:
    """Live planner: one `ModelGateway.complete_messages` call per step (no hidden retries)."""

    def __init__(self, gateway: Optional[ModelGateway] = None, *, tier: ModelTier = ModelTier.TIER1,
                 temperature: Optional[float] = 0.0, max_tokens: Optional[int] = 512) -> None:
        from services.model_gateway import get_model_gateway

        self.gateway = gateway or get_model_gateway()
        self.tier, self.temperature, self.max_tokens = tier, temperature, max_tokens

    async def propose(self, messages: List[Dict[str, str]], *, run_id: str) -> PlannerOutput:
        res = await self.gateway.complete_messages(messages=messages, schema_model=ToolCallRequest, tier=self.tier,
                                                   task_name="tool_router", temperature=self.temperature,
                                                   max_tokens=self.max_tokens, task_type="tool_routing")
        return PlannerOutput(res.raw_text, res.prompt_tokens, res.completion_tokens, res.latency_ms)


class ScriptedPlanner:
    """Deterministic planner replaying fixed raw outputs (CI trajectory eval, tests)."""

    def __init__(self, outputs: Sequence[str | Callable[[str], str]], *, tokens_per_step: int = 0) -> None:
        self.outputs = list(outputs)
        self.tokens_per_step = tokens_per_step
        self.calls = 0

    async def propose(self, messages: List[Dict[str, str]], *, run_id: str) -> PlannerOutput:
        if self.calls >= len(self.outputs):
            raise RuntimeError("scripted planner exhausted (the loop asked for more steps than scripted)")
        item = self.outputs[self.calls]
        self.calls += 1
        text = item(run_id) if callable(item) else item
        return PlannerOutput(text, self.tokens_per_step, self.tokens_per_step)


class RouterApprovalPending(Exception):
    def __init__(self, payload: Dict[str, Any]) -> None:
        super().__init__(f"{payload.get('tool_name')} requires human approval")
        self.payload = payload


def pause_for_approval(payload: Dict[str, Any]) -> Any:
    raise RouterApprovalPending(payload)


@dataclass
class RouterStep:
    turn: int
    attempt: int
    raw_output: str
    tool_name: Optional[str] = None
    arguments: Optional[Dict[str, Any]] = None
    parse_error: Optional[str] = None
    status: str = "pending"  # executed|failed|denied|rejected|invalid|awaiting_approval
    error_code: Optional[str] = None
    rule_id: Optional[str] = None
    envelope: Optional[Dict[str, Any]] = None
    emitted_think_block: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class RouterOutcome:
    run_id: str
    steps: List[RouterStep] = field(default_factory=list)
    stopped: str = "completed"  # completed|max_steps|budget|awaiting_approval
    awaiting_approval: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def model_calls(self) -> int:
        return len(self.steps)

    @property
    def total_tokens(self) -> int:
        return sum(s.prompt_tokens + s.completion_tokens for s in self.steps)

    @property
    def executed_tools(self) -> List[str]:
        return [s.tool_name for s in self.steps if s.status == "executed" and s.tool_name]

    @property
    def attempted_tools(self) -> List[str]:
        return [s.tool_name for s in self.steps if s.tool_name]


def _parse_router_output(raw: str) -> Dict[str, Any]:
    """Production leniency (same as ModelGateway): strip <think>/fences, extract the JSON object."""
    return json.loads(extract_json_payload(strip_thinking_and_fences(raw)))


class ToolRouterLoop:
    def __init__(self, planner: RouterPlanner, *, max_steps: int = 6, max_repairs: int = 1,
                 budget: Optional[RunBudget] = None, interrupt_fn: Callable[[Dict[str, Any]], Any] = pause_for_approval,
                 executor_factory: Optional[Callable[[str, CallerContext], Executor]] = None,
                 session_factory: Optional[Callable[[], Any]] = None, engine: Any = None) -> None:
        self.planner = planner
        self.max_steps = max_steps
        self.max_repairs = max_repairs
        self.budget = budget
        self.interrupt_fn = interrupt_fn
        self.executor_factory = executor_factory
        self.session_factory = session_factory
        self.engine = engine

    async def run(self, ctx: CallerContext, turns: Sequence[str]) -> RouterOutcome:
        run_id = ctx.run_id or str(uuid.uuid4())
        ctx = CallerContext(tenant_id=ctx.tenant_id, actor_role=ctx.actor_role, actor_id=ctx.actor_id,
                            run_id=run_id, node=ROUTER_NODE, hitl_enabled=ctx.hitl_enabled)
        outcome = RouterOutcome(run_id=run_id)
        for turn_index, request in enumerate(turns):
            messages = ModelGateway._build_structured_messages(  # type: ignore[arg-type]
                None, TOOL_ROUTER_SYSTEM_PROMPT, build_router_user_prompt(run_id, request), ToolCallRequest
            )
            for attempt in range(self.max_repairs + 1):
                if outcome.model_calls >= self.max_steps:
                    outcome.stopped = "max_steps"
                    return outcome
                try:
                    if self.budget is not None:
                        self.budget.check_before_step()
                    out = await self.planner.propose(messages, run_id=run_id)
                    if self.budget is not None:
                        self.budget.record_usage(out.prompt_tokens, out.completion_tokens)
                except BudgetExceededError:
                    outcome.stopped = "budget"
                    return outcome
                step = RouterStep(turn=turn_index, attempt=attempt, raw_output=out.text,
                                  emitted_think_block="<think>" in out.text.lower(),
                                  prompt_tokens=out.prompt_tokens, completion_tokens=out.completion_tokens)
                outcome.steps.append(step)
                feedback = await self._execute(ctx, step, run_id)
                if step.status == "awaiting_approval":
                    # HITL boundary: the run pauses exactly like a LangGraph interrupt; nothing ran.
                    outcome.awaiting_approval.append(dict(step.envelope or {}))
                    outcome.stopped = "awaiting_approval"
                    return outcome
                if feedback is None or attempt >= self.max_repairs:
                    break  # turn finished (executed, denied, rejected) or repair budget spent
                messages = build_tool_repair_messages(run_id, request, out.text, feedback)
        return outcome

    async def _execute(self, ctx: CallerContext, step: RouterStep, run_id: str) -> Optional[str]:
        """Run one proposed call. Returns repair feedback (ToolResult JSON) or None if the turn ends."""
        try:
            data = _parse_router_output(step.raw_output)
            call, _ = validate_tool_call(data, run_id=run_id)
        except (ValueError, ValidationError, ToolRouterKeyError) as exc:
            step.status, step.error_code = "invalid", ToolErrorCode.VALIDATION_ERROR.value
            step.parse_error = format_validation_feedback(exc)[:600]
            step.tool_name = _safe_tool_name(step.raw_output)
            tool = step.tool_name if step.tool_name in TOOL_REGISTRY else "tool_router"
            return ToolResult.failure(tool_name=tool, error_code=ToolErrorCode.VALIDATION_ERROR,
                                      error_summary=step.parse_error, retryable=True).model_dump_json()
        step.tool_name, step.arguments = call.tool_name, dict(call.arguments)
        executor = self.executor_factory(call.tool_name, ctx) if self.executor_factory else None
        try:
            result = await guarded_tool_call(ctx, call.tool_name, dict(call.arguments), executor,
                                             engine=self.engine, session_factory=self.session_factory,
                                             interrupt_fn=self.interrupt_fn)
        except RouterApprovalPending as pending:
            spec = TOOL_REGISTRY[call.tool_name]
            assert spec.annotations.risk_tier == ToolRiskTier.EXTERNAL_MUTATING  # only Tier-2 can pause
            step.status, step.error_code = "awaiting_approval", "APPROVAL_REQUIRED"
            step.rule_id = str(pending.payload.get("policy_rule_id") or "approval_required")
            step.envelope = {k: pending.payload.get(k) for k in
                             ("tool_name", "idempotency_key", "run_id", "policy_decision_id", "policy_version")}
            return None
        step.status = result.status
        step.envelope = result.envelope
        step.rule_id = result.decision.rule_id
        step.error_code = None if result.ok else result.envelope.get("error_code")
        if not result.ok and step.error_code in REPAIRABLE_CODES:
            return json.dumps(result.envelope, default=str)
        return None


def _safe_tool_name(raw: str) -> Optional[str]:
    try:
        data = _parse_router_output(raw)
    except ValueError:
        return None
    name = data.get("tool_name") if isinstance(data, dict) else None
    return name if isinstance(name, str) else None
