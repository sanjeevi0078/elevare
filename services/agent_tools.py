"""
Agent Tools - Contract-Validated Bridge Layer (OTel TOOL Spans + ModelGateway)
==============================================================================
All agent tools validate arguments against strict Pydantic v2 contracts from
`contracts.tools`, emit OpenTelemetry/OpenInference TOOL spans, and return
bounded, typed `ToolResult` JSON envelopes. Zero direct Groq/OpenAI SDK imports.
"""

from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from langchain.tools import tool
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from contracts.tools import (
    TOOL_REGISTRY,
    ChunkCitation,
    CofounderCandidateSummary,
    ExtractDocumentTextInput,
    ExtractDocumentTextOutput,
    FindCofoundersInput,
    FindCofoundersOutput,
    FundingOptionsInput,
    FundingOptionsOutput,
    KnowledgeQueryInput,
    KnowledgeQueryOutput,
    LegalComplianceInput,
    LegalComplianceOutput,
    MarketProfileInput,
    MarketProfileOutput,
    TeamNotificationInput,
    TeamNotificationOutput,
    ToolErrorCode,
    ToolResult,
    UnitEconomicsInput,
    UnitEconomicsOutput,
    ValidateIdeaInput,
)
from exceptions import BudgetExceededError, ModelGatewayUnavailableError
from observability.telemetry import tool_span
from services.collaboration_manager import manager as ws_manager
from services.idempotency import IdempotencyLedger
from services.market_profiling_service import MarketProfilingService
from services.model_gateway import (
    ModelTier,
    format_validation_feedback,
    get_model_gateway,
)

API_BASE_URL = os.getenv("ELEVARE_API_BASE_URL", "http://127.0.0.1:8000")


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 2)


async def execute_idempotent_tool(
    db: Session,
    *,
    tenant_id: str,
    idempotency_key: str,
    tool_name: str,
    args: Dict[str, Any],
    executor_coro_factory: Callable[[], Awaitable[Any]],
    ledger: Optional[IdempotencyLedger] = None,
) -> Dict[str, Any]:
    """Execute a mutating tool at-most-once guarded by PostgreSQL `IdempotencyLedger`.

    - Acquires `(tenant_id, idempotency_key)` atomically via INSERT ... ON CONFLICT DO NOTHING
      (and atomic single-SQL reclamation for expired, FAILED, or stale IN_PROGRESS leases).
    - If already COMPLETED with matching `request_hash`, returns the cached `ToolResult` dict
      WITHOUT invoking `executor_coro_factory`.
    - If `request_hash` differs or an active lease is IN_PROGRESS, propagates 409 `ConflictError`.
    """
    active_ledger = ledger or IdempotencyLedger()
    outcome = active_ledger.acquire(
        db,
        tenant_id=tenant_id,
        idempotency_key=idempotency_key,
        tool_name=tool_name,
        args=args,
    )
    if not outcome.acquired:
        return outcome.cached_response or {
            "ok": True,
            "tool_name": tool_name,
            "idempotency_key": idempotency_key,
            "replayed": True,
        }

    try:
        raw = await executor_coro_factory()
        if isinstance(raw, str):
            parsed: Dict[str, Any] = json.loads(raw)
        elif isinstance(raw, BaseModel):
            parsed = raw.model_dump(mode="json")
        elif isinstance(raw, dict):
            parsed = raw
        else:
            parsed = {"ok": True, "tool_name": tool_name, "data": raw}

        if isinstance(parsed, dict) and parsed.get("ok") is False:
            active_ledger.mark_failed(
                db,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                error_payload=parsed,
            )
            return parsed

        active_ledger.mark_completed(
            db,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            response_payload=parsed,
        )
        return parsed
    except Exception as exc:
        active_ledger.mark_failed(
            db,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            error_payload={
                "ok": False,
                "tool_name": tool_name,
                "error_summary": str(exc)[:500],
            },
        )
        raise


