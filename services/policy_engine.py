"""
Deterministic Policy-as-Code engine (Sprint 5)
==============================================
Evaluates a `PolicyRequest` against `policies/tool_policy.json` with no LLM in the loop.
Rules run in a fixed order and the FIRST failing rule decides (`rule_id` names it):

  1. unknown_tool           tool missing from TOOL_REGISTRY or the policy (default deny)
  2. role_not_permitted     actor role not in the tool's `roles`
  3. node_not_permitted     least privilege: the calling node may not use this tool
  4. contract_violation     args fail the tool's strict Pydantic input model
  5. idempotency_key_mismatch  Tier-2 key is not `<run_id>:<tool_name>` for THIS run
  6. <arg rule>             team/recipient/artifact tenancy, self-email, outbound content scan
  7. rate_limited           admitted calls in the window >= max_calls
  8. approval_unavailable   approval required but the caller has no HITL channel
     approval_required      -> effect `require_approval` (LangGraph interrupt)
  9. allowed

Loading fails closed: a policy that is missing a registered tool, names an unknown tool or
node target, disagrees with a contract's risk tier, or drops HITL from an EXTERNAL_MUTATING
tool raises `PolicyConfigurationError`, and the interceptor then denies every call.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol

from pydantic import ValidationError

from contracts.policy import (
    ArgRule,
    PolicyDecision,
    PolicyDocument,
    PolicyRequest,
    ToolPolicy,
)
from contracts.tools import (
    TOOL_REGISTRY,
    ToolErrorCode,
    ToolRiskTier,
    make_idempotency_key,
)
from services.model_gateway import format_validation_feedback

REPO_ROOT = Path(__file__).resolve().parents[1]

# Credentials that must never leave the platform in an outbound message.
SECRET_PATTERNS = [
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("openai_style_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("password_assignment", re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key)\s*[:=]\s*\S{6,}")),
]


class PolicyConfigurationError(RuntimeError):
    """The policy document is invalid or inconsistent with the tool contracts."""


class PolicyFacts(Protocol):
    """Read-only facts the arg rules need (backed by PostgreSQL in production)."""

    def user_tenant(self, user_id: int) -> Optional[str]: ...

    def artifact_tenant(self, artifact_id: str) -> Optional[str]: ...


class NoFacts:
    """Facts provider for contexts with no DB: every tenancy lookup fails closed."""

    def user_tenant(self, user_id: int) -> Optional[str]:
        return None

    def artifact_tenant(self, artifact_id: str) -> Optional[str]:
        return None


def args_sha256(args: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def scan_outbound_content(text: str) -> List[str]:
    """Reasons an outbound message must not be sent (prompt-injection relay or credential leak)."""
    from services.prompt_injection import scan_for_prompt_injection

    reasons = [f"injection:{r}" for r in scan_for_prompt_injection(text).reasons]
    reasons += [f"secret:{name}" for name, pattern in SECRET_PATTERNS if pattern.search(text)]
    return reasons


class PolicyEngine:
    def __init__(self, document: PolicyDocument, *, source_sha256: str = "") -> None:
        self.document = document
        self.version = document.version
        self.source_sha256 = source_sha256
        self._check_consistency()

    # ------------------------------------------------------------------ loading

    @classmethod
    def from_file(cls, path: str | Path) -> "PolicyEngine":
        p = Path(path)
        if not p.is_absolute():
            p = REPO_ROOT / p
        try:
            raw = p.read_bytes()
            doc = PolicyDocument.model_validate_json(raw)
        except FileNotFoundError as exc:
            raise PolicyConfigurationError(f"policy file not found: {p.name}") from exc
        except ValidationError as exc:
            raise PolicyConfigurationError(f"invalid policy document: {format_validation_feedback(exc)}") from exc
        return cls(doc, source_sha256=hashlib.sha256(raw).hexdigest())

    def _check_consistency(self) -> None:
        tools = self.document.tools
        missing = sorted(set(TOOL_REGISTRY) - set(tools))
        unknown = sorted(set(tools) - set(TOOL_REGISTRY))
        if missing:
            raise PolicyConfigurationError(f"policy has no entry for registered tools: {missing}")
        if unknown:
            raise PolicyConfigurationError(f"policy references unregistered tools: {unknown}")
        for name, pol in tools.items():
            ann = TOOL_REGISTRY[name].annotations
            if pol.tier != ann.risk_tier:
                raise PolicyConfigurationError(
                    f"{name}: policy tier {pol.tier.value} != contract tier {ann.risk_tier.value}"
                )
            if (ann.requires_hitl or ann.risk_tier == ToolRiskTier.EXTERNAL_MUTATING) and pol.approval != "required":
                raise PolicyConfigurationError(f"{name}: EXTERNAL_MUTATING / HITL tools must require approval")
            fields = TOOL_REGISTRY[name].input_model.model_fields
            for rule in pol.arg_rules:
                if rule.arg not in fields:
                    raise PolicyConfigurationError(f"{name}: arg rule {rule.rule} targets unknown arg {rule.arg!r}")
        for node, allowed in self.document.nodes.items():
            bad = sorted(set(allowed) - set(TOOL_REGISTRY))
            if bad:
                raise PolicyConfigurationError(f"node {node!r} allows unregistered tools: {bad}")

    # ------------------------------------------------------------------ helpers

    def tool_policy(self, tool_name: str) -> Optional[ToolPolicy]:
        return self.document.tools.get(tool_name)

    def advertised_tools(self, role: str, node: Optional[str]) -> List[str]:
        """Registry tools this role may call from this node (discovery filter; NOT authorization:
        every call is still fully evaluated)."""
        allowed_in_node = None if node is None else set(self.document.nodes.get(node, []))
        return [
            name for name in TOOL_REGISTRY
            if (pol := self.document.tools.get(name)) is not None and role in pol.roles
            and (allowed_in_node is None or name in allowed_in_node)
        ]

    def _decide(self, req: PolicyRequest, effect: str, rule_id: str, reasons: List[str],
                error_code: Optional[ToolErrorCode] = None, retryable: bool = False) -> PolicyDecision:
        spec = TOOL_REGISTRY.get(req.tool_name)
        return PolicyDecision(
            effect=effect,  # type: ignore[arg-type]
            rule_id=rule_id,
            reasons=reasons,
            error_code=error_code,
            retryable=retryable,
            policy_version=self.version,
            tool_name=req.tool_name,
            tier=spec.annotations.risk_tier if spec else None,
        )

    def _deny(self, req: PolicyRequest, rule_id: str, reason: str,
              code: ToolErrorCode = ToolErrorCode.POLICY_DENIED, retryable: bool = False) -> PolicyDecision:
        return self._decide(req, "deny", rule_id, [reason], code, retryable)

    def _check_arg_rule(self, rule: ArgRule, req: PolicyRequest, facts: PolicyFacts) -> Optional[str]:
        value = req.args.get(rule.arg)
        if rule.rule == "team_in_tenant":
            room = str(value or "").strip()
            if not room:
                return "team_id is empty"
            if ":" in room and room.split(":", 1)[0] != req.tenant_id:
                return "team room belongs to another workspace"
            return None
        if rule.rule == "recipient_in_tenant":
            if not isinstance(value, int) or facts.user_tenant(value) != req.tenant_id:
                return "recipient is not a member of your workspace"
            return None
        if rule.rule == "recipient_not_self":
            if req.actor_id is not None and value == req.actor_id:
                return "cannot send a connection email to yourself"
            return None
        if rule.rule == "artifact_in_tenant":
            if not isinstance(value, str) or facts.artifact_tenant(value) != req.tenant_id:
                return "artifact is not in your workspace"
            return None
        if rule.rule == "outbound_content_safe":
            if value is None:
                return None
            found = scan_outbound_content(str(value))
            return f"{rule.arg} blocked: {', '.join(found)}" if found else None
        return f"unknown arg rule {rule.rule}"  # unreachable: Literal-typed

    # ------------------------------------------------------------------ evaluation

    def evaluate(
        self,
        req: PolicyRequest,
        facts: Optional[PolicyFacts] = None,
        *,
        rate_counter: Optional[Callable[[ToolPolicy], int]] = None,
    ) -> PolicyDecision:
        facts = facts or NoFacts()
        spec = TOOL_REGISTRY.get(req.tool_name)
        pol = self.tool_policy(req.tool_name)
        if spec is None or pol is None:
            return self._deny(req, "unknown_tool", f"tool {req.tool_name!r} is not registered (default deny)")
        if req.actor_role not in pol.roles:
            return self._deny(req, "role_not_permitted", f"role {req.actor_role!r} may not call {req.tool_name}")
        if req.node is not None:
            allowed = self.document.nodes.get(req.node)
            if allowed is None:
                return self._deny(req, "node_not_permitted", f"unknown node {req.node!r} (default deny)")
            if req.tool_name not in allowed:
                return self._deny(req, "node_not_permitted", f"node {req.node!r} may not call {req.tool_name}")
        try:
            validated = spec.input_model.model_validate(req.args)
        except ValidationError as exc:
            return self._deny(req, "contract_violation", format_validation_feedback(exc),
                              ToolErrorCode.VALIDATION_ERROR, retryable=True)
        if spec.annotations.risk_tier == ToolRiskTier.EXTERNAL_MUTATING:
            key = getattr(validated, "idempotency_key", None)
            try:
                expected = make_idempotency_key(req.run_id or "", req.tool_name)
            except (KeyError, ValueError):
                expected = None
            if expected is None or key != expected:
                return self._deny(req, "idempotency_key_mismatch",
                                  f"idempotency_key must be '<run_id>:{req.tool_name}' for this run")
        for rule in pol.arg_rules:
            problem = self._check_arg_rule(rule, req, facts)
            if problem:
                return self._deny(req, rule.rule, problem)
        if pol.rate_limit is not None and rate_counter is not None:
            used = rate_counter(pol)
            if used >= pol.rate_limit.max_calls:
                return self._deny(
                    req, "rate_limited",
                    f"{used}/{pol.rate_limit.max_calls} calls in the last {pol.rate_limit.window_seconds}s",
                    ToolErrorCode.RATE_LIMITED, retryable=True,
                )
        if pol.approval == "required":
            if not req.hitl_available:
                return self._deny(req, "approval_unavailable",
                                  "human approval is required but this run has no HITL approval channel")
            return self._decide(req, "require_approval", "approval_required",
                                [f"{req.tool_name} is {pol.tier.value}: human approval required"])
        return self._decide(req, "allow", "allowed", [])


_ENGINE: Optional[PolicyEngine] = None


def get_policy_engine() -> PolicyEngine:
    """Process-wide engine loaded from `settings.TOOL_POLICY_PATH` (raises on bad config)."""
    global _ENGINE
    if _ENGINE is None:
        from config import settings

        _ENGINE = PolicyEngine.from_file(settings.TOOL_POLICY_PATH)
    return _ENGINE


def set_policy_engine(engine: Optional[PolicyEngine]) -> None:
    """Test hook: install (or clear with None) the process-wide engine."""
    global _ENGINE
    _ENGINE = engine
