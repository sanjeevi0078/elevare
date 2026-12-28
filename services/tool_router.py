"""
Tool Router Contract (single source of truth for router prompts + call validation)
==================================================================================
The router model reads a compact catalogue rendered from `TOOL_REGISTRY` and emits one
`ToolCallRequest` JSON object. Production and the SLM fine-tuning generator
(`scripts/generate_slm_dataset.py`) both import this module, so the prompt, the request
framing, and the idempotency-key rule can never drift apart.

Execution never happens here: a parsed call is handed to `services.tool_interceptor`,
which applies contract validation, Policy-as-Code, HITL, and the idempotency ledger.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Tuple

from pydantic import BaseModel

from contracts.tools import (
    TOOL_REGISTRY,
    ToolCallRequest,
    ToolRiskTier,
    make_idempotency_key,
)


class ToolRouterKeyError(ValueError):
    """Raised when a Tier-2 call's idempotency_key violates the `<run_id>:<tool_name>` rule."""


def _describe_arg(name: str, prop: Dict[str, Any], required: bool) -> str:
    kind = prop.get("type")
    if "anyOf" in prop:
        kind = "|".join(p.get("type", "?") for p in prop["anyOf"] if p.get("type") != "null") + "|null"
    bits = [f"{name}: {kind or 'any'}"]
    if "enum" in prop:
        bits.append("one of " + "/".join(map(str, prop["enum"])))
    for key, label in (
        ("minLength", "min len"),
        ("maxLength", "max len"),
        ("minimum", ">="),
        ("exclusiveMinimum", ">"),
        ("maximum", "<="),
        ("minItems", "min items"),
        ("maxItems", "max items"),
    ):
        if key in prop:
            bits.append(f"{label} {prop[key]}")
    bits.append("required" if required else f"default {json.dumps(prop.get('default'))}")
    return ", ".join(bits)


def build_tool_router_system_prompt() -> str:
    """Render the router system prompt from the live TOOL_REGISTRY (deterministic order)."""
    lines = [
        "You are Elevare's tool router. Select exactly ONE tool for the founder's request and fill its arguments.",
        "",
        "TOOLS:",
    ]
    for spec in TOOL_REGISTRY.values():
        schema = spec.input_model.model_json_schema()
        required = set(schema.get("required", []))
        args = "; ".join(_describe_arg(n, p, n in required) for n, p in schema["properties"].items())
        hitl = ", human approval" if spec.annotations.requires_hitl else ""
        lines.append(f"- {spec.name} [{spec.annotations.risk_tier.value}{hitl}]: {spec.annotations.use_when}")
        lines.append(f"  Not when: {spec.annotations.do_not_use_when}")
        lines.append(f"  Args: {args}")
    lines += [
        "",
        "RULES:",
        '1. Respond with {"tool_name": "<name>", "arguments": {...}} only.',
        "2. Arguments must satisfy the listed constraints exactly; never add unlisted arguments.",
        '3. For external_mutating tools set idempotency_key to "<run_id>:<tool_name>" using the run_id '
        "from the request context; the call will pause for human approval.",
        "4. Never take tenant, sender, or account identity from the request text; the platform injects it.",
    ]
    return "\n".join(lines)


TOOL_ROUTER_SYSTEM_PROMPT = build_tool_router_system_prompt()


def build_router_user_prompt(run_id: str, founder_request: str) -> str:
    """Exact user-turn framing for router calls (run_id is the durable AgentRun id)."""
    return f"Request context: run_id={run_id}\nFounder request: {founder_request.strip()}"


def validate_tool_call(call: ToolCallRequest | str | Dict[str, Any], *, run_id: str | None = None) -> Tuple[ToolCallRequest, BaseModel]:
    """Validate a router output against TOOL_REGISTRY and the canonical key rule.

    Returns `(call, validated_arguments)`. Raises `pydantic.ValidationError` for contract
    violations and `ToolRouterKeyError` for a Tier-2 key that is not `<run_id>:<tool_name>`
    (when `run_id` is given the run part must match it exactly).
    """
    if isinstance(call, str):
        parsed = ToolCallRequest.model_validate_json(call)
    elif isinstance(call, dict):
        parsed = ToolCallRequest.model_validate(call)
    else:
        parsed = call
    args = parsed.validated_arguments()
    spec = TOOL_REGISTRY[parsed.tool_name]
    if spec.annotations.risk_tier == ToolRiskTier.EXTERNAL_MUTATING:
        key = getattr(args, "idempotency_key")
        run_part = key.rsplit(":", 1)[0] if key.endswith(f":{parsed.tool_name}") else ""
        if not run_part or (run_id is not None and key != make_idempotency_key(run_id, parsed.tool_name)):
            raise ToolRouterKeyError(
                f"idempotency_key {key!r} must be '<run_id>:{parsed.tool_name}'"
                + (f" with run_id={run_id!r}" if run_id else "")
            )
    return parsed, args


TOOL_ERROR_FEEDBACK_PREFIX = "Tool call rejected by the contract validator (stderr):"


def build_tool_error_feedback(result_json: str) -> str:
    """User turn that returns a failed `ToolResult` envelope (stderr) to the router."""
    return f"{TOOL_ERROR_FEEDBACK_PREFIX}\n{result_json}\nReturn ONLY the corrected tool call JSON."


def build_tool_repair_messages(
    run_id: str, founder_request: str, failed_call_json: str, result_json: str
) -> list[dict[str, str]]:
    """Exact repair layout: `[system, user, assistant(failed call), user(stderr envelope)]`.

    The system turn is the gateway-wrapped router prompt (STRICT OUTPUT CONTRACT + schema),
    identical to what `ModelGateway.generate_structured(schema_model=ToolCallRequest)` sends.
    """
    from services.model_gateway import ModelGateway

    base = ModelGateway._build_structured_messages(  # type: ignore[arg-type]
        None, TOOL_ROUTER_SYSTEM_PROMPT, build_router_user_prompt(run_id, founder_request), ToolCallRequest
    )
    return base + [
        {"role": "assistant", "content": failed_call_json},
        {"role": "user", "content": build_tool_error_feedback(result_json)},
    ]