@tool
async def validate_and_score_idea(raw_idea_text: str) -> str:
    """
    Validates, refines, and provides a full market/viability score for a startup idea.
    Use when: the user provides a raw natural-language startup idea.
    Do NOT use when: a validated idea profile already exists in state.
    """
    started = time.perf_counter()
    with tool_span("validate_and_score_idea"):
        try:
            validated = ValidateIdeaInput(raw_idea_text=raw_idea_text)
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name="validate_and_score_idea",
                error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc),
                retryable=True,
                retry_hint="Provide raw_idea_text between 10 and 5000 characters.",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()

        async with httpx.AsyncClient() as client:
            try:
                response = await client.post(
                    f"{API_BASE_URL}/refine-idea",
                    json={"raw_idea_text": validated.raw_idea_text},
                    timeout=30.0,
                )
                response.raise_for_status()
                return response.text
            except httpx.HTTPStatusError as e:
                return ToolResult.failure(
                    tool_name="validate_and_score_idea",
                    error_code=(
                        ToolErrorCode.AUTH_REQUIRED
                        if e.response.status_code in (401, 403)
                        else ToolErrorCode.UPSTREAM_ERROR
                    ),
                    error_summary=f"HTTP {e.response.status_code}: {e.response.text[:300]}",
                    retryable=e.response.status_code >= 500,
                    latency_ms=_elapsed_ms(started),
                ).model_dump_json()
            except Exception as e:
                return ToolResult.failure(
                    tool_name="validate_and_score_idea",
                    error_code=ToolErrorCode.INTERNAL_ERROR,
                    error_summary=str(e),
                    retryable=True,
                    latency_ms=_elapsed_ms(started),
                ).model_dump_json()


