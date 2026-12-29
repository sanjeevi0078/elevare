"""
Strict Pydantic v2 Tool Contracts & Schema Registry
===================================================

Every tool callable by Elevare's reasoning plane or exposed via MCP is declared
here with:
1. Strict Pydantic v2 input and output models (`extra="forbid"`).
2. Typed `ToolResult[T]` envelope with sanitized, bounded error feedback (<=500 chars).
3. Risk classification (`READ_ONLY`, `INTERNAL_WRITE`, `EXTERNAL_MUTATING`) and
   structural invariants (all `EXTERNAL_MUTATING` tools MUST require HITL approval
   and an `idempotency_key`).
4. Standard JSON Schema export helpers (`export_schema()`, `export_all_tool_schemas()`,
   `to_openai_tool_definition()`, `export_openai_tools()`) for Sprint 2 constrained
   decoding and custom SLM fine-tuning dataset generation.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Dict, Generic, List, Literal, Optional, Set, Type, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from models.idea_model import DomainLiteral

T = TypeVar("T")

MAX_ERROR_SUMMARY_LEN = 500
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_error_summary(raw: str, max_len: int = MAX_ERROR_SUMMARY_LEN) -> str:
    """Strip control chars, collapse whitespace, and cap length so stack traces
    never flood the LLM context window."""
    cleaned = _CONTROL_CHARS_RE.sub("", str(raw or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


class ToolRiskTier(str, Enum):
    """Policy-as-Code risk classification enforced outside the LLM."""

    READ_ONLY = "read_only"
    INTERNAL_WRITE = "internal_write"
    EXTERNAL_MUTATING = "external_mutating"


class ToolErrorCode(str, Enum):
    """Structured error taxonomy returned to the reasoning loop for self-recovery."""

    VALIDATION_ERROR = "VALIDATION_ERROR"
    POLICY_DENIED = "POLICY_DENIED"
    TENANT_MISMATCH = "TENANT_MISMATCH"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    NOT_FOUND = "NOT_FOUND"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ToolAnnotations(BaseModel):
    """MCP-aligned & Policy-as-Code tool metadata."""

    read_only_hint: bool
    destructive_hint: bool = False
    idempotent_hint: bool = True
    open_world_hint: bool = False
    risk_tier: ToolRiskTier
    requires_hitl: bool = False
    use_when: str = Field(..., min_length=10, description="Exact conditions when the model SHOULD call this tool.")
    do_not_use_when: str = Field(..., min_length=10, description="Exact conditions when the model MUST NOT call this tool.")
    timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    max_output_bytes: int = Field(default=16_384, ge=256, le=262_144)

    model_config = ConfigDict(frozen=True, extra="forbid")

    @model_validator(mode="after")
    def _enforce_policy_invariants(self) -> "ToolAnnotations":
        if self.risk_tier == ToolRiskTier.READ_ONLY:
            if not self.read_only_hint:
                raise ValueError("READ_ONLY tools must set read_only_hint=True")
            if self.destructive_hint:
                raise ValueError("READ_ONLY tools cannot set destructive_hint=True")
        elif self.risk_tier == ToolRiskTier.EXTERNAL_MUTATING:
            if self.read_only_hint:
                raise ValueError("EXTERNAL_MUTATING tools must set read_only_hint=False")
            if not self.requires_hitl:
                raise ValueError("EXTERNAL_MUTATING tools must enforce requires_hitl=True")
        return self


class ToolCallContext(BaseModel):
    """Authoritative execution context propagated from verified JWT / MCP _meta."""

    tenant_id: str = Field(..., min_length=1, max_length=64)
    actor_id: int = Field(..., ge=1)
    actor_role: Literal["founder", "admin"]
    run_id: str = Field(..., min_length=1, max_length=128)
    step_id: str = Field(default="step-0", min_length=1, max_length=128)
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=128)
    traceparent: Optional[str] = Field(default=None, max_length=256)

    model_config = ConfigDict(frozen=True, extra="forbid")


class ToolResult(BaseModel, Generic[T]):
    """Strict, bounded tool execution envelope returned to orchestrators and LLMs."""

    ok: bool
    tool_name: str = Field(..., min_length=1, max_length=100)
    data: Optional[T] = None
    artifact_uri: Optional[str] = Field(
        default=None,
        description="External object storage URI when full payload exceeds inline context budget.",
    )
    error_code: Optional[ToolErrorCode] = None
    error_summary: Optional[str] = Field(
        default=None,
        max_length=MAX_ERROR_SUMMARY_LEN,
        description="Sanitized, concise failure diagnostic (<=500 chars).",
    )
    retryable: bool = False
    retry_hint: Optional[str] = Field(default=None, max_length=300)
    latency_ms: float = Field(default=0.0, ge=0.0)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)

    model_config = ConfigDict(extra="forbid")

    @field_validator("error_summary", mode="before")
    @classmethod
    def _sanitize_error_summary(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        return sanitize_error_summary(str(v), MAX_ERROR_SUMMARY_LEN)

    @model_validator(mode="after")
    def _validate_envelope_consistency(self) -> "ToolResult[T]":
        if self.ok:
            if self.error_code is not None:
                raise ValueError("Successful ToolResult cannot carry error_code")
            if self.error_summary is not None:
                raise ValueError("Successful ToolResult cannot carry error_summary")
        else:
            if self.error_code is None:
                raise ValueError("Failed ToolResult must include error_code")
            if not self.error_summary:
                raise ValueError("Failed ToolResult must include non-empty error_summary")
        return self

    @classmethod
    def success(
        cls,
        *,
        tool_name: str,
        data: T,
        latency_ms: float = 0.0,
        artifact_uri: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> "ToolResult[T]":
        return cls(
            ok=True,
            tool_name=tool_name,
            data=data,
            artifact_uri=artifact_uri,
            latency_ms=round(max(0.0, latency_ms), 2),
            idempotency_key=idempotency_key,
        )

    @classmethod
    def failure(
        cls,
        *,
        tool_name: str,
        error_code: ToolErrorCode,
        error_summary: str,
        retryable: bool = False,
        retry_hint: Optional[str] = None,
        latency_ms: float = 0.0,
        idempotency_key: Optional[str] = None,
    ) -> "ToolResult[Any]":
        return cls(
            ok=False,
            tool_name=tool_name,
            data=None,
            error_code=error_code,
            error_summary=sanitize_error_summary(error_summary),
            retryable=retryable,
            retry_hint=retry_hint[:300] if retry_hint else None,
            latency_ms=round(max(0.0, latency_ms), 2),
            idempotency_key=idempotency_key,
        )


# =============================================================================
# TOOL INPUT & OUTPUT CONTRACTS (ALL strict Pydantic v2 with extra="forbid")
# =============================================================================


class ValidateIdeaInput(BaseModel):
    raw_idea_text: str = Field(..., min_length=10, max_length=5000, description="Founder's raw startup idea description.")
    model_config = ConfigDict(extra="forbid")


class ValidateIdeaOutput(BaseModel):
    idea_title: str = Field(..., max_length=120)
    problem_statement: str
    solution_concept: str
    target_user: str
    core_domain: DomainLiteral
    suggested_location: Optional[str] = None
    initial_feasibility_score: float = Field(..., ge=0.0, le=5.0)
    market_viability_score: float = Field(..., ge=0.0, le=5.0)
    overall_confidence_score: float = Field(..., ge=0.0, le=5.0)
    nlp_suggestions: List[str] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid")


class ScoreDimensionsInput(BaseModel):
    raw_idea_text: str = Field(..., min_length=10, max_length=5000)
    problem_statement: Optional[str] = Field(default=None, max_length=2000)
    solution_concept: Optional[str] = Field(default=None, max_length=2000)
    model_config = ConfigDict(extra="forbid")


class ScoreDimensionsOutput(BaseModel):
    scores: Dict[str, Any]
    explanations: Dict[str, str] = Field(default_factory=dict)
    domains: List[str] = Field(default_factory=list)
    domain_confidence: float = Field(..., ge=0.0, le=1.0)
    overall_score: float = Field(..., ge=0.0, le=1.0)
    model_config = ConfigDict(extra="forbid")


class FindCofoundersInput(BaseModel):
    domain: str = Field(..., min_length=2, max_length=80, description="Primary startup vertical, e.g., 'Fintech' or 'HealthTech'.")
    skills_needed: List[str] = Field(..., min_length=1, max_length=15, description="Required technical or business skills.")
    top_k: int = Field(default=5, ge=1, le=20)
    model_config = ConfigDict(extra="forbid")


class CofounderCandidateSummary(BaseModel):
    """Sanitized candidate summary — strictly excludes email/private PII."""

    user_id: int
    name: str
    location: Optional[str] = None
    interest: Optional[str] = None
    skills: List[str] = Field(default_factory=list)
    match_score: float = Field(..., ge=0.0, le=1.0)
    model_config = ConfigDict(extra="forbid")


class FindCofoundersOutput(BaseModel):
    domain: str
    total_found: int = Field(..., ge=0)
    candidates: List[CofounderCandidateSummary] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid")


class MarketProfileInput(BaseModel):
    domain: DomainLiteral = Field(..., description="Normalized startup vertical.")
    location: str = Field(default="GLOBAL", min_length=2, max_length=80)
    model_config = ConfigDict(extra="forbid")


class MarketProfileOutput(BaseModel):
    cache_key: str
    core_domain: DomainLiteral
    location: str
    market_viability_score: float = Field(..., ge=0.0, le=5.0)
    raw_trend_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    raw_competitor_count: Optional[int] = Field(default=None, ge=0)
    rationale: str
    model_config = ConfigDict(extra="forbid")


class ChunkCitation(BaseModel):
    chunk_id: str
    document_id: str
    source: str
    score: Optional[float] = None
    excerpt: str = Field(..., max_length=600)
    model_config = ConfigDict(extra="forbid")


class KnowledgeQueryInput(BaseModel):
    query: str = Field(..., min_length=3, max_length=1000, description="Focused startup knowledge search query.")
    top_k: int = Field(default=3, ge=1, le=10)
    model_config = ConfigDict(extra="forbid")


class KnowledgeQueryOutput(BaseModel):
    query: str
    answer: str
    citations: List[ChunkCitation] = Field(default_factory=list)
    citations_verified: bool = Field(
        default=True,
        description="False when the model cited ids outside the tenant-authorized retrieval set.",
    )
    invalid_citations: List[str] = Field(
        default_factory=list,
        description="Fabricated or cross-tenant citation ids stripped from the answer.",
    )
    model_config = ConfigDict(extra="forbid")


class FundingOptionsInput(BaseModel):
    domain: str = Field(..., min_length=2, max_length=80)
    stage: Literal["pre-seed", "seed", "series-a"] = Field(default="pre-seed")
    model_config = ConfigDict(extra="forbid")


class FundingOptionsOutput(BaseModel):
    domain: str
    stage: str
    recommended_sources: List[str]
    typical_round_range: str
    next_steps: List[str]
    model_config = ConfigDict(extra="forbid")


class LegalComplianceInput(BaseModel):
    domain: str = Field(..., min_length=2, max_length=80)
    jurisdiction: str = Field(default="United States", min_length=2, max_length=80)
    model_config = ConfigDict(extra="forbid")


class LegalComplianceOutput(BaseModel):
    domain: str
    jurisdiction: str
    entity_recommendation: str
    industry_regulations: List[str]
    privacy_requirements: List[str]
    essential_documents: List[str]
    disclaimer: str
    model_config = ConfigDict(extra="forbid")


class TeamNotificationInput(BaseModel):
    team_id: str = Field(..., min_length=1, max_length=100, description="Tenant-scoped collaboration room identifier.")
    message: str = Field(..., min_length=1, max_length=500, description="Concise notification text.")
    idempotency_key: str = Field(..., min_length=8, max_length=128, description="Deterministic dedup key preventing duplicate broadcasts.")
    model_config = ConfigDict(extra="forbid")


class TeamNotificationOutput(BaseModel):
    team_id: str
    delivered: bool
    idempotency_key: str
    model_config = ConfigDict(extra="forbid")


class SendConnectionEmailInput(BaseModel):
    recipient_user_id: int = Field(..., ge=1, description="Target cofounder user ID within authorized tenant scope.")
    message: str = Field(..., min_length=10, max_length=2000)
    idea_context: Optional[str] = Field(default=None, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=128, description="Deterministic dedup key preventing duplicate emails.")
    model_config = ConfigDict(extra="forbid")


class SendConnectionEmailOutput(BaseModel):
    recipient_user_id: int
    connection_method: Literal["email", "linkedin", "github", "none"]
    dispatched: bool
    idempotency_key: str
    model_config = ConfigDict(extra="forbid")


class UnitEconomicsInput(BaseModel):
    """Startup unit-economics model; computed inside the isolated sandbox (Sprint 5)."""

    arpu_monthly: float = Field(..., gt=0.0, le=1_000_000.0, description="Average revenue per customer per month (USD).")
    gross_margin_pct: float = Field(..., ge=0.0, le=100.0)
    monthly_churn_pct: float = Field(..., gt=0.0, le=100.0, description="Monthly logo churn in percent, e.g. 3 for 3%.")
    cac: float = Field(default=0.0, ge=0.0, le=10_000_000.0, description="Blended customer acquisition cost (USD).")
    cash_on_hand: float = Field(default=0.0, ge=0.0, le=10_000_000_000.0)
    monthly_net_burn: float = Field(default=0.0, ge=0.0, le=1_000_000_000.0)
    total_addressable_customers: Optional[int] = Field(default=None, ge=1, le=10_000_000_000)
    serviceable_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    obtainable_pct: float = Field(default=1.0, gt=0.0, le=100.0)
    custom_metrics: Dict[str, str] = Field(
        default_factory=dict,
        max_length=5,
        description="Optional named arithmetic formulas over computed metrics, e.g. {'burn_multiple': 'monthly_net_burn / (arpu_monthly * 100)'}.",
    )
    model_config = ConfigDict(extra="forbid")

    @field_validator("custom_metrics")
    @classmethod
    def _bounded_formulas(cls, v: Dict[str, str]) -> Dict[str, str]:
        for name, expr in v.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name):
                raise ValueError("custom metric names must be snake_case identifiers (<=40 chars)")
            if not (1 <= len(expr) <= 200):
                raise ValueError("custom metric formulas must be 1-200 characters")
        return v


class UnitEconomicsOutput(BaseModel):
    customer_lifetime_months: float
    monthly_contribution_per_customer: float
    ltv: float
    ltv_to_cac: Optional[float] = None
    cac_payback_months: Optional[float] = None
    runway_months: Optional[float] = None
    tam_annual_revenue: Optional[float] = None
    sam_annual_revenue: Optional[float] = None
    som_annual_revenue: Optional[float] = None
    custom_metrics: Dict[str, float] = Field(default_factory=dict)
    health_flags: List[str] = Field(default_factory=list)
    sandbox_backend: str
    model_config = ConfigDict(extra="forbid")


class ExtractDocumentTextInput(BaseModel):
    """Extract text from a tenant-owned uploaded PDF artifact inside the isolated sandbox."""

    artifact_id: str = Field(
        ...,
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        description="UUID of an uploaded PDF artifact in the caller's workspace.",
    )
    max_pages: int = Field(default=50, ge=1, le=200)
    model_config = ConfigDict(extra="forbid")


class ExtractDocumentTextOutput(BaseModel):
    artifact_id: str
    page_count: int
    pages_extracted: int
    char_count: int
    text_preview: str = Field(..., max_length=2000)
    text_artifact_id: Optional[str] = Field(default=None, description="Artifact holding the full text when it exceeds the inline budget.")
    truncated: bool
    sandbox_backend: str
    model_config = ConfigDict(extra="forbid")


# =============================================================================
# STRUCTURED LLM OUTPUT CONTRACTS (Constrained Decoding for Sprint 2+)
# =============================================================================


class BatchedCandidateScore(BaseModel):
    """Structured per-candidate evaluation emitted inside a single batched call."""

    candidate_id: str = Field(..., min_length=1, max_length=64)
    role_type: str = Field(..., min_length=2, max_length=80)
    match_percentage: int = Field(..., ge=0, le=100)
    synergy_analysis: str = Field(..., min_length=10, max_length=600)
    missing_skills_filled: List[str] = Field(default_factory=list, max_length=6)
    recommended_action: Literal["Must Connect", "Strong Option", "Explore", "Pass"]
    intro_message: str = Field(..., min_length=10, max_length=400)
    model_config = ConfigDict(extra="forbid")


class BatchedCofounderEvaluation(BaseModel):
    """Single batched Stage-2 scoring output replacing the N+1 LLM loop."""

    evaluations: List[BatchedCandidateScore] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid")


class DimensionalScoresPayload(BaseModel):
    problem_clarity: float = Field(..., ge=0.0, le=1.0)
    problem_significance: float = Field(..., ge=0.0, le=1.0)
    solution_specificity: float = Field(..., ge=0.0, le=1.0)
    technical_complexity: Literal["low", "medium", "high"]
    market_validation: float = Field(..., ge=0.0, le=1.0)
    technical_viability: float = Field(..., ge=0.0, le=1.0)
    differentiation: float = Field(..., ge=0.0, le=1.0)
    scalability: float = Field(..., ge=0.0, le=1.0)
    model_config = ConfigDict(extra="forbid")


class DimensionalAnalysisPayload(BaseModel):
    scores: DimensionalScoresPayload
    explanations: Dict[str, str] = Field(default_factory=dict)
    focus_areas: List[str] = Field(default_factory=list, max_length=5)
    top_strengths: List[str] = Field(default_factory=list, max_length=5)
    domain: List[str] = Field(..., min_length=1, max_length=3)
    domain_confidence: float = Field(..., ge=0.0, le=1.0)
    model_config = ConfigDict(extra="forbid")


class RoadmapPhasePayload(BaseModel):
    phase_number: int = Field(..., ge=1, le=10)
    title: str = Field(..., min_length=2, max_length=120)
    subtitle: str = Field(default="", max_length=200)
    timeline: str = Field(..., min_length=2, max_length=60)
    description: str = Field(..., min_length=10, max_length=600)
    key_activities: List[str] = Field(..., min_length=1, max_length=8)
    deliverables: List[str] = Field(..., min_length=1, max_length=8)
    success_metrics: List[str] = Field(..., min_length=1, max_length=6)
    estimated_cost: Optional[str] = Field(default=None, max_length=80)
    risk_level: Literal["Low", "Medium", "High"] = "Medium"
    model_config = ConfigDict(extra="forbid")


class RoadmapGenerationPayload(BaseModel):
    total_duration_months: int = Field(..., ge=1, le=60)
    phases: List[RoadmapPhasePayload] = Field(..., min_length=1, max_length=8)
    critical_path: List[str] = Field(default_factory=list, max_length=8)
    funding_requirements: Dict[str, str] = Field(default_factory=dict)
    team_requirements: Dict[str, int] = Field(default_factory=dict)
    model_config = ConfigDict(extra="forbid")


class OutreachDraftPayload(BaseModel):
    draft_message: str = Field(..., min_length=10, max_length=240)
    model_config = ConfigDict(extra="forbid")


class EventItemPayload(BaseModel):
    title: str = Field(..., min_length=2, max_length=160)
    date: str = Field(..., min_length=2, max_length=80)
    location: str = Field(..., min_length=2, max_length=120)
    type: str = Field(..., min_length=2, max_length=40)
    relevance: str = Field(..., min_length=5, max_length=300)
    url: Optional[str] = Field(default=None, max_length=300)
    price: Optional[str] = Field(default="Free", max_length=60)
    tag: Optional[str] = Field(default=None, max_length=40)
    model_config = ConfigDict(extra="forbid")


class EventListPayload(BaseModel):
    events: List[EventItemPayload] = Field(default_factory=list, max_length=10)
    model_config = ConfigDict(extra="forbid")


class SyntheticPersonaPayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    role_type: str = Field(..., min_length=2, max_length=80)
    bio: str = Field(..., min_length=10, max_length=500)
    top_strengths: List[str] = Field(default_factory=list, max_length=6)
    strategic_value: str = Field(..., min_length=5, max_length=300)
    match_percentage: int = Field(..., ge=0, le=100)
    synergy_analysis: str = Field(..., min_length=5, max_length=400)
    recommended_action: Literal["Must Connect", "Strong Option", "Explore", "Pass"]
    intro_message: str = Field(..., min_length=10, max_length=300)
    source: Literal["synthetic"] = "synthetic"
    model_config = ConfigDict(extra="forbid")


class SyntheticPersonaListPayload(BaseModel):
    profiles: List[SyntheticPersonaPayload] = Field(default_factory=list, max_length=8)
    model_config = ConfigDict(extra="forbid")


class ConceptCardPayload(BaseModel):
    title: str
    one_line: str
    problem_summary: str
    why_now: str
    solution_overview: str
    key_features: List[str]
    target_users: str
    user_journey: str
    value_proposition: str
    differentiation: str
    business_model: str
    future_expansion: str
    model_config = ConfigDict(extra="forbid")


# =============================================================================
# TOOL SPEC & REGISTRY (JSON Schema Export for Sprint 2 / Sprint 6)
# =============================================================================


class ToolSpec(BaseModel):
    """Canonical specification pairing strict Pydantic v2 models with policy metadata."""

    name: str = Field(..., pattern=r"^[a-z][a-z0-9_]{2,63}$")
    version: str = Field(default="1.0.0")
    description: str = Field(..., min_length=10)
    input_model: Type[BaseModel]
    output_model: Type[BaseModel]
    annotations: ToolAnnotations

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    @model_validator(mode="after")
    def _enforce_mutating_idempotency_field(self) -> "ToolSpec":
        if self.annotations.risk_tier == ToolRiskTier.EXTERNAL_MUTATING:
            if "idempotency_key" not in self.input_model.model_fields:
                raise ValueError(
                    f"EXTERNAL_MUTATING tool '{self.name}' input schema MUST define 'idempotency_key'"
                )
        return self

    def export_schema(self) -> Dict[str, Any]:
        """Export standard JSON Schema (draft 2020-12 via Pydantic v2) + routing metadata.

        Consumed by:
        - Sprint 2 local Ollama / Apple MLX constrained JSON decoding
        - Sprint 2 SLM fine-tuning dataset generation (tool-selection + arg-filling pairs)
        - Sprint 6 Streamable HTTP MCP `list_tools` discovery
        """
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "use_when": self.annotations.use_when,
            "do_not_use_when": self.annotations.do_not_use_when,
            "risk_tier": self.annotations.risk_tier.value,
            "requires_hitl": self.annotations.requires_hitl,
            "annotations": {
                "readOnlyHint": self.annotations.read_only_hint,
                "destructiveHint": self.annotations.destructive_hint,
                "idempotentHint": self.annotations.idempotent_hint,
                "openWorldHint": self.annotations.open_world_hint,
                "timeoutSeconds": self.annotations.timeout_seconds,
                "maxOutputBytes": self.annotations.max_output_bytes,
            },
            "input_schema": self.input_model.model_json_schema(),
            "output_schema": self.output_model.model_json_schema(),
        }

    def to_openai_tool_definition(self) -> Dict[str, Any]:
        """Export OpenAI/Ollama/MLX function-calling tool definition with strict schema."""
        full_description = (
            f"{self.description}\n"
            f"Use when: {self.annotations.use_when}\n"
            f"Do NOT use when: {self.annotations.do_not_use_when}"
        )
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": full_description,
                "parameters": self.input_model.model_json_schema(),
                "strict": True,
            },
        }


_SPECS: List[ToolSpec] = [
    ToolSpec(
        name="validate_and_score_idea",
        description="Refines a raw startup idea into a structured profile with feasibility, market viability, and confidence scores.",
        input_model=ValidateIdeaInput,
        output_model=ValidateIdeaOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="The user supplies a raw natural-language startup concept that has not yet been structured or scored.",
            do_not_use_when="A validated RefinedIdea already exists in state or the input is a general startup Q&A question.",
            timeout_seconds=30.0,
        ),
    ),
    ToolSpec(
        name="score_idea_dimensions",
        description="Scores a startup concept across 8 analytical dimensions with evidence-backed explanations.",
        input_model=ScoreDimensionsInput,
        output_model=ScoreDimensionsOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="Evaluating problem clarity, significance, differentiation, viability, and scalability of a structured idea.",
            do_not_use_when="The input has fewer than 10 characters or only asks about fundraising/legal trivia.",
            timeout_seconds=30.0,
        ),
    ),
    ToolSpec(
        name="find_compatible_cofounders",
        description="Searches tenant-authorized founder profiles for complementary cofounders matching domain and skills (no PII returned).",
        input_model=FindCofoundersInput,
        output_model=FindCofoundersOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="The founder wants ranked cofounder candidates for a known startup domain and list of missing skills.",
            do_not_use_when="You are trying to email a candidate (use send_connection_email with HITL) or no skills are known yet.",
            timeout_seconds=15.0,
        ),
    ),
    ToolSpec(
        name="get_market_profile",
        description="Computes cached market viability metrics (trend signal, competitor estimate, viability score) for a domain and geography.",
        input_model=MarketProfileInput,
        output_model=MarketProfileOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="Checking market demand and competition density for one of the normalized domains and target locations.",
            do_not_use_when="The domain has not been normalized yet or the user is asking for legal/entity advice.",
            timeout_seconds=15.0,
        ),
    ),
    ToolSpec(
        name="ecosystem_discovery_tool",
        description="Retrieves grounded startup playbooks and case studies from the tenant-scoped knowledge base with chunk citations.",
        input_model=KnowledgeQueryInput,
        output_model=KnowledgeQueryOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="Answering questions about PMF, fundraising strategy, equity splits, go-to-market, or uploaded workspace documents.",
            do_not_use_when="Looking up live market trends, user profiles, or performing any state-mutating action.",
            timeout_seconds=20.0,
        ),
    ),
    ToolSpec(
        name="find_funding_options",
        description="Returns domain- and stage-matched accelerators, seed funds, typical round ranges, and fundraising next steps.",
        input_model=FundingOptionsInput,
        output_model=FundingOptionsOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="The founder needs structured funding sources tailored to a known industry vertical and stage.",
            do_not_use_when="The user asks for legal entity formation, compliance checklists, or cofounder search.",
            timeout_seconds=10.0,
        ),
    ),
    ToolSpec(
        name="analyze_legal_requirements",
        description="Produces a baseline startup entity, IP, privacy, and industry-compliance checklist for a domain and jurisdiction.",
        input_model=LegalComplianceInput,
        output_model=LegalComplianceOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="Identifying baseline legal/regulatory areas (e.g., HIPAA, PCI-DSS, Delaware C-Corp, 83(b)) for a startup domain.",
            do_not_use_when="The user asks for binding legal representation, contract drafting, or fundraising recommendations.",
            timeout_seconds=10.0,
        ),
    ),
    ToolSpec(
        name="send_team_notification",
        description="Broadcasts a real-time notification into a tenant-scoped collaboration room via WebSocket/PubSub.",
        input_model=TeamNotificationInput,
        output_model=TeamNotificationOutput,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.EXTERNAL_MUTATING,
            requires_hitl=True,
            use_when="A human-approved milestone or completed readiness report must be announced to the founder's collaboration room.",
            do_not_use_when="Intermediate unverified drafts are still running, no idempotency_key is provided, or HITL approval was not granted.",
            timeout_seconds=10.0,
        ),
    ),
    ToolSpec(
        name="send_connection_email",
        description="Sends an external cofounder outreach message to a verified candidate within authorized scope.",
        input_model=SendConnectionEmailInput,
        output_model=SendConnectionEmailOutput,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
            risk_tier=ToolRiskTier.EXTERNAL_MUTATING,
            requires_hitl=True,
            use_when="The founder has explicitly reviewed and approved an outreach draft to contact a specific cofounder match.",
            do_not_use_when="Autonomous background runs without explicit human sign-off, or when only drafting an outreach preview.",
            timeout_seconds=15.0,
        ),
    ),
]

_SPECS += [
    ToolSpec(
        name="run_unit_economics_model",
        description="Computes LTV, LTV:CAC, CAC payback, runway, TAM/SAM/SOM and health flags inside the isolated code-execution sandbox.",
        input_model=UnitEconomicsInput,
        output_model=UnitEconomicsOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="The founder gives pricing, margin, churn, CAC, cash, or burn numbers and wants LTV, payback, runway, or market sizing math.",
            do_not_use_when="No numeric inputs are known yet, or the question is qualitative strategy advice.",
            timeout_seconds=15.0,
        ),
    ),
    ToolSpec(
        name="extract_document_text",
        description="Extracts text from an uploaded PDF artifact in the caller's workspace using the isolated, network-less sandbox.",
        input_model=ExtractDocumentTextInput,
        output_model=ExtractDocumentTextOutput,
        annotations=ToolAnnotations(
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
            risk_tier=ToolRiskTier.READ_ONLY,
            requires_hitl=False,
            use_when="The founder references an uploaded PDF by its artifact id (a UUID) and needs its text read or summarized.",
            do_not_use_when="No artifact id is given, the file belongs to another workspace, or the answer should come from the knowledge base.",
            timeout_seconds=30.0,
        ),
    ),
]

TOOL_REGISTRY: Dict[str, ToolSpec] = {spec.name: spec for spec in _SPECS}


def get_tool_spec(tool_name: str) -> ToolSpec:
    """Lookup a registered ToolSpec by name."""
    if tool_name not in TOOL_REGISTRY:
        raise KeyError(f"Unknown tool contract: {tool_name!r}")
    return TOOL_REGISTRY[tool_name]


def export_tool_schema(tool_name: str) -> Dict[str, Any]:
    """Export standard JSON Schema + use_when/do_not_use_when metadata for one tool."""
    return get_tool_spec(tool_name).export_schema()


def export_all_tool_schemas(
    risk_tiers: Optional[Set[ToolRiskTier]] = None,
) -> List[Dict[str, Any]]:
    """Export standard JSON Schemas + metadata for all (or risk-filtered) registered tools."""
    return [
        spec.export_schema()
        for spec in TOOL_REGISTRY.values()
        if risk_tiers is None or spec.annotations.risk_tier in risk_tiers
    ]


def export_openai_tools(
    risk_tiers: Optional[Set[ToolRiskTier]] = None,
) -> List[Dict[str, Any]]:
    """Export OpenAI/Ollama/MLX function-calling tool definitions for constrained decoding."""
    return [
        spec.to_openai_tool_definition()
        for spec in TOOL_REGISTRY.values()
        if risk_tiers is None or spec.annotations.risk_tier in risk_tiers
    ]


# =============================================================================
# CANONICAL IDEMPOTENCY KEYS + TOOL-ROUTER CALL CONTRACT
# =============================================================================


def make_idempotency_key(run_id: str, tool_name: str) -> str:
    """Canonical `<run_id>:<tool_name>` key for every Tier-2 call.

    Shared verbatim by the workflow HITL gate, `approval_requests`, the PostgreSQL
    `IdempotencyLedger`, `policy_decisions`, and the SLM fine-tuning data, so a model
    trained on the dataset emits exactly the key production expects.
    """
    if tool_name not in TOOL_REGISTRY:
        raise KeyError(f"Unknown tool contract: {tool_name!r}")
    run = (run_id or "").strip()
    if not run or ":" in run:
        raise ValueError("run_id must be non-empty and must not contain ':'")
    key = f"{run}:{tool_name}"
    if not 8 <= len(key) <= 128:
        raise ValueError(f"idempotency key length {len(key)} outside 8..128")
    return key


ToolNameLiteral = Literal[tuple(TOOL_REGISTRY)]  # type: ignore[valid-type]


class ToolCallRequest(BaseModel):
    """Single tool selection emitted by the tool-router model (`services/tool_router.py`).

    `tool_name` is constrained to the live TOOL_REGISTRY; `arguments` are validated
    separately against that tool's strict `input_model` (see `validated_arguments`).
    """

    tool_name: ToolNameLiteral  # type: ignore[valid-type]
    arguments: Dict[str, Any]

    model_config = ConfigDict(extra="forbid")

    def validated_arguments(self) -> BaseModel:
        return TOOL_REGISTRY[self.tool_name].input_model.model_validate(self.arguments)
