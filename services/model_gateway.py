"""
Zero-Key Air-Gapped Local/Tailscale ModelGateway
================================================

Single choke point for all LLM invocations across Elevare:
- Supports `LLM_PROVIDER=mock` (0 GB deterministic responder for dev/CI) and
  `LLM_PROVIDER=openai_compatible` (local/remote `mlx_lm.server`, Tailscale
  MacBook Pro, vLLM, or any OpenAI-compatible `/chat/completions` server).
- Hardened air-gap URL guard (`ALLOW_REMOTE_PUBLIC_LLM=false` default):
  strictly allows http/https only, rejects URLs with embedded credentials/userinfo,
  allows loopback, RFC1918 private LAN, Tailscale CGNAT (`100.64.0.0/10` / `*.ts.net`),
  and internal Docker hostnames; blocks all public cloud APIs unless opted in.
- Independent `TIER2_BASE_URL` (defaults to `LLM_BASE_URL`) with per-endpoint
  circuit breakers so Tier-1 (e.g., port 8080 fine-tuned 4B) and Tier-2 (e.g.,
  port 8081 8B or thinking mode) never collide or thrash memory.
- `mlx_lm.server` structured-output resilience: explicit `max_tokens` per call,
  configurable `SEND_RESPONSE_FORMAT` with automatic 400/422 fallback, compact
  Pydantic JSON schema always injected into system prompt, `<think>` & fence
  stripping, balanced-brace extraction, Tier-1 concise error-feedback retry ->
  automatic Tier-2 escalation.
- Hard per-run `RunBudget` (`max_steps`, `max_tokens`, `max_wall_time_s`) +
  OpenTelemetry/OpenInference OTLP spans + PII-scrubbed `mlx_lm.lora`-compatible
  JSONL trajectory capture (`TRAJECTORY_CAPTURE_PATH`).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Generic, List, Literal, Optional, Tuple, Type, TypeVar
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ValidationError

from config import Settings, settings
from exceptions import (
    BudgetExceededError,
    ModelGatewayUnavailableError,
    RemoteLLMDisallowedError,
)
from observability.telemetry import llm_span, record_llm_metrics

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# Tailscale / Carrier-Grade NAT IPv4 range (RFC 6598)
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_SINGLE_LABEL_HOST_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$")

# `<think>...</think>` stripping (closed or truncated-at-EOF)
_THINK_CLOSED_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r"<think>.*\Z", flags=re.DOTALL | re.IGNORECASE)

# PII & secret scrubbing patterns for trajectory capture
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")
_JWT_RE = re.compile(r"\beyJ[a-zA-Z0-9_\-]{10,}\.[a-zA-Z0-9_\-]{10,}\.[a-zA-Z0-9_\-]{10,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_API_KEY_RE = re.compile(r"\b(?:sk-[a-zA-Z0-9_\-]{16,}|gsk_[a-zA-Z0-9_\-]{16,}|ghp_[a-zA-Z0-9]{20,}|AIza[0-9A-Za-z\-_]{25,})\b")

_CAPTURE_LOCK = threading.Lock()


TaskType = Literal["structured", "tool_routing", "rag", "chat"]
TASK_TYPES: Tuple[str, ...] = ("structured", "tool_routing", "rag", "chat")


class ModelTier(str, Enum):
    TIER1 = "tier1"
    TIER2 = "tier2"


# =============================================================================
# HARDENED AIR-GAP URL GUARD
# =============================================================================


def validate_llm_base_url(url: str, *, allow_remote_public: bool = False) -> str:
    """Validate an OpenAI-compatible base URL under strict air-gap rules.

    Always enforced:
    - Scheme MUST be `http` or `https`.
    - Embedded credentials/userinfo (`user:pass@host` or `@` in netloc) are ALWAYS rejected
      to prevent host-confusion bypasses like `http://127.0.0.1@api.openai.com/v1`.
    - Non-empty hostname required.

    Enforced when `allow_remote_public=False`:
    - Allows: `localhost`, `host.docker.internal`, single-label Docker service hostnames,
      Tailscale MagicDNS (`*.ts.net`), loopback IPs (`127.0.0.0/8`, `::1`), RFC1918
      private LAN IPs (`10/8`, `172.16/12`, `192.168/16`), and Tailscale CGNAT (`100.64/10`).
    - Rejects all public domains (e.g., `api.openai.com`, `api.groq.com`) and public IPs.
    """
    raw = (url or "").strip()
    if not raw:
        raise RemoteLLMDisallowedError(message="LLM base URL cannot be empty")

    parsed = urlparse(raw)

    if parsed.scheme not in ("http", "https"):
        raise RemoteLLMDisallowedError(
            message=f"Unsupported URL scheme {parsed.scheme!r}; only http/https allowed",
            details={"scheme": parsed.scheme},
        )

    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise RemoteLLMDisallowedError(
            message="URLs with embedded credentials/userinfo are forbidden",
            details={"reason": "embedded_userinfo"},
        )

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise RemoteLLMDisallowedError(message="LLM base URL is missing a valid hostname")

    if allow_remote_public:
        return raw.rstrip("/")

    # Explicit local & Docker hostnames
    if hostname in {"localhost", "host.docker.internal"}:
        return raw.rstrip("/")

    # Tailscale MagicDNS private domain
    if hostname.endswith(".ts.net") and len(hostname) > len(".ts.net"):
        return raw.rstrip("/")

    # Check IP address literals
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_loopback:
            return raw.rstrip("/")
        if isinstance(ip, ipaddress.IPv4Address):
            if any(ip in net for net in _RFC1918_NETWORKS) or ip in _TAILSCALE_CGNAT:
                return raw.rstrip("/")
        elif isinstance(ip, ipaddress.IPv6Address):
            if ip.is_private and not ip.is_global:
                return raw.rstrip("/")
        raise RemoteLLMDisallowedError(
            message=f"Public IP {hostname!r} blocked because ALLOW_REMOTE_PUBLIC_LLM=false",
            details={"hostname": hostname},
        )
    except ValueError:
        # Not an IP literal — allow single-label internal Docker Compose hostnames only
        if "." not in hostname and _SINGLE_LABEL_HOST_RE.match(hostname):
            return raw.rstrip("/")

    raise RemoteLLMDisallowedError(
        message=(
            f"Remote public LLM host {hostname!r} is blocked because ALLOW_REMOTE_PUBLIC_LLM=false. "
            "Use localhost, an RFC1918 LAN IP, a Tailscale 100.64.0.0/10 / *.ts.net address, "
            "or explicitly enable ALLOW_REMOTE_PUBLIC_LLM=true."
        ),
        details={"hostname": hostname},
    )


# =============================================================================
# SANITIZATION, JSON EXTRACTION & PII SCRUBBING
# =============================================================================


def _message_text(message: Dict[str, Any], thinking_enabled: bool) -> str:
    """The assistant text of one OpenAI-style choice.

    mlx_lm.server (>= 0.30) splits output into `content` and a non-standard `reasoning` field, and
    starts a reply in the reasoning state whenever the prompt's last `<think>` token is not closed.
    Our own output contract says "Do NOT include ... <think> tags", which the Qwen3 tokenizer encodes
    as that very token, so every structured reply arrived as content=None + reasoning=<the JSON>.
    With thinking disabled nothing is supposed to be reasoning, so the text there IS the answer.
    With thinking enabled the reasoning is not the answer and is never promoted.
    """
    content = message.get("content") or ""
    if content.strip() or thinking_enabled:
        return content
    for key in ("reasoning", "reasoning_content"):
        alt = message.get(key)
        if isinstance(alt, str) and alt.strip():
            return alt
    return content


def strip_thinking_and_fences(raw_text: str) -> str:
    """Remove Qwen3 `<think>...</think>` reasoning blocks and markdown code fences."""
    text = str(raw_text or "")
    text = _THINK_CLOSED_RE.sub("", text)
    text = _THINK_OPEN_RE.sub("", text)
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```\s*$", "", text)
    return text.strip()


def extract_json_payload(raw_text: str) -> str:
    """Extract the first balanced top-level JSON object or array after stripping thinking blocks."""
    cleaned = strip_thinking_and_fences(raw_text)
    if not cleaned:
        return ""
    if (cleaned.startswith("{") and cleaned.endswith("}")) or (
        cleaned.startswith("[") and cleaned.endswith("]")
    ):
        return cleaned

    start = -1
    open_ch = ""
    close_ch = ""
    for idx, ch in enumerate(cleaned):
        if ch in "{[":
            start = idx
            open_ch = ch
            close_ch = "}" if ch == "{" else "]"
            break
    if start == -1:
        return cleaned

    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(cleaned)):
        ch = cleaned[idx]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return cleaned[start : idx + 1]
    return cleaned[start:]


def scrub_pii(text: str) -> str:
    """Scrub emails, Bearer tokens, JWTs, and API keys before writing training trajectories."""
    s = str(text or "")
    s = _BEARER_RE.sub("Bearer [REDACTED_TOKEN]", s)
    s = _JWT_RE.sub("[REDACTED_JWT]", s)
    s = _API_KEY_RE.sub("[REDACTED_KEY]", s)
    s = _EMAIL_RE.sub("[REDACTED_EMAIL]", s)
    return s


MAX_FAILED_OUTPUT_ECHO_CHARS = 6000
MAX_VALIDATION_FEEDBACK_CHARS = 600


def format_validation_feedback(exc: BaseException, *, max_errors: int = 8) -> str:
    """Compact, version-independent validation feedback for retry turns and tool stderr.

    Uses `ValidationError.errors(include_url=False)` so the text never carries
    `errors.pydantic.dev/<version>` URLs or echoes large input values; one line per error:
    `<n> validation error(s) for <Model>` then `- <loc>: <msg> [type=<type>]`.
    """
    if isinstance(exc, ValidationError):
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        count = len(errors)
        lines = [f"{count} validation error{'s' if count != 1 else ''} for {exc.title}"]
        for err in errors[:max_errors]:
            loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
            lines.append(f"- {loc}: {err.get('msg', 'invalid')} [type={err.get('type', 'unknown')}]")
        if count > max_errors:
            lines.append(f"- ... {count - max_errors} more")
        return "\n".join(lines)
    if isinstance(exc, json.JSONDecodeError):
        return f"Invalid JSON: {exc.msg} at line {exc.lineno} column {exc.colno}"
    return str(exc).strip() or exc.__class__.__name__


def _compact_schema_json(schema_model: Type[BaseModel]) -> str:
    return json.dumps(schema_model.model_json_schema(), separators=(",", ":"))


# =============================================================================
# RUN BUDGET & ENDPOINT CIRCUIT BREAKER
# =============================================================================


@dataclass
class RunBudget:
    """Hard per-run FinOps & loop circuit breaker."""

    max_steps: int = field(default_factory=lambda: settings.RUN_MAX_STEPS)
    max_tokens: int = field(default_factory=lambda: settings.RUN_MAX_TOKENS)
    max_wall_time_s: float = field(default_factory=lambda: settings.RUN_MAX_WALL_TIME_SECONDS)
    steps_used: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    started_monotonic: float = field(default_factory=time.monotonic)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def elapsed_s(self) -> float:
        return time.monotonic() - self.started_monotonic

    def check_before_step(self) -> None:
        if self.steps_used >= self.max_steps:
            raise BudgetExceededError(
                message=f"Run step budget exhausted ({self.steps_used}/{self.max_steps} steps)",
                details={"reason": "max_steps", "steps_used": self.steps_used, "max_steps": self.max_steps},
            )
        if self.total_tokens >= self.max_tokens:
            raise BudgetExceededError(
                message=f"Run token budget exhausted ({self.total_tokens}/{self.max_tokens} tokens)",
                details={"reason": "max_tokens", "total_tokens": self.total_tokens, "max_tokens": self.max_tokens},
            )
        if self.elapsed_s >= self.max_wall_time_s:
            raise BudgetExceededError(
                message=f"Run wall-clock timeout exceeded ({self.elapsed_s:.1f}s/{self.max_wall_time_s:.1f}s)",
                details={"reason": "max_wall_time_s", "elapsed_s": round(self.elapsed_s, 2)},
            )

    def record_usage(self, prompt_tokens: int, completion_tokens: int) -> None:
        self.steps_used += 1
        self.prompt_tokens += max(0, int(prompt_tokens))
        self.completion_tokens += max(0, int(completion_tokens))
        if self.total_tokens > self.max_tokens:
            raise BudgetExceededError(
                message=f"Run token budget exceeded after step ({self.total_tokens}/{self.max_tokens} tokens)",
                details={"reason": "max_tokens", "total_tokens": self.total_tokens, "max_tokens": self.max_tokens},
            )


class EndpointCircuitBreaker:
    """Per-endpoint failure circuit breaker (`CLOSED` -> `OPEN` -> `HALF_OPEN`)."""

    def __init__(self, failure_threshold: int = 5, cooldown_seconds: float = 30.0) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown_seconds = max(0.1, cooldown_seconds)
        self._consecutive_failures = 0
        self._opened_at: Optional[float] = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if (time.monotonic() - self._opened_at) >= self.cooldown_seconds:
            # Transition to half-open
            return False
        return True

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._opened_at = None

    def record_failure(self) -> bool:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._opened_at = time.monotonic()
            return True
        return False

    def reset(self) -> None:
        self._consecutive_failures = 0
        self._opened_at = None


# =============================================================================
# MODEL REGISTRY & GATEWAY RESULT
# =============================================================================


@dataclass(frozen=True)
class ModelProfile:
    tier: ModelTier
    model_id: str
    base_url: str
    temperature: float
    max_tokens: int
    timeout_seconds: float
    enable_thinking: bool
    task_type: str = "structured"


@dataclass
class GatewayResult(Generic[T]):
    parsed: T
    raw_text: str
    tier_used: ModelTier
    model_id: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float
    fallback_triggered: bool = False
    attempts: int = 1


# =============================================================================
# DETERMINISTIC MOCK PROVIDER (0 GB LOCAL MODELS)
# =============================================================================


def _deterministic_mock_json(schema_model: Type[BaseModel], user_prompt: str) -> str:
    """Generate deterministic, schema-valid JSON for every Elevare Pydantic contract
    so local development and pytest require 0 GB of model weights."""
    name = schema_model.__name__
    lower = (user_prompt or "").lower()

    # Infer rough domain from prompt text
    domain = "SaaS"
    if any(k in lower for k in ("fintech", "payment", "bank", "treasury", "invoice", "budget")):
        domain = "Fintech"
    elif any(k in lower for k in ("health", "clinic", "patient", "medical", "hipaa", "doctor")):
        domain = "HealthTech"
    elif any(k in lower for k in ("student", "school", "education", "edtech", "study", "course")):
        domain = "EdTech"
    elif any(k in lower for k in ("climate", "carbon", "sustain", "energy")):
        domain = "ClimateTech"
    elif any(k in lower for k in ("ecommerce", "e-commerce", "shop", "retail", "marketplace")):
        domain = "E-commerce"

    if name == "RefinedIdea":
        first_line = (user_prompt or "Innovative Startup").strip().splitlines()[0][:80]
        title = re.sub(r"^(user idea|startup idea)\s*:\s*", "", first_line, flags=re.I).strip() or "Elevare Concept"
        return json.dumps(
            {
                "idea_title": title[:120],
                "problem_statement": f"Target users in {domain} experience slow, error-prone manual workflows that create measurable operational friction.",
                "solution_concept": f"A structured {domain} software workflow automating core analysis and decision steps end-to-end.",
                "target_user": f"Early-stage {domain} operators and teams",
                "core_domain": domain,
                "suggested_location": "US",
                "nlp_suggestions": [
                    "Quantify time or dollars saved per customer workflow.",
                    "Narrow the beachhead segment to one high-urgency buyer persona.",
                ],
                "initial_feasibility_score": 4.0,
            }
        )

    if name == "IdeaStructure":
        return json.dumps(
            {
                "refined_title": f"{domain} Workflow Automation Platform",
                "core_domain": domain,
                "target_vertical": f"{domain} Operations",
                "tech_stack": ["Python", "FastAPI", "PostgreSQL", "React"],
                "regulatory_needs": ["HIPAA"] if domain == "HealthTech" else (["PCI-DSS"] if domain == "Fintech" else ["GDPR"]),
                "co_founder_roles": ["Domain Lead", "Full-Stack Engineer"],
                "search_queries": {
                    "github": f"topic:{domain.lower()} language:python",
                    "events": f"{domain} Founder Summit",
                },
            }
        )

    if name == "DimensionalAnalysisPayload":
        return json.dumps(
            {
                "scores": {
                    "problem_clarity": 0.78,
                    "problem_significance": 0.81,
                    "solution_specificity": 0.74,
                    "technical_complexity": "medium",
                    "market_validation": 0.62,
                    "technical_viability": 0.86,
                    "differentiation": 0.71,
                    "scalability": 0.79,
                },
                "explanations": {
                    "problem_clarity": "Clear articulation of workflow pain in the prompt.",
                    "problem_significance": "Addresses recurring cost and time friction.",
                    "solution_specificity": "Concrete software workflow approach.",
                    "technical_complexity": "Achievable with standard modern web and data infrastructure.",
                    "market_validation": "Moderate assumed demand; requires customer discovery interviews.",
                    "technical_viability": "High feasibility using existing frameworks.",
                    "differentiation": "Focused vertical automation offers wedge differentiation.",
                    "scalability": "Software delivery scales efficiently across markets.",
                },
                "focus_areas": [
                    "Run 15 structured discovery interviews with target buyers.",
                    "Benchmark against top 3 incumbent tools.",
                ],
                "top_strengths": [
                    "Clear operational pain point",
                    "High technical feasibility for rapid MVP",
                ],
                "domain": [domain.lower()],
                "domain_confidence": 0.85,
            }
        )

    if name == "BatchedCofounderEvaluation":
        # Parse candidate IDs embedded in the Stage-2 batch prompt (`candidate_id=<id>` or `"id": "<id>"`)
        found_ids = re.findall(r'"candidate_id"\s*:\s*"([^"]+)"', user_prompt)
        if not found_ids:
            found_ids = re.findall(r"candidate_id=([A-Za-z0-9_\-]+)", user_prompt)
        evals = []
        for idx, cid in enumerate(found_ids):
            score = max(45, 92 - idx * 4)
            action = "Must Connect" if score >= 80 else ("Strong Option" if score >= 65 else "Explore")
            evals.append(
                {
                    "candidate_id": cid,
                    "role_type": "Technical Co-Founder" if idx % 2 == 0 else "Growth & Product Lead",
                    "match_percentage": score,
                    "synergy_analysis": f"Complementary execution depth aligned with this {domain} concept's core roadmap.",
                    "missing_skills_filled": ["System Architecture", "Domain Execution"] if idx % 2 == 0 else ["GTM", "Customer Discovery"],
                    "recommended_action": action,
                    "intro_message": f"Hi! Your background looks closely aligned with our {domain} build — open to a quick founder chat?",
                }
            )
        return json.dumps({"evaluations": evals})

    if name == "RoadmapGenerationPayload":
        return json.dumps(
            {
                "total_duration_months": 12,
                "phases": [
                    {
                        "phase_number": 1,
                        "title": "Discovery & Design Partner Validation",
                        "subtitle": f"Validate core {domain} pain with 15 design partners",
                        "timeline": "Month 1-2",
                        "description": "Interview target buyers, confirm willingness to pay, and lock narrow MVP scope.",
                        "key_activities": ["Conduct 15 buyer interviews", "Build clickable prototype", "Confirm compliance checklist"],
                        "deliverables": ["Validated problem brief", "MVP PRD", "3 design partner LOIs"],
                        "success_metrics": ["15 interviews completed", "3 design partners committed"],
                        "estimated_cost": "$2K-$5K",
                        "risk_level": "Low",
                    },
                    {
                        "phase_number": 2,
                        "title": "MVP Build & Private Beta",
                        "subtitle": "Ship core workflow to early adopters",
                        "timeline": "Month 3-6",
                        "description": "Deliver core automated workflow with instrumentation, security controls, and weekly iteration.",
                        "key_activities": ["Build core backend + UI", "Onboard beta cohort", "Measure weekly retention"],
                        "deliverables": ["Production MVP", "Onboarding guide", "Retention dashboard"],
                        "success_metrics": ["25 active beta users", "Weekly retention > 40%"],
                        "estimated_cost": "$10K-$20K",
                        "risk_level": "Medium",
                    },
                    {
                        "phase_number": 3,
                        "title": "Go-to-Market & Seed Readiness",
                        "subtitle": "Convert beta users to paid contracts",
                        "timeline": "Month 7-12",
                        "description": "Establish repeatable acquisition channel, tighten unit economics, and prepare investor data room.",
                        "key_activities": ["Launch paid tiers", "Automate onboarding", "Publish case studies"],
                        "deliverables": ["Paid customer base", "GTM playbook", "Seed deck"],
                        "success_metrics": ["10+ paying accounts", "Net churn < 5%"],
                        "estimated_cost": "$25K-$50K",
                        "risk_level": "High",
                    },
                ],
                "critical_path": [
                    "Secure 3 design partners before writing full production code",
                    "Achieve >40% weekly retention in beta before paid acquisition",
                ],
                "funding_requirements": {
                    "seed": "$150K-$500K pre-seed/seed once beta retention is proven",
                    "bootstrap_viable": "Yes",
                },
                "team_requirements": {"founders": 2, "early_hires": 2, "contractors": 1},
            }
        )

    if name == "OutreachDraftPayload":
        return json.dumps(
            {
                "draft_message": f"Hi! Your background stood out while building our {domain} product — would you be open to a quick 15-min founder chat?",
            }
        )

    if name == "EventListPayload":
        return json.dumps(
            {
                "events": [
                    {
                        "title": f"{domain} Founders Summit",
                        "date": "Upcoming Quarter",
                        "location": "Virtual",
                        "type": "Conference",
                        "relevance": f"High-signal networking with early-stage {domain} builders and seed investors.",
                        "url": "https://example.com/founders-summit",
                        "price": "Free",
                        "tag": "Featured",
                    }
                ]
            }
        )

    if name == "SyntheticPersonaListPayload":
        return json.dumps(
            {
                "profiles": [
                    {
                        "name": "Maya Brooks",
                        "role_type": "Business Strategist",
                        "bio": f"Go-to-market operator experienced in launching early {domain} products with design partners.",
                        "top_strengths": ["Customer Discovery", "Enterprise Pilots", "Pricing Strategy"],
                        "strategic_value": "Bridges technical product execution with early revenue validation.",
                        "match_percentage": 84,
                        "synergy_analysis": f"Complements engineering founders with structured {domain} GTM playbooks.",
                        "recommended_action": "Must Connect",
                        "intro_message": f"Hi Maya, building a {domain} workflow tool and would love to compare notes on GTM!",
                        "source": "synthetic",
                    }
                ]
            }
        )

    if name == "ConceptCardPayload":
        return json.dumps(
            {
                "title": f"{domain} Copilot",
                "one_line": f"Automates high-friction {domain} operations for lean teams.",
                "problem_summary": f"Teams in {domain} lose hours every week to manual coordination and fragmented tools.",
                "why_now": "Modern local-first AI models enable fast, private workflow automation at near-zero marginal cost.",
                "solution_overview": "An integrated validation, analysis, and execution workspace built around structured data contracts.",
                "key_features": ["Automated extraction", "Rubric scoring", "Actionable execution roadmap"],
                "target_users": f"Early-stage {domain} founders and small operations teams",
                "user_journey": "Describe workflow -> review structured analysis -> execute prioritized milestones.",
                "value_proposition": "Cuts planning and validation cycles from weeks to minutes.",
                "differentiation": "Schema-enforced deterministic pipeline with explainable scoring.",
                "business_model": "Freemium SaaS with team workspace subscriptions.",
                "future_expansion": "Domain-specialized fine-tuned SLM adapters and team integrations.",
            }
        )

    # Generic fallback for arbitrary simple test schemas
    schema = schema_model.model_json_schema()
    props = schema.get("properties", {})
    payload: Dict[str, Any] = {}
    for key, spec in props.items():
        t = spec.get("type")
        if "enum" in spec and spec["enum"]:
            payload[key] = spec["enum"][0]
        elif t == "integer":
            payload[key] = spec.get("minimum", 1)
        elif t == "number":
            payload[key] = float(spec.get("minimum", 0.5))
        elif t == "boolean":
            payload[key] = True
        elif t == "array":
            payload[key] = []
        elif t == "object":
            payload[key] = {}
        else:
            payload[key] = f"mock_{key}"
    return json.dumps(payload)


# =============================================================================
# MODEL GATEWAY
# =============================================================================


class ModelGateway:
    """Air-gapped OpenAI-compatible ModelGateway with constrained JSON decoding,
    Tier-1 -> Tier-2 escalation, FinOps budgets, OTel spans, and trajectory capture."""

    def __init__(self, cfg: Optional[Settings] = None) -> None:
        self.cfg = cfg or settings
        self._breakers: Dict[str, EndpointCircuitBreaker] = {}
        self._response_format_unsupported: set[str] = set()

        # Eagerly enforce air-gap policy whenever openai_compatible mode is selected
        if self.cfg.LLM_PROVIDER == "openai_compatible":
            validate_llm_base_url(
                self.cfg.LLM_BASE_URL,
                allow_remote_public=self.cfg.ALLOW_REMOTE_PUBLIC_LLM,
            )
            if self.cfg.TIER2_BASE_URL:
                validate_llm_base_url(
                    self.cfg.TIER2_BASE_URL,
                    allow_remote_public=self.cfg.ALLOW_REMOTE_PUBLIC_LLM,
                )
            if getattr(self.cfg, "LLM_CHAT_BASE_URL", None):
                validate_llm_base_url(
                    self.cfg.LLM_CHAT_BASE_URL,
                    allow_remote_public=self.cfg.ALLOW_REMOTE_PUBLIC_LLM,
                )

    def get_profile(
        self,
        tier: ModelTier,
        *,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        enable_thinking: Optional[bool] = None,
        task_type: TaskType = "structured",
    ) -> ModelProfile:
        """Tier-1 routing is task-aware: `chat` goes to LLM_CHAT_MODEL / LLM_CHAT_BASE_URL (default: Tier 1),
        while structured, tool_routing and rag stay on Tier 1 (the fine-tuned SLM). Tier 2 is not task-routed:
        it is the larger escalation model for every task type."""
        if task_type not in TASK_TYPES:
            raise ValueError(f"unknown task_type {task_type!r}; expected one of {TASK_TYPES}")
        if tier == ModelTier.TIER1:
            chat = task_type == "chat"
            base_url = self.cfg.effective_chat_base_url if chat else self.cfg.LLM_BASE_URL
            return ModelProfile(
                tier=ModelTier.TIER1,
                model_id=self.cfg.effective_chat_model if chat else self.cfg.effective_tier1_model,
                base_url=base_url,
                task_type=task_type,
                temperature=self.cfg.TIER1_TEMPERATURE if temperature is None else temperature,
                max_tokens=self.cfg.TIER1_MAX_TOKENS if max_tokens is None else max_tokens,
                timeout_seconds=self.cfg.TIER1_TIMEOUT_SECONDS,
                enable_thinking=self.cfg.TIER1_ENABLE_THINKING if enable_thinking is None else enable_thinking,
            )
        base_url = self.cfg.effective_tier2_base_url
        return ModelProfile(
            tier=ModelTier.TIER2,
            model_id=self.cfg.TIER2_MODEL,
            base_url=base_url,
            temperature=self.cfg.TIER2_TEMPERATURE if temperature is None else temperature,
            max_tokens=self.cfg.TIER2_MAX_TOKENS if max_tokens is None else max_tokens,
            timeout_seconds=self.cfg.TIER2_TIMEOUT_SECONDS,
            enable_thinking=self.cfg.TIER2_ENABLE_THINKING if enable_thinking is None else enable_thinking,
            task_type=task_type,
        )

    def _get_breaker(self, base_url: str) -> EndpointCircuitBreaker:
        key = base_url.rstrip("/")
        if key not in self._breakers:
            self._breakers[key] = EndpointCircuitBreaker(
                failure_threshold=self.cfg.LLM_CIRCUIT_BREAKER_THRESHOLD,
                cooldown_seconds=self.cfg.LLM_CIRCUIT_BREAKER_COOLDOWN_SECONDS,
            )
        return self._breakers[key]

    def _build_structured_messages(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_model: Type[BaseModel],
        validation_feedback: Optional[str] = None,
        failed_output: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """Always embed compact JSON Schema + raw-JSON contract so backends like
        `mlx_lm.server` (which ignore `response_format`) still emit valid JSON.

        Retry layout (matches the SLM fine-tuning data exactly):
        `[system, user, assistant(failed_output), user(feedback)]` so the model sees
        its own invalid attempt next to the concise validator errors.
        """
        compact_schema = _compact_schema_json(schema_model)
        enforced_system = (
            f"{system_prompt.strip()}\n\n"
            "STRICT OUTPUT CONTRACT:\n"
            "Return ONLY a single raw JSON object strictly conforming to this JSON Schema. "
            "Do NOT include markdown fences, commentary, extra keys, or <think> tags.\n"
            f"JSON_SCHEMA: {compact_schema}"
        )
        messages: List[Dict[str, str]] = [
            {"role": "system", "content": enforced_system},
            {"role": "user", "content": user_prompt.strip()},
        ]
        if validation_feedback:
            if failed_output is not None and failed_output.strip():
                messages.append(
                    {"role": "assistant", "content": failed_output.strip()[:MAX_FAILED_OUTPUT_ECHO_CHARS]}
                )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your previous JSON failed strict schema validation. "
                        "Fix these exact errors and return ONLY valid raw JSON:\n"
                        f"{validation_feedback[:MAX_VALIDATION_FEEDBACK_CHARS]}"
                    ),
                }
            )
        return messages

    def _build_request_body(
        self,
        profile: ModelProfile,
        messages: List[Dict[str, str]],
        schema_model: Optional[Type[BaseModel]],
        use_response_format: bool,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": profile.model_id,
            "messages": messages,
            "temperature": profile.temperature,
            "max_tokens": profile.max_tokens,  # ALWAYS explicit — never rely on mlx_lm.server 512 default
        }
        # Disable Qwen3 thinking mode on Tier-1 extraction for low latency
        if not profile.enable_thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}
            body["think"] = False

        if schema_model is not None and use_response_format:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_model.__name__,
                    "schema": schema_model.model_json_schema(),
                    "strict": True,
                },
            }
        return body

    def _build_headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.cfg.LLM_API_KEY:
            headers["Authorization"] = f"Bearer {self.cfg.LLM_API_KEY}"
        return headers

    def _call_backend_sync(
        self,
        profile: ModelProfile,
        messages: List[Dict[str, str]],
        schema_model: Optional[Type[BaseModel]],
    ) -> Tuple[str, int, int]:
        if self.cfg.LLM_PROVIDER == "mock":
            if schema_model is not None:
                user_text = next((m["content"] for m in messages if m["role"] == "user"), "")
                raw = _deterministic_mock_json(schema_model, user_text)
            else:
                raw = "Mock response generated cleanly by Elevare local air-gapped ModelGateway."
            prompt_toks = max(1, sum(len(m["content"]) for m in messages) // 4)
            comp_toks = max(1, len(raw) // 4)
            return raw, prompt_toks, comp_toks

        safe_base = validate_llm_base_url(
            profile.base_url,
            allow_remote_public=self.cfg.ALLOW_REMOTE_PUBLIC_LLM,
        )
        breaker = self._get_breaker(safe_base)
        if breaker.is_open:
            raise ModelGatewayUnavailableError(
                message=f"Circuit breaker OPEN for endpoint {safe_base}",
                details={"endpoint": safe_base, "circuit_breaker_tripped": True},
            )

        endpoint = f"{safe_base}/chat/completions"
        use_rf = bool(
            self.cfg.SEND_RESPONSE_FORMAT
            and schema_model is not None
            and safe_base not in self._response_format_unsupported
        )

        body = self._build_request_body(profile, messages, schema_model, use_rf)
        headers = self._build_headers()

        try:
            with httpx.Client(timeout=profile.timeout_seconds) as client:
                resp = client.post(endpoint, json=body, headers=headers)
                # Auto-fallback if backend rejects `response_format` with 400/422
                if resp.status_code in (400, 422) and use_rf:
                    logger.info(
                        f"Backend {safe_base} rejected response_format ({resp.status_code}); "
                        "retrying with prompt-enforced JSON schema."
                    )
                    self._response_format_unsupported.add(safe_base)
                    body_no_rf = self._build_request_body(profile, messages, schema_model, False)
                    resp = client.post(endpoint, json=body_no_rf, headers=headers)

                if resp.status_code >= 500 or resp.status_code == 429:
                    breaker.record_failure()
                    raise ModelGatewayUnavailableError(
                        message=f"LLM backend HTTP {resp.status_code}",
                        details={"status_code": resp.status_code, "endpoint": safe_base},
                    )
                resp.raise_for_status()
                data = resp.json()
                breaker.record_success()
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            breaker.record_failure()
            raise ModelGatewayUnavailableError(
                message=f"LLM backend transport error: {type(exc).__name__}",
                details={"endpoint": safe_base, "error_type": type(exc).__name__},
            ) from exc
        except ModelGatewayUnavailableError:
            raise
        except Exception as exc:
            breaker.record_failure()
            raise ModelGatewayUnavailableError(
                message=f"LLM backend error: {exc}",
                details={"endpoint": safe_base},
            ) from exc

        choices = data.get("choices") or []
        content = _message_text(choices[0].get("message") or {}, profile.enable_thinking) if choices else ""
        usage = data.get("usage") or {}
        prompt_toks = int(usage.get("prompt_tokens") or max(1, sum(len(m["content"]) for m in messages) // 4))
        comp_toks = int(usage.get("completion_tokens") or max(1, len(content) // 4))
        return content, prompt_toks, comp_toks

    async def _call_backend_async(
        self,
        profile: ModelProfile,
        messages: List[Dict[str, str]],
        schema_model: Optional[Type[BaseModel]],
    ) -> Tuple[str, int, int]:
        if self.cfg.LLM_PROVIDER == "mock":
            return self._call_backend_sync(profile, messages, schema_model)

        safe_base = validate_llm_base_url(
            profile.base_url,
            allow_remote_public=self.cfg.ALLOW_REMOTE_PUBLIC_LLM,
        )
        breaker = self._get_breaker(safe_base)
        if breaker.is_open:
            raise ModelGatewayUnavailableError(
                message=f"Circuit breaker OPEN for endpoint {safe_base}",
                details={"endpoint": safe_base, "circuit_breaker_tripped": True},
            )

        endpoint = f"{safe_base}/chat/completions"
        use_rf = bool(
            self.cfg.SEND_RESPONSE_FORMAT
            and schema_model is not None
            and safe_base not in self._response_format_unsupported
        )

        body = self._build_request_body(profile, messages, schema_model, use_rf)
        headers = self._build_headers()

        try:
            async with httpx.AsyncClient(timeout=profile.timeout_seconds) as client:
                resp = await client.post(endpoint, json=body, headers=headers)
                if resp.status_code in (400, 422) and use_rf:
                    logger.info(
                        f"Backend {safe_base} rejected response_format ({resp.status_code}); "
                        "retrying with prompt-enforced JSON schema."
                    )
                    self._response_format_unsupported.add(safe_base)
                    body_no_rf = self._build_request_body(profile, messages, schema_model, False)
                    resp = await client.post(endpoint, json=body_no_rf, headers=headers)

                if resp.status_code >= 500 or resp.status_code == 429:
                    breaker.record_failure()
                    raise ModelGatewayUnavailableError(
                        message=f"LLM backend HTTP {resp.status_code}",
                        details={"status_code": resp.status_code, "endpoint": safe_base},
                    )
                resp.raise_for_status()
                data = resp.json()
                breaker.record_success()
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            breaker.record_failure()
            raise ModelGatewayUnavailableError(
                message=f"LLM backend transport error: {type(exc).__name__}",
                details={"endpoint": safe_base, "error_type": type(exc).__name__},
            ) from exc
        except ModelGatewayUnavailableError:
            raise
        except Exception as exc:
            breaker.record_failure()
            raise ModelGatewayUnavailableError(
                message=f"LLM backend error: {exc}",
                details={"endpoint": safe_base},
            ) from exc

        choices = data.get("choices") or []
        content = _message_text(choices[0].get("message") or {}, profile.enable_thinking) if choices else ""
        usage = data.get("usage") or {}
        prompt_toks = int(usage.get("prompt_tokens") or max(1, sum(len(m["content"]) for m in messages) // 4))
        comp_toks = int(usage.get("completion_tokens") or max(1, len(content) // 4))
        return content, prompt_toks, comp_toks

    def _capture_trajectory(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        assistant_content: str,
        task_name: str,
        schema_name: Optional[str],
        tier_used: ModelTier,
        model_id: str,
        escalated_from_tier1: bool,
        tenant_id: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        """Write PII-scrubbed pure `{"messages": [...]}` JSONL for `mlx_lm.lora`
        plus a separate `.meta.jsonl` sidecar so MLX's training schema is never polluted."""
        capture_path = self.cfg.TRAJECTORY_CAPTURE_PATH
        if not capture_path:
            return

        try:
            train_file = Path(capture_path)
            train_file.parent.mkdir(parents=True, exist_ok=True)
            meta_file = Path(f"{capture_path}.meta.jsonl")

            # Strict mlx_lm.lora format — ONLY the "messages" key!
            mlx_record = {
                "messages": [
                    {"role": "system", "content": scrub_pii(system_prompt)},
                    {"role": "user", "content": scrub_pii(user_prompt)},
                    {"role": "assistant", "content": scrub_pii(assistant_content)},
                ]
            }
            meta_record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "task": task_name,
                "schema_name": schema_name,
                "tier_used": tier_used.value,
                "model_id": model_id,
                "escalated_from_tier1": escalated_from_tier1,
                "tenant_id": tenant_id,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            }

            with _CAPTURE_LOCK:
                with train_file.open("a", encoding="utf-8") as tf:
                    tf.write(json.dumps(mlx_record, ensure_ascii=False) + "\n")
                with meta_file.open("a", encoding="utf-8") as mf:
                    mf.write(json.dumps(meta_record, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.warning(f"Trajectory capture write failed (non-fatal): {exc}")

    def _parse_and_validate(self, raw_text: str, schema_model: Type[T]) -> T:
        json_str = extract_json_payload(raw_text)
        if not json_str:
            raise ValueError("Empty JSON response from model")
        return schema_model.model_validate_json(json_str)

    # =========================================================================
    # STRUCTURED GENERATION WITH TIER-1 -> TIER-2 ESCALATION (SYNC & ASYNC)
    # =========================================================================

    def generate_structured_sync(
        self,
        *,
        task_name: str,
        system_prompt: str,
        user_prompt: str,
        schema_model: Type[T],
        tier: ModelTier = ModelTier.TIER1,
        tenant_id: str = "default",
        budget: Optional[RunBudget] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        task_type: TaskType = "structured",
    ) -> GatewayResult[T]:
        started = time.perf_counter()
        active_budget = budget or RunBudget(
            max_steps=self.cfg.RUN_MAX_STEPS,
            max_tokens=self.cfg.RUN_MAX_TOKENS,
            max_wall_time_s=self.cfg.RUN_MAX_WALL_TIME_SECONDS,
        )

        # Tier 1 gets 2 attempts before escalating to Tier 2 (2 attempts)
        plan: List[Tuple[ModelTier, bool]] = (
            [
                (ModelTier.TIER1, False),
                (ModelTier.TIER1, False),
                (ModelTier.TIER2, True),
                (ModelTier.TIER2, True),
            ]
            if tier == ModelTier.TIER1
            else [(ModelTier.TIER2, False), (ModelTier.TIER2, False)]
        )

        initial_profile = self.get_profile(tier, max_tokens=max_tokens, temperature=temperature, task_type=task_type)
        total_prompt_toks = 0
        total_comp_toks = 0
        fallback_triggered = False
        fallback_reason = ""
        last_feedback: Optional[str] = None
        last_failed_output: Optional[str] = None
        last_error: Optional[Exception] = None
        attempts = 0

        with llm_span(
            f"llm.{task_name}",
            tenant_id=tenant_id,
            tier=tier.value,
            model_id=initial_profile.model_id,
            extra={"schema_name": schema_model.__name__},
        ) as span_state:
            for current_tier, is_escalation in plan:
                profile = self.get_profile(
                    current_tier, max_tokens=max_tokens, temperature=temperature, task_type=task_type
                )
                if is_escalation and not fallback_triggered:
                    fallback_triggered = True
                    logger.warning(
                        f"Escalating task={task_name} from TIER1 -> TIER2 ({profile.model_id}) "
                        f"after repeated failures ({fallback_reason})"
                    )

                span_state["tier"] = current_tier.value
                span_state["model_id"] = profile.model_id
                span_state["fallback_triggered"] = fallback_triggered

                try:
                    active_budget.check_before_step()
                except BudgetExceededError:
                    span_state["circuit_breaker_tripped"] = True
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    record_llm_metrics(
                        tier=current_tier.value,
                        model_id=profile.model_id,
                        status="budget_exceeded",
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        fallback_reason=fallback_reason,
                        circuit_breaker_tripped=True,
                        breaker_kind="run_budget",
                    )
                    raise

                attempts += 1
                messages = self._build_structured_messages(
                    system_prompt,
                    user_prompt,
                    schema_model,
                    validation_feedback=last_feedback,
                    failed_output=last_failed_output,
                )
                try:
                    raw, p_toks, c_toks = self._call_backend_sync(profile, messages, schema_model)
                    total_prompt_toks += p_toks
                    total_comp_toks += c_toks
                    span_state["prompt_tokens"] = total_prompt_toks
                    span_state["completion_tokens"] = total_comp_toks
                    active_budget.record_usage(p_toks, c_toks)
                except BudgetExceededError:
                    span_state["circuit_breaker_tripped"] = True
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    record_llm_metrics(
                        tier=current_tier.value,
                        model_id=profile.model_id,
                        status="budget_exceeded",
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        circuit_breaker_tripped=True,
                        breaker_kind="run_budget",
                    )
                    raise
                except RemoteLLMDisallowedError:
                    raise
                except ModelGatewayUnavailableError as exc:
                    last_error = exc
                    fallback_reason = exc.details.get("error_type", "backend_unavailable")
                    if exc.details.get("circuit_breaker_tripped"):
                        span_state["circuit_breaker_tripped"] = True
                    continue

                try:
                    parsed = self._parse_and_validate(raw, schema_model)
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    record_llm_metrics(
                        tier=current_tier.value,
                        model_id=profile.model_id,
                        status="ok",
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        fallback_reason=fallback_reason,
                    )
                    self._capture_trajectory(
                        system_prompt=messages[0]["content"],
                        user_prompt=user_prompt,
                        assistant_content=parsed.model_dump_json(),
                        task_name=task_name,
                        schema_name=schema_model.__name__,
                        tier_used=current_tier,
                        model_id=profile.model_id,
                        escalated_from_tier1=fallback_triggered,
                        tenant_id=tenant_id,
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                    )
                    return GatewayResult(
                        parsed=parsed,
                        raw_text=raw,
                        tier_used=current_tier,
                        model_id=profile.model_id,
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        attempts=attempts,
                    )
                except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                    last_error = exc
                    fallback_reason = "schema_validation_failed"
                    last_feedback = format_validation_feedback(exc)[:MAX_VALIDATION_FEEDBACK_CHARS]
                    last_failed_output = raw
                    continue

            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            record_llm_metrics(
                tier=span_state["tier"],
                model_id=span_state["model_id"],
                status="failed",
                prompt_tokens=total_prompt_toks,
                completion_tokens=total_comp_toks,
                latency_ms=latency_ms,
                fallback_triggered=fallback_triggered,
                fallback_reason=fallback_reason,
                circuit_breaker_tripped=bool(span_state.get("circuit_breaker_tripped", False)),
                breaker_kind="endpoint",
            )
            raise ModelGatewayUnavailableError(
                message=f"ModelGateway failed task '{task_name}' after {attempts} attempts: {last_error}",
                details={
                    "task": task_name,
                    "attempts": attempts,
                    "fallback_triggered": fallback_triggered,
                    "circuit_breaker_tripped": bool(span_state.get("circuit_breaker_tripped", False)),
                },
            )

    async def generate_structured(
        self,
        *,
        task_name: str,
        system_prompt: str,
        user_prompt: str,
        schema_model: Type[T],
        tier: ModelTier = ModelTier.TIER1,
        tenant_id: str = "default",
        budget: Optional[RunBudget] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        task_type: TaskType = "structured",
    ) -> GatewayResult[T]:
        started = time.perf_counter()
        active_budget = budget or RunBudget(
            max_steps=self.cfg.RUN_MAX_STEPS,
            max_tokens=self.cfg.RUN_MAX_TOKENS,
            max_wall_time_s=self.cfg.RUN_MAX_WALL_TIME_SECONDS,
        )

        plan: List[Tuple[ModelTier, bool]] = (
            [
                (ModelTier.TIER1, False),
                (ModelTier.TIER1, False),
                (ModelTier.TIER2, True),
                (ModelTier.TIER2, True),
            ]
            if tier == ModelTier.TIER1
            else [(ModelTier.TIER2, False), (ModelTier.TIER2, False)]
        )

        initial_profile = self.get_profile(tier, max_tokens=max_tokens, temperature=temperature, task_type=task_type)
        total_prompt_toks = 0
        total_comp_toks = 0
        fallback_triggered = False
        fallback_reason = ""
        last_feedback: Optional[str] = None
        last_failed_output: Optional[str] = None
        last_error: Optional[Exception] = None
        attempts = 0

        with llm_span(
            f"llm.{task_name}",
            tenant_id=tenant_id,
            tier=tier.value,
            model_id=initial_profile.model_id,
            extra={"schema_name": schema_model.__name__},
        ) as span_state:
            for current_tier, is_escalation in plan:
                profile = self.get_profile(
                    current_tier, max_tokens=max_tokens, temperature=temperature, task_type=task_type
                )
                if is_escalation and not fallback_triggered:
                    fallback_triggered = True
                    logger.warning(
                        f"Escalating task={task_name} from TIER1 -> TIER2 ({profile.model_id}) "
                        f"after repeated failures ({fallback_reason})"
                    )

                span_state["tier"] = current_tier.value
                span_state["model_id"] = profile.model_id
                span_state["fallback_triggered"] = fallback_triggered

                try:
                    active_budget.check_before_step()
                except BudgetExceededError:
                    span_state["circuit_breaker_tripped"] = True
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    record_llm_metrics(
                        tier=current_tier.value,
                        model_id=profile.model_id,
                        status="budget_exceeded",
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        circuit_breaker_tripped=True,
                        breaker_kind="run_budget",
                    )
                    raise

                attempts += 1
                messages = self._build_structured_messages(
                    system_prompt,
                    user_prompt,
                    schema_model,
                    validation_feedback=last_feedback,
                    failed_output=last_failed_output,
                )
                try:
                    raw, p_toks, c_toks = await self._call_backend_async(
                        profile, messages, schema_model
                    )
                    total_prompt_toks += p_toks
                    total_comp_toks += c_toks
                    span_state["prompt_tokens"] = total_prompt_toks
                    span_state["completion_tokens"] = total_comp_toks
                    active_budget.record_usage(p_toks, c_toks)
                except BudgetExceededError:
                    span_state["circuit_breaker_tripped"] = True
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    record_llm_metrics(
                        tier=current_tier.value,
                        model_id=profile.model_id,
                        status="budget_exceeded",
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        circuit_breaker_tripped=True,
                        breaker_kind="run_budget",
                    )
                    raise
                except RemoteLLMDisallowedError:
                    raise
                except ModelGatewayUnavailableError as exc:
                    last_error = exc
                    fallback_reason = exc.details.get("error_type", "backend_unavailable")
                    if exc.details.get("circuit_breaker_tripped"):
                        span_state["circuit_breaker_tripped"] = True
                    continue

                try:
                    parsed = self._parse_and_validate(raw, schema_model)
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    record_llm_metrics(
                        tier=current_tier.value,
                        model_id=profile.model_id,
                        status="ok",
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        fallback_reason=fallback_reason,
                    )
                    self._capture_trajectory(
                        system_prompt=messages[0]["content"],
                        user_prompt=user_prompt,
                        assistant_content=parsed.model_dump_json(),
                        task_name=task_name,
                        schema_name=schema_model.__name__,
                        tier_used=current_tier,
                        model_id=profile.model_id,
                        escalated_from_tier1=fallback_triggered,
                        tenant_id=tenant_id,
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                    )
                    return GatewayResult(
                        parsed=parsed,
                        raw_text=raw,
                        tier_used=current_tier,
                        model_id=profile.model_id,
                        prompt_tokens=total_prompt_toks,
                        completion_tokens=total_comp_toks,
                        latency_ms=latency_ms,
                        fallback_triggered=fallback_triggered,
                        attempts=attempts,
                    )
                except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                    last_error = exc
                    fallback_reason = "schema_validation_failed"
                    last_feedback = format_validation_feedback(exc)[:MAX_VALIDATION_FEEDBACK_CHARS]
                    last_failed_output = raw
                    continue

            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            record_llm_metrics(
                tier=span_state["tier"],
                model_id=span_state["model_id"],
                status="failed",
                prompt_tokens=total_prompt_toks,
                completion_tokens=total_comp_toks,
                latency_ms=latency_ms,
                fallback_triggered=fallback_triggered,
                fallback_reason=fallback_reason,
                circuit_breaker_tripped=bool(span_state.get("circuit_breaker_tripped", False)),
                breaker_kind="endpoint",
            )
            raise ModelGatewayUnavailableError(
                message=f"ModelGateway failed task '{task_name}' after {attempts} attempts: {last_error}",
                details={
                    "task": task_name,
                    "attempts": attempts,
                    "fallback_triggered": fallback_triggered,
                    "circuit_breaker_tripped": bool(span_state.get("circuit_breaker_tripped", False)),
                },
            )

    # =========================================================================
    # SINGLE-SHOT RAW COMPLETION (Sprint 7: router loop planner + raw-path SLM benchmark)
    # =========================================================================

    async def complete_messages(
        self,
        *,
        messages: List[Dict[str, str]],
        schema_model: Optional[Type[BaseModel]] = None,
        tier: ModelTier = ModelTier.TIER1,
        task_name: str = "raw_completion",
        tenant_id: str = "default",
        budget: Optional[RunBudget] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        task_type: TaskType = "structured",
    ) -> GatewayResult[str]:
        """Exactly ONE backend call with the caller's message list: no parsing, no retry, no
        tier escalation. Air-gap URL guard, circuit breaker, budget and OTel span still apply."""
        if budget is not None:
            budget.check_before_step()
        profile = self.get_profile(tier, max_tokens=max_tokens, temperature=temperature, task_type=task_type)
        started = time.perf_counter()
        with llm_span(f"llm.{task_name}", tenant_id=tenant_id, tier=tier.value, model_id=profile.model_id) as state:
            raw, prompt_toks, comp_toks = await self._call_backend_async(profile, messages, schema_model)
            state["prompt_tokens"], state["completion_tokens"] = prompt_toks, comp_toks
        if budget is not None:
            budget.record_usage(prompt_toks, comp_toks)
        return GatewayResult(
            parsed=raw, raw_text=raw, tier_used=tier, model_id=profile.model_id, prompt_tokens=prompt_toks,
            completion_tokens=comp_toks, latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )

    # =========================================================================
    # FREE-FORM TEXT GENERATION (SYNTHESIS / RAG / REPORT)
    # =========================================================================

    async def generate_text(
        self,
        *,
        task_name: str,
        system_prompt: str,
        user_prompt: str,
        tier: ModelTier = ModelTier.TIER2,
        tenant_id: str = "default",
        budget: Optional[RunBudget] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        task_type: TaskType = "structured",
    ) -> Tuple[str, Dict[str, Any]]:
        started = time.perf_counter()
        active_budget = budget or RunBudget(
            max_steps=self.cfg.RUN_MAX_STEPS,
            max_tokens=self.cfg.RUN_MAX_TOKENS,
            max_wall_time_s=self.cfg.RUN_MAX_WALL_TIME_SECONDS,
        )
        profile = self.get_profile(tier, max_tokens=max_tokens, temperature=temperature, task_type=task_type)
        messages = [
            {"role": "system", "content": system_prompt.strip()},
            {"role": "user", "content": user_prompt.strip()},
        ]

        with llm_span(
            f"llm.{task_name}",
            tenant_id=tenant_id,
            tier=tier.value,
            model_id=profile.model_id,
        ) as span_state:
            try:
                active_budget.check_before_step()
                raw, p_toks, c_toks = await self._call_backend_async(profile, messages, None)
                active_budget.record_usage(p_toks, c_toks)
            except BudgetExceededError:
                span_state["circuit_breaker_tripped"] = True
                raise
            except ModelGatewayUnavailableError as exc:
                if exc.details.get("circuit_breaker_tripped"):
                    span_state["circuit_breaker_tripped"] = True
                raise

            cleaned = strip_thinking_and_fences(raw)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            span_state["prompt_tokens"] = p_toks
            span_state["completion_tokens"] = c_toks
            record_llm_metrics(
                tier=tier.value,
                model_id=profile.model_id,
                status="ok",
                prompt_tokens=p_toks,
                completion_tokens=c_toks,
                latency_ms=latency_ms,
            )
            self._capture_trajectory(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                assistant_content=cleaned,
                task_name=task_name,
                schema_name=None,
                tier_used=tier,
                model_id=profile.model_id,
                escalated_from_tier1=False,
                tenant_id=tenant_id,
                prompt_tokens=p_toks,
                completion_tokens=c_toks,
            )
            return cleaned, {
                "tier": tier.value,
                "model_id": profile.model_id,
                "prompt_tokens": p_toks,
                "completion_tokens": c_toks,
                "latency_ms": latency_ms,
            }


_default_gateway: Optional[ModelGateway] = None


def get_model_gateway() -> ModelGateway:
    global _default_gateway
    if _default_gateway is None:
        _default_gateway = ModelGateway(settings)
    return _default_gateway


def reset_model_gateway(cfg: Optional[Settings] = None) -> ModelGateway:
    global _default_gateway
    _default_gateway = ModelGateway(cfg or settings)
    return _default_gateway