@tool
async def find_compatible_cofounders(
    domain: str,
    skills_needed: List[str],
    top_k: int = 5,
    tenant_id: Optional[str] = None,
) -> str:
    """
    Finds tenant-authorized potential cofounders matching domain and required skills.
    Strictly strips email PII before returning candidate summaries.
    Use when: searching for complementary cofounders for a known domain and skill set.
    Do NOT use when: attempting to send an email or outreach message.
    """
    started = time.perf_counter()
    with tool_span("find_compatible_cofounders", tenant_id=tenant_id or "default"):
        try:
            req = FindCofoundersInput(domain=domain, skills_needed=skills_needed, top_k=top_k)
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name="find_compatible_cofounders",
                error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc),
                retryable=True,
                retry_hint="Provide non-empty domain and at least one skill.",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()

        try:
            from db.database import SessionLocal
            from services.matching_service import MatchingService

            with SessionLocal() as db:
                svc = MatchingService(db)
                users = svc.list_users(tenant_id=tenant_id)
                req_skills = {s.lower().strip() for s in req.skills_needed}
                candidates: List[CofounderCandidateSummary] = []

                for u in users:
                    user_skills = [s.name for s in u.skills] if u.skills else []
                    lower_skills = {s.lower() for s in user_skills}
                    overlap = len(req_skills & lower_skills) / max(1, len(req_skills))
                    domain_bonus = (
                        0.25 if (u.interest and req.domain.lower() in u.interest.lower()) else 0.0
                    )
                    score = round(min(1.0, overlap * 0.75 + domain_bonus), 4)
                    candidates.append(
                        CofounderCandidateSummary(
                            user_id=u.id,
                            name=u.name,
                            location=u.location,
                            interest=u.interest,
                            skills=user_skills[:10],
                            match_score=score,
                        )
                    )

                candidates.sort(key=lambda c: c.match_score, reverse=True)
                top = candidates[: req.top_k]
                payload = FindCofoundersOutput(
                    domain=req.domain,
                    total_found=len(candidates),
                    candidates=top,
                )
                return ToolResult.success(
                    tool_name="find_compatible_cofounders",
                    data=payload,
                    latency_ms=_elapsed_ms(started),
                ).model_dump_json()
        except Exception as exc:
            return ToolResult.failure(
                tool_name="find_compatible_cofounders",
                error_code=ToolErrorCode.INTERNAL_ERROR,
                error_summary=str(exc),
                retryable=True,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()


@tool
async def get_market_profile(domain: str, location: str = "GLOBAL") -> str:
    """
    Computes deterministic market profiling cache key and viability metadata for a domain/location.
    Use when: evaluating market demand and competition for a normalized domain.
    Do NOT use when: asking for legal or fundraising checklists.
    """
    started = time.perf_counter()
    with tool_span("get_market_profile"):
        try:
            req = MarketProfileInput(domain=domain, location=location)  # type: ignore[arg-type]
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name="get_market_profile",
                error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc),
                retryable=True,
                retry_hint="Use a valid domain: Fintech, HealthTech, EdTech, SaaS, E-commerce, ClimateTech, Other.",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()

        try:
            svc = MarketProfilingService()
            cache_key = svc._generate_cache_key(req.domain, req.location)
            output = MarketProfileOutput(
                cache_key=cache_key,
                core_domain=req.domain,
                location=req.location,
                market_viability_score=0.0,
                raw_trend_score=None,
                raw_competitor_count=None,
                rationale=f"Deterministic cache fence ready for {cache_key}.",
            )
            return ToolResult.success(
                tool_name="get_market_profile",
                data=output,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        except Exception as exc:
            return ToolResult.failure(
                tool_name="get_market_profile",
                error_code=ToolErrorCode.UPSTREAM_ERROR,
                error_summary=str(exc),
                retryable=True,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()


@tool
async def ecosystem_discovery_tool(
    query: str, top_k: int = 3, tenant_id: str = "default"
) -> str:
    """
    Searches the startup knowledge base for case studies, best practices,
    funding advice, legal guidance, and go-to-market strategies via ModelGateway.
    Use when: answering startup strategy/PMF/fundraising/legal knowledge questions.
    Do NOT use when: mutating external state or querying user accounts.
    """
    started = time.perf_counter()
    with tool_span("ecosystem_discovery_tool", tenant_id=tenant_id):
        try:
            req = KnowledgeQueryInput(query=query, top_k=top_k)
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name="ecosystem_discovery_tool",
                error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc),
                retryable=True,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()

        try:
            from db.database import SessionLocal
            from services.hybrid_retriever import verify_citations_against_db
            from services.knowledge_base import KnowledgeBaseService
            from services.prompt_injection import (
                GROUNDED_QA_SYSTEM_PROMPT,
                build_grounded_user_prompt,
                strip_invalid_citations,
                wrap_untrusted_context,
            )

            # 1. Tenant-scoped hybrid retrieval (quarantined / expired chunks excluded in SQL)
            chunks = []
            try:
                with SessionLocal() as db:
                    chunks = KnowledgeBaseService(db).search(
                        req.query, tenant_id=tenant_id, k=req.top_k
                    )
            except Exception:
                chunks = []

            citations: List[ChunkCitation] = [
                ChunkCitation(
                    chunk_id=c.citation_id,
                    document_id=c.document_id,
                    source=c.source or "Unknown",
                    score=c.score,
                    excerpt=c.content[:600],
                )
                for c in chunks
            ]
            allowed_ids = [c.citation_id for c in chunks]

            # 2. Untrusted-data framing: static cacheable system prefix + dynamic suffix
            wrapped = wrap_untrusted_context([c.model_dump() for c in chunks])
            user_prompt = build_grounded_user_prompt(req.query, wrapped)

            gw = get_model_gateway()
            answer, _ = await gw.generate_text(
                task_name="rag_mentor_qa",
                system_prompt=GROUNDED_QA_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                tier=ModelTier.TIER1,
                tenant_id=tenant_id,
                task_type="rag",  # untrusted retrieved text: stays on the injection-hardened SLM
            )

            # 3. Deterministic citation verification against the exact retrieval set
            invalid: List[str] = []
            verified = True
            try:
                with SessionLocal() as db:
                    verification = verify_citations_against_db(
                        db,
                        tenant_id=tenant_id,
                        answer=answer,
                        allowed_citation_ids=allowed_ids,
                    )
                verified = verification.ok
                invalid = verification.invalid
            except Exception:
                from services.prompt_injection import verify_citations

                verification = verify_citations(answer, allowed_ids, tenant_id=tenant_id)
                verified = verification.ok
                invalid = verification.invalid
            if invalid:
                answer = strip_invalid_citations(answer, invalid)

            payload = KnowledgeQueryOutput(
                query=req.query,
                answer=answer,
                citations=citations,
                citations_verified=verified,
                invalid_citations=invalid,
            )
            return ToolResult.success(
                tool_name="ecosystem_discovery_tool",
                data=payload,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        except (ModelGatewayUnavailableError, BudgetExceededError) as exc:
            return ToolResult.failure(
                tool_name="ecosystem_discovery_tool",
                error_code=(
                    ToolErrorCode.BUDGET_EXCEEDED
                    if isinstance(exc, BudgetExceededError)
                    else ToolErrorCode.UPSTREAM_ERROR
                ),
                error_summary=exc.message,
                retryable=not isinstance(exc, BudgetExceededError),
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        except Exception as exc:
            return ToolResult.failure(
                tool_name="ecosystem_discovery_tool",
                error_code=ToolErrorCode.INTERNAL_ERROR,
                error_summary=str(exc),
                retryable=True,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()


@tool
async def find_funding_options(domain: str, stage: str = "pre-seed") -> str:
    """
    Finds relevant grants, accelerators, angel investors, or VCs for a startup.
    Use when: recommending structured funding sources for a domain and stage.
    Do NOT use when: asking about legal compliance or cofounder matching.
    """
    started = time.perf_counter()
    with tool_span("find_funding_options"):
        normalized_stage = (stage or "pre-seed").lower().strip()
        try:
            req = FundingOptionsInput(domain=domain, stage=normalized_stage)  # type: ignore[arg-type]
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name="find_funding_options",
                error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc),
                retryable=True,
                retry_hint="stage must be one of: pre-seed, seed, series-a.",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()

        funding_sources = {
            "pre-seed": {
                "Fintech": ["Stripe Atlas", "Plaid Accelerator", "Barclays Accelerator"],
                "HealthTech": ["Rock Health", "Y Combinator", "Techstars Healthcare"],
                "AI/ML": ["OpenAI Startup Fund", "AI2 Incubator", "Google for Startups AI"],
                "SaaS": ["Y Combinator", "500 Startups", "SaaStr Fund"],
                "default": ["Y Combinator", "Techstars", "Angel investors in your network"],
            },
            "seed": {
                "Fintech": ["Ribbit Capital", "QED Investors", "Nyca Partners"],
                "HealthTech": ["Andreessen Horowitz Bio+Health", "Khosla Ventures", "GV (Google Ventures)"],
                "AI/ML": ["Sequoia Capital", "Greylock Partners", "Kleiner Perkins"],
                "SaaS": ["Accel", "Index Ventures", "Bessemer Venture Partners"],
                "default": ["Local VCs", "Seed funds", "Strategic angels"],
            },
            "series-a": {
                "Fintech": ["Ribbit Capital", "Stripe Ventures", "Index Ventures"],
                "HealthTech": ["General Catalyst", "a16z Bio+Health", "Khosla Ventures"],
                "AI/ML": ["Benchmark", "Sequoia Capital", "Greylock Partners"],
                "SaaS": ["Bessemer Venture Partners", "Insight Partners", "Accel"],
                "default": ["Institutional Series A VCs", "Domain-specialist lead funds"],
            },
        }

        round_ranges = {
            "pre-seed": "$100K-$500K for 5-10% equity",
            "seed": "$1M-$3M for 10-20% equity",
            "series-a": "$5M-$15M for 15-25% equity",
        }

        stage_data = funding_sources.get(req.stage, funding_sources["pre-seed"])
        sources = stage_data.get(req.domain, stage_data["default"])

        output = FundingOptionsOutput(
            domain=req.domain,
            stage=req.stage,
            recommended_sources=sources,
            typical_round_range=round_ranges[req.stage],
            next_steps=[
                "Research each fund's investment thesis and portfolio overlap",
                "Prepare a concise 10-15 slide investor deck with clear traction metrics",
                "Prioritize warm introductions via portfolio founders",
            ],
        )
        return ToolResult.success(
            tool_name="find_funding_options",
            data=output,
            latency_ms=_elapsed_ms(started),
        ).model_dump_json()


@tool
async def analyze_legal_requirements(domain: str, location: str = "United States") -> str:
    """
    Analyzes baseline legal and regulatory requirements for a startup domain & jurisdiction.
    Use when: surfacing entity formation, IP, privacy, and vertical compliance checklists.
    Do NOT use when: giving formal legal counsel or drafting binding legal contracts.
    """
    started = time.perf_counter()
    with tool_span("analyze_legal_requirements"):
        try:
            req = LegalComplianceInput(domain=domain, jurisdiction=location)
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name="analyze_legal_requirements",
                error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc),
                retryable=True,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()

        entity_rec = (
            "Delaware C-Corporation (VC-ready) or LLC (bootstrapped)"
            if req.jurisdiction.lower() in {"united states", "us", "usa"}
            else f"Consult local startup counsel for {req.jurisdiction} incorporation and cross-border VC readiness"
        )

        domain_regs = {
            "Fintech": ["Money Transmitter Licensing", "KYC/AML compliance", "PCI-DSS", "SEC/FinCEN rules"],
            "HealthTech": ["HIPAA Privacy & Security Rules", "FDA SaMD / Device pathways", "HITRUST", "State telemedicine boards"],
            "AI/ML": ["EU AI Act risk tiering", "GDPR / CCPA training data governance", "Model explainability & bias audits"],
        }
        industry_regs = domain_regs.get(
            req.domain,
            [f"{req.domain}-specific consumer protection & licensing review"],
        )

        output = LegalComplianceOutput(
            domain=req.domain,
            jurisdiction=req.jurisdiction,
            entity_recommendation=entity_rec,
            industry_regulations=industry_regs,
            privacy_requirements=["GDPR (if any EU users)", "CCPA (California residents)", "SOC 2 Type I/II readiness"],
            essential_documents=[
                "Founders Agreement (equity splits & 4-year vesting with 1-year cliff)",
                "83(b) Election (file within 30 days of stock grant)",
                "CIIAA / IP Assignment Agreements for all founders & contractors",
                "Terms of Service & Privacy Policy",
            ],
            disclaimer="Informational checklist only — not legal advice. Consult qualified startup counsel.",
        )
        return ToolResult.success(
            tool_name="analyze_legal_requirements",
            data=output,
            latency_ms=_elapsed_ms(started),
        ).model_dump_json()


@tool
async def send_team_notification(
    team_id: str,
    message: str,
    idempotency_key: str = "default-notify-key",
) -> str:
    """
    Sends a real-time notification into a tenant-scoped collaboration room via WebSocket.
    Tier 2 EXTERNAL_MUTATING tool (requires idempotency_key; gated by native LangGraph
    interrupt() HITL + PostgreSQL IdempotencyLedger).
    """
    started = time.perf_counter()
    with tool_span("send_team_notification"):
        try:
            req = TeamNotificationInput(
                team_id=team_id,
                message=message[:500],
                idempotency_key=idempotency_key,
            )
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name="send_team_notification",
                error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc),
                retryable=True,
                retry_hint="Provide non-empty team_id, message (<=500 chars), and idempotency_key (>=8 chars).",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()

        try:
            formatted_message = json.dumps(
                {
                    "type": "agent_notification",
                    "message": req.message,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "team_id": req.team_id,
                    "idempotency_key": req.idempotency_key,
                }
            )
            await ws_manager.broadcast_message(formatted_message, req.team_id)

            output = TeamNotificationOutput(
                team_id=req.team_id,
                delivered=True,
                idempotency_key=req.idempotency_key,
            )
            return ToolResult.success(
                tool_name="send_team_notification",
                data=output,
                latency_ms=_elapsed_ms(started),
                idempotency_key=req.idempotency_key,
            ).model_dump_json()
        except Exception as exc:
            return ToolResult.failure(
                tool_name="send_team_notification",
                error_code=ToolErrorCode.INTERNAL_ERROR,
                error_summary=str(exc),
                retryable=True,
                latency_ms=_elapsed_ms(started),
                idempotency_key=req.idempotency_key,
            ).model_dump_json()


def _sandbox_failure(tool_name: str, result: Any, started: float) -> str:
    return ToolResult.failure(
        tool_name=tool_name,
        error_code=result.tool_error_code,
        error_summary=f"[sandbox:{result.error_code}] {result.error_summary or 'sandbox job failed'}",
        retryable=result.error_code in {"TIMEOUT", "SANDBOX_UNAVAILABLE", "SANDBOX_CRASHED"},
        retry_hint=(
            "Fix the formula: only arithmetic over the computed metrics and min/max/abs/round/sqrt/log/exp."
            if result.error_code == "POLICY_VIOLATION"
            else None
        ),
        latency_ms=_elapsed_ms(started),
    ).model_dump_json()


@tool
async def run_unit_economics_model(
    arpu_monthly: float,
    gross_margin_pct: float,
    monthly_churn_pct: float,
    cac: float = 0.0,
    cash_on_hand: float = 0.0,
    monthly_net_burn: float = 0.0,
    total_addressable_customers: Optional[int] = None,
    serviceable_pct: float = 100.0,
    obtainable_pct: float = 1.0,
    custom_metrics: Optional[Dict[str, str]] = None,
) -> str:
    """
    Computes LTV, LTV:CAC, CAC payback, runway and TAM/SAM/SOM inside the isolated sandbox.
    Use when: the founder supplies pricing, margin, churn, CAC, cash or burn numbers.
    Do NOT use when: no numeric inputs are known or the question is qualitative.
    """
    from services.sandbox import get_sandbox_runner

    started = time.perf_counter()
    tool_name = "run_unit_economics_model"
    with tool_span(tool_name):
        try:
            req = UnitEconomicsInput(
                arpu_monthly=arpu_monthly, gross_margin_pct=gross_margin_pct, monthly_churn_pct=monthly_churn_pct,
                cac=cac, cash_on_hand=cash_on_hand, monthly_net_burn=monthly_net_burn,
                total_addressable_customers=total_addressable_customers, serviceable_pct=serviceable_pct,
                obtainable_pct=obtainable_pct, custom_metrics=custom_metrics or {},
            )
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name=tool_name, error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc), retryable=True,
                retry_hint="Percentages are 0-100 (e.g. 3 for 3% churn); money values are non-negative USD.",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        runner = get_sandbox_runner()
        result = await runner.run_async(
            "unit_economics", req.model_dump(mode="json"),
            timeout_seconds=TOOL_REGISTRY[tool_name].annotations.timeout_seconds,
        )
        if not result.ok or result.result is None:
            return _sandbox_failure(tool_name, result, started)
        try:
            output = UnitEconomicsOutput(**result.result, sandbox_backend=result.backend)
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name=tool_name, error_code=ToolErrorCode.INTERNAL_ERROR,
                error_summary=f"sandbox returned an invalid payload: {format_validation_feedback(exc)}",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        return ToolResult.success(tool_name=tool_name, data=output, latency_ms=_elapsed_ms(started)).model_dump_json()


