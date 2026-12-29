"""
Policy-as-Code contracts (Sprint 5)
===================================
Typed schema for `policies/tool_policy.json` and the decisions the deterministic
`services.policy_engine.PolicyEngine` produces. No LLM is involved anywhere in a decision.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from contracts.tools import ToolErrorCode, ToolRiskTier

PolicyEffect = Literal["allow", "deny", "require_approval"]
ActorRole = Literal["founder", "admin"]
ArgRuleName = Literal[
    "team_in_tenant",
    "recipient_in_tenant",
    "recipient_not_self",
    "outbound_content_safe",
    "artifact_in_tenant",
]


class RateLimitRule(BaseModel):
    max_calls: int = Field(..., ge=1, le=100_000)
    window_seconds: int = Field(..., ge=1, le=86_400 * 31)
    model_config = ConfigDict(frozen=True, extra="forbid")


class ArgRule(BaseModel):
    rule: ArgRuleName
    arg: str = Field(..., min_length=1, max_length=64)
    model_config = ConfigDict(frozen=True, extra="forbid")


class ToolPolicy(BaseModel):
    tier: ToolRiskTier
    roles: List[ActorRole] = Field(..., min_length=1)
    approval: Literal["none", "required"] = "none"
    rate_limit: Optional[RateLimitRule] = None
    arg_rules: List[ArgRule] = Field(default_factory=list)
    model_config = ConfigDict(frozen=True, extra="forbid")


class PolicyDocument(BaseModel):
    version: str = Field(..., min_length=1, max_length=40)
    default_effect: Literal["deny"] = "deny"
    tools: Dict[str, ToolPolicy]
    nodes: Dict[str, List[str]] = Field(
        ..., description="Least-privilege allowlist: workflow node / entry point -> tools it may call."
    )
    model_config = ConfigDict(frozen=True, extra="forbid")


class PolicyRequest(BaseModel):
    tenant_id: str = Field(..., min_length=1, max_length=64)
    actor_id: Optional[int] = Field(default=None, ge=1)
    actor_role: str = Field(..., min_length=1, max_length=32)
    tool_name: str = Field(..., min_length=1, max_length=100)
    args: Dict[str, Any] = Field(default_factory=dict)
    run_id: Optional[str] = Field(default=None, max_length=128)
    node: Optional[str] = Field(default=None, max_length=80)
    hitl_available: bool = True
    model_config = ConfigDict(extra="forbid")


class PolicyDecision(BaseModel):
    effect: PolicyEffect
    rule_id: str = Field(..., min_length=1, max_length=80)
    reasons: List[str] = Field(default_factory=list)
    error_code: Optional[ToolErrorCode] = None
    retryable: bool = False
    policy_version: str
    tool_name: str
    tier: Optional[ToolRiskTier] = None
    decision_id: Optional[str] = None
    replayed: bool = False
    model_config = ConfigDict(extra="forbid")

    @property
    def allowed(self) -> bool:
        return self.effect == "allow"

    @property
    def requires_approval(self) -> bool:
        return self.effect == "require_approval"

    def summary(self) -> str:
        detail = "; ".join(self.reasons) if self.reasons else self.effect
        return f"policy:{self.rule_id}: {detail}"