INLINE_TEXT_PREVIEW_CHARS = 2000


@tool
async def extract_document_text(artifact_id: str, max_pages: int = 50, tenant_id: str = "") -> str:
    """
    Extracts text from a tenant-owned uploaded PDF artifact inside the isolated, network-less sandbox.
    Use when: the founder references an uploaded PDF by artifact id.
    Do NOT use when: the file belongs to another workspace or no artifact id is known.
    """
    from db.database import SessionLocal
    from services.artifact_store import ArtifactStore
    from services.sandbox import get_sandbox_runner

    started = time.perf_counter()
    tool_name = "extract_document_text"
    with tool_span(tool_name, tenant_id=tenant_id or "default"):
        try:
            req = ExtractDocumentTextInput(artifact_id=artifact_id, max_pages=max_pages)
        except ValidationError as exc:
            return ToolResult.failure(
                tool_name=tool_name, error_code=ToolErrorCode.VALIDATION_ERROR,
                error_summary=format_validation_feedback(exc), retryable=True,
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        if not tenant_id:
            return ToolResult.failure(
                tool_name=tool_name, error_code=ToolErrorCode.AUTH_REQUIRED,
                error_summary="tenant context is required to read artifacts", latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        store = ArtifactStore()
        with SessionLocal() as db:
            data = store.get_pdf_bytes(db, tenant_id=tenant_id, artifact_id=req.artifact_id)
        if data is None:  # missing, expired, other tenant, or not a PDF: indistinguishable on purpose
            return ToolResult.failure(
                tool_name=tool_name, error_code=ToolErrorCode.NOT_FOUND,
                error_summary="No PDF artifact with that id exists in your workspace.",
                latency_ms=_elapsed_ms(started),
            ).model_dump_json()
        result = await get_sandbox_runner().run_async(
            "pdf_extract",
            {"content_b64": base64.b64encode(data).decode("ascii"), "max_pages": req.max_pages, "max_chars": 1_000_000},
            timeout_seconds=TOOL_REGISTRY[tool_name].annotations.timeout_seconds,
        )
        if not result.ok or result.result is None:
            return _sandbox_failure(tool_name, result, started)
        text = result.result.get("text", "")
        text_artifact_id = None
        if len(text) > INLINE_TEXT_PREVIEW_CHARS:
            with SessionLocal() as db:
                ref = store.put(db, tenant_id=tenant_id, payload=text, artifact_type="tool_output")
            text_artifact_id = ref.artifact_id
        output = ExtractDocumentTextOutput(
            artifact_id=req.artifact_id,
            page_count=int(result.result.get("page_count", 0)),
            pages_extracted=int(result.result.get("pages_extracted", 0)),
            char_count=len(text),
            text_preview=text[:INLINE_TEXT_PREVIEW_CHARS],
            text_artifact_id=text_artifact_id,
            truncated=bool(result.result.get("truncated")),
            sandbox_backend=result.backend,
        )
        return ToolResult.success(tool_name=tool_name, data=output, latency_ms=_elapsed_ms(started)).model_dump_json()


ALL_TOOLS = [
    validate_and_score_idea,
    find_compatible_cofounders,
    get_market_profile,
    ecosystem_discovery_tool,
    find_funding_options,
    analyze_legal_requirements,
    send_team_notification,
    run_unit_economics_model,
    extract_document_text,
]
