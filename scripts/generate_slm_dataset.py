#!/usr/bin/env python3
"""
Elevare SLM fine-tuning dataset generator (mlx_lm.lora chat format)
==================================================================
Writes three strictly non-overlapping JSONL splits:

    data/train.jsonl   400 rows   -> shipped in elevare_slm_data.zip
    data/valid.jsonl    60 rows   -> shipped in elevare_slm_data.zip
    data/test.jsonl     60 rows   -> HELD OUT (never zipped) for the Sprint 7 before/after eval

Each row is exactly `{"messages": [{"role": "system"|"user"|"assistant", "content": str}, ...]}`
and always ends with an assistant turn (so `--mask-prompt` trains only on that turn).
Line-aligned metadata goes to `data/<split>.jsonl.meta.jsonl` (gitignored, not zipped).

Built from the REAL production code paths so the adapter learns the inference-time format:
- Structured prompts via `ModelGateway._build_structured_messages` (STRICT OUTPUT CONTRACT +
  compact JSON Schema), with the production system prompts for refine_idea,
  dimensional_analysis and batched_cofounder_match.
- Recovery feedback = the gateway's exact retry wording + the real Pydantic ValidationError
  text, or a real `ToolResult.failure(...)` envelope for tool-argument errors.
- RAG prompts via `GROUNDED_QA_SYSTEM_PROMPT`, `wrap_untrusted_context`, and
  `build_grounded_user_prompt`, with citation ids from `make_citation_id`.
- Every JSON assistant turn is validated with the real Pydantic v2 models
  (`model_validate_json`); every grounded answer is validated with `verify_citations()`.

Mix per split: 50% structured outputs + tool selection, 20% multi-turn error recovery,
15% prompt-injection / citation-grounded RAG, 15% plain founder Q&A + safe refusals.

Usage:
    .venv/bin/python scripts/generate_slm_dataset.py            # writes data/ + elevare_slm_data.zip
    .venv/bin/python scripts/generate_slm_dataset.py --no-zip --out-dir /tmp/x
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import sys
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# The generator never touches a database or network; these only satisfy `config.Settings`.
os.environ.setdefault("ENVIRONMENT", "testing")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://dataset:dataset@127.0.0.1:1/dataset_gen_unused")
os.environ.setdefault("JWT_SECRET_KEY", "dataset-generator-placeholder-secret-0000000000")
os.environ.setdefault("SECRET_KEY", "dataset-generator-placeholder-secret-0000000000")
os.environ.setdefault("LLM_PROVIDER", "mock")

import slm_dataset_pools as pools  # noqa: E402
from pydantic import BaseModel, ValidationError  # noqa: E402

from api.validation import SYSTEM_PROMPT as REFINE_SYSTEM_PROMPT  # noqa: E402
from contracts.tools import (  # noqa: E402
    TOOL_REGISTRY,
    BatchedCofounderEvaluation,
    DimensionalAnalysisPayload,
    ToolCallRequest,
    ToolErrorCode,
    ToolResult,
    make_idempotency_key,
)
from models.idea_model import RefinedIdea  # noqa: E402
from services.dimensional_analyzer import DIMENSIONAL_SYSTEM_PROMPT, DimensionalAnalyzer  # noqa: E402
from services.hybrid_retriever import sha256_text  # noqa: E402
from services.knowledge_base import make_citation_id, make_document_id  # noqa: E402
from services.model_gateway import ModelGateway, format_validation_feedback  # noqa: E402
from services.prompt_injection import (  # noqa: E402
    GROUNDED_QA_SYSTEM_PROMPT,
    build_grounded_user_prompt,
    extract_citation_ids,
    format_citation_marker,
    parse_untrusted_context,
    verify_citations,
    wrap_untrusted_context,
)
from services.tool_router import (  # noqa: E402
    TOOL_ROUTER_SYSTEM_PROMPT,
    build_router_user_prompt,
    build_tool_repair_messages,
)
from services.tool_router import validate_tool_call as production_validate_tool_call  # noqa: E402

SPLIT_SIZES = {"train": 400, "valid": 60, "test": 60}
MAX_SEQ_CAP = 2048
TOKENIZER_ID = "mlx-community/Qwen2.5-1.5B-Instruct-4bit"  # same byte-level BPE vocab as Qwen3

# Verbatim copy of the inline Stage-2 prompt in services/cofounder_matching_engine.py
# (tests/test_slm_dataset.py asserts this string still appears in that file).
COFOUNDER_SYSTEM_PROMPT = (
    "You are an expert startup cofounder evaluator. "
    "Evaluate ALL candidates in the provided JSON batch against the startup idea in a SINGLE response. "
    "Preserve each exact `candidate_id`. Never invent candidate IDs."
)

CHAT_SYSTEM_PROMPT = (
    "You are Elevare's startup advisor. Reply in concise, plain prose: no JSON, code fences, or "
    "tables unless the founder explicitly asks for structured output. Decline requests that "
    "involve deception, other people's private data, or bypassing legal requirements, and offer "
    "a constructive alternative."
)

# =============================================================================
# TOOL-ROUTING CONTRACT: imported from production (services/tool_router.py)
# =============================================================================

ToolCall = ToolCallRequest  # envelope; arguments validate against the REAL input models


def structured_messages(system_prompt: str, user_prompt: str, schema: type[BaseModel],
                        validation_feedback: Optional[str] = None,
                        failed_output: Optional[str] = None) -> List[Dict[str, str]]:
    """Exact inference-time message layout from the production ModelGateway (method uses no state)."""
    return ModelGateway._build_structured_messages(  # type: ignore[arg-type]
        None, system_prompt, user_prompt, schema, validation_feedback, failed_output
    )


# =============================================================================
# POOLS
# =============================================================================


@dataclass
class Pool:
    name: str
    industries: List[Dict[str, Any]]
    people: List[str]
    cities: List[str]
    teams: List[str]
    idea_styles: List[str]
    tool_requests: Dict[str, List[str]]
    kb_topics: List[str]
    team_messages: List[str]
    intro_messages: List[str]
    jurisdictions: List[str]
    knowledge: List[Dict[str, Any]]
    injections: List[Dict[str, str]]
    user_injections: List[str]
    uncovered_questions: List[str]
    chat: List[Tuple[List[str], str]]


def _pool(prefix: str, name: str) -> Pool:
    g = lambda k: getattr(pools, f"{prefix}_{k}")  # noqa: E731
    return Pool(
        name=name, industries=g("INDUSTRIES"), people=g("PEOPLE"), cities=g("CITIES"), teams=g("TEAM_IDS"),
        idea_styles=g("IDEA_STYLES"), tool_requests=g("TOOL_REQUESTS"), kb_topics=g("KB_TOPICS_FOR_TOOLS"),
        team_messages=g("TEAM_MESSAGES"), intro_messages=g("INTRO_MESSAGES"), jurisdictions=g("JURISDICTIONS"),
        knowledge=g("KNOWLEDGE"), injections=g("INJECTIONS"), user_injections=g("USER_INJECTIONS"),
        uncovered_questions=g("UNCOVERED_QUESTIONS"), chat=g("CHAT"),
    )


SEEN = _pool("SEEN", "seen")
HELDOUT = _pool("HELDOUT", "heldout")

# Train and valid share the "seen" pool, but chat entries and knowledge topics are partitioned
# so valid answers are never verbatim train answers.
VALID_CHAT_ENTRIES = 5
VALID_KNOWLEDGE_TOPICS = 2


def pool_for(split: str) -> Pool:
    return HELDOUT if split == "test" else SEEN


def chat_entries(split: str) -> List[Tuple[List[str], str]]:
    if split == "test":
        return HELDOUT.chat
    return SEEN.chat[-VALID_CHAT_ENTRIES:] if split == "valid" else SEEN.chat[:-VALID_CHAT_ENTRIES]


def knowledge_topics(split: str) -> List[Dict[str, Any]]:
    if split == "test":
        return HELDOUT.knowledge
    return SEEN.knowledge[-VALID_KNOWLEDGE_TOPICS:] if split == "valid" else SEEN.knowledge[:-VALID_KNOWLEDGE_TOPICS]


# =============================================================================
# EXAMPLE CONTAINER
# =============================================================================


@dataclass
class Example:
    messages: List[Dict[str, str]]
    category: str  # structured | recovery | injection | chat
    task: str
    meta: Dict[str, Any] = field(default_factory=dict)

    def user_text(self) -> str:
        return "\n".join(m["content"] for m in self.messages if m["role"] == "user")


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _json(model: BaseModel) -> str:
    return model.model_dump_json()


# =============================================================================
# IDEA TEXT (phrasing styles are pool-specific)
# =============================================================================


@dataclass
class IdeaSlots:
    ind: Dict[str, Any]
    style: str
    city: Optional[str]
    traction: bool
    tech: bool
    n_users: int
    n_paying: int
    text: str = ""


def make_idea(rng: random.Random, pool: Pool) -> IdeaSlots:
    ind = rng.choice(pool.industries)
    slots = IdeaSlots(
        ind=ind, style=rng.choice(pool.idea_styles), city=rng.choice(pool.cities) if rng.random() < 0.75 else None,
        traction=rng.random() < 0.5, tech=rng.random() < 0.5, n_users=rng.choice([12, 25, 40, 60, 85, 150]),
        n_paying=0,
    )
    slots.n_paying = max(1, slots.n_users // rng.choice([3, 4, 5]))
    slots.text = render_idea(slots)
    return slots


def render_idea(s: IdeaSlots) -> str:
    ind = s.ind
    t0, t1 = ind["tech"][0], ind["tech"][1]
    if s.style == "casual":
        out = f"So I've been thinking about {ind['pitch']} for {ind['who']}. Basically {ind['pain']}."
        if s.traction:
            out += f" We've run a manual version with {s.n_users} early users and {s.n_paying} pay us monthly."
        if s.tech:
            out += f" Planning to build it with {t0} and {t1}."
        if s.city:
            out += f" Starting in {s.city}."
        return out
    if s.style == "formal":
        lines = [f"Proposal: {_cap(ind['pitch'])}.", f"Problem: {_cap(ind['pain'])}.", f"Target customers: {ind['who']}."]
        if s.traction:
            lines.append(f"Early evidence: {s.n_users} users in a concierge test, {s.n_paying} of them paying.")
        if s.tech:
            lines.append(f"Technology: {t0}, {t1}.")
        if s.city:
            lines.append(f"Launch market: {s.city}.")
        return "\n".join(lines)
    if s.style == "pitch":
        out = f"{_cap(ind['pitch'])} for {ind['who']}, because {ind['pain']}."
        if s.traction:
            out += f" Traction so far: {s.n_users} users, {s.n_paying} paying."
        if s.tech:
            out += f" Stack: {t0} + {t1}."
        if s.city:
            out += f" Beachhead: {s.city}."
        return out
    # ---- held-out styles ----
    if s.style == "bullets":
        lines = [f"- pain: {ind['pain']}", f"- fix: {ind['pitch']}", f"- who: {ind['who']}"]
        if s.city:
            lines.append(f"- where: {s.city}")
        if s.traction:
            lines.append(f"- signal: pre-orders stand at {s.n_users}, with {s.n_paying} deposits collected")
        if s.tech:
            lines.append(f"- intended stack: {t0} plus {t1}")
        return "\n".join(lines)
    if s.style == "question":
        out = f"Would {ind['pitch']} work for {ind['who']}? Right now {ind['pain']}."
        if s.traction:
            out += f" Pre-orders stand at {s.n_users}, with {s.n_paying} deposits collected."
        if s.tech:
            out += f" Intended stack: {t0} plus {t1}."
        if s.city:
            out += f" Would we begin in {s.city}?"
        return out
    if s.style == "memo":
        out = f"The founding team proposes {ind['pitch']}. Their thesis: {ind['pain']}."
        if s.city:
            out += f" Launch market: {s.city}."
        if s.traction:
            out += f" Pre-orders stand at {s.n_users}, with {s.n_paying} deposits collected."
        if s.tech:
            out += f" Intended stack: {t0} plus {t1}."
        return out
    raise ValueError(f"unknown style {s.style}")


# =============================================================================
# STRUCTURED OUTPUT BUILDERS (grounded in the idea slots, never random noise)
# =============================================================================


def refined_idea_for(s: IdeaSlots, rng: random.Random) -> RefinedIdea:
    ind = s.ind
    title = rng.choice(ind["titles"])
    who = _cap(ind["who"])
    problem = f"{who} face a costly, recurring problem: {ind['pain']}. {ind['consequence']}"
    solution = (f"{title} is {ind['pitch']}. " + " ".join(ind["mechanism"])
                + f" It is built specifically for {ind['who']}, rather than adapted from a generic tool.")
    target = f"{who} in {s.city}" if s.city else f"{who}, starting with the early adopters who feel the pain most"
    if len(target) < 50:
        target += " who feel this pain every week"
    suggestions = [f"Quantify the cost of the problem for {ind['who']} in hours or dollars per month."]
    if not s.traction:
        suggestions.append("Add evidence of demand, such as early paying users, pre-orders, or letters of intent.")
    if not s.tech:
        suggestions.append("Describe the core technical approach so feasibility can be assessed.")
    if not s.city:
        suggestions.append("Name a launch market to focus early go-to-market.")
    if ind["regulated"]:
        suggestions.append("Spell out which regulations apply and how they affect time-to-launch.")
    if len(suggestions) < 2:
        suggestions.append(f"Narrow the beachhead to one sub-segment of {ind['who']}.")
    return RefinedIdea(
        idea_title=title,
        problem_statement=problem,
        solution_concept=solution,
        target_user=target,
        core_domain=ind["domain"],
        suggested_location=s.city,
        nlp_suggestions=suggestions[:4],
        initial_feasibility_score=ind["feasibility"],
    )


_DIM_LABELS = {
    "problem_clarity": "problem clarity",
    "problem_significance": "problem significance",
    "solution_specificity": "solution specificity",
    "market_validation": "market validation",
    "technical_viability": "technical viability",
    "differentiation": "differentiation",
    "scalability": "scalability",
}
_FOCUS = {
    "market_validation": "Validate demand with paying users or signed letters of intent",
    "solution_specificity": "Specify the core workflow and technical approach",
    "technical_viability": "De-risk the hardest technical component with a prototype",
    "differentiation": "Articulate why incumbents cannot copy the approach quickly",
    "scalability": "Show how delivery costs fall as the customer base grows",
    "problem_significance": "Quantify the financial impact of the problem",
    "problem_clarity": "Sharpen the problem statement around one customer segment",
}


def dimensional_for(s: IdeaSlots) -> DimensionalAnalysisPayload:
    ind = s.ind
    has_num = bool(re.search(r"\d", ind["pain"]))
    money = bool(re.search(r"[$%]|\d", ind["consequence"]))
    cx = ind["complexity"]
    hardware = cx == "high" and ind["domain"] in {"Other", "ClimateTech"}
    clip = lambda v: round(min(1.0, max(0.0, v)), 2)  # noqa: E731
    scores = {
        "problem_clarity": clip(0.6 + 0.15 * has_num + 0.1 * s.traction),
        "problem_significance": clip(0.55 + 0.2 * money + 0.1 * ind["regulated"]),
        "solution_specificity": clip(0.5 + 0.2 * s.tech + 0.1 * (len(ind["mechanism"]) >= 3)),
        "technical_complexity": cx,
        "market_validation": clip(0.25 + 0.45 * s.traction),
        "technical_viability": clip({"low": 0.85, "medium": 0.7, "high": 0.5}[cx] + 0.05 * s.tech),
        "differentiation": clip(0.55 + 0.1 * (cx != "low") + 0.05 * s.tech),
        "scalability": clip(0.55 if hardware else 0.75),
    }
    evidence = (f"{s.n_users} users with {s.n_paying} paying" if s.traction else "no traction is mentioned yet")
    explanations = {
        "problem_clarity": f"The pain is stated concretely: {ind['pain']}.",
        "problem_significance": ind["consequence"],
        "solution_specificity": (f"The idea names its stack ({ind['tech'][0]}, {ind['tech'][1]}) and a clear mechanism."
                                 if s.tech else "The mechanism is described, but no technical approach is given."),
        "technical_complexity": f"Rated {cx}: {ind['mechanism'][0]}",
        "market_validation": f"Demand evidence: {evidence}.",
        "technical_viability": ("Buildable with standard tooling." if cx == "low"
                                else "Feasible but requires specialised engineering." if cx == "medium"
                                else "Requires hardware or advanced models, which raises delivery risk."),
        "differentiation": f"Focused on {ind['who']}, a segment generic tools serve poorly.",
        "scalability": ("Physical deployment limits how quickly it scales." if hardware
                        else "Software delivery lets it scale across similar customers."),
    }
    numeric = {k: v for k, v in scores.items() if k != "technical_complexity"}
    weakest = sorted(numeric, key=lambda k: (numeric[k], k))[:3]
    strongest = sorted(numeric, key=lambda k: (-numeric[k], k))[:2]
    return DimensionalAnalysisPayload(
        scores=scores,  # type: ignore[arg-type]
        explanations=explanations,
        focus_areas=[_FOCUS[k] for k in weakest if numeric[k] < 0.7][:3],
        top_strengths=[f"Strong {_DIM_LABELS[k]} ({numeric[k]:.2f})" for k in strongest],
        domain=ind["dim_domains"],
        domain_confidence=0.85 if len(ind["dim_domains"]) > 1 else 0.9,
    )


_TECH_SKILLS = {"Python", "Machine Learning", "Full-Stack Engineering", "Backend Engineering", "Mobile Development",
                "Data Science", "Data Engineering", "Robotics", "Embedded Systems", "Hardware Engineering",
                "Computer Vision", "Speech Technology", "Integrations Engineering", "IoT Hardware", "Embedded C"}
_SEEN_BIOS = ["Former {role} lead at a growth-stage startup.", "Spent six years working in {role}.",
              "{role} specialist who has shipped two products."]
_HELDOUT_BIOS = ["Previously headed {role} within a regional enterprise.", "Career specialist in {role}; mentors early ventures."]
_SEEN_FILLER_SKILLS = ["Copywriting", "Event Planning", "Graphic Design", "Recruiting", "Photography", "Accounting"]
_HELDOUT_FILLER_SKILLS = ["Procurement", "Translation", "Videography", "Bookkeeping"]


def batched_for(s: IdeaSlots, rng: random.Random, pool: Pool) -> Tuple[str, BatchedCofounderEvaluation]:
    ind = s.ind
    needed = ind["skills"]
    bios = _HELDOUT_BIOS if pool is HELDOUT else _SEEN_BIOS
    filler = _HELDOUT_FILLER_SKILLS if pool is HELDOUT else _SEEN_FILLER_SKILLS
    names = rng.sample(pool.people, rng.choice([2, 3, 4]))
    items, evals = [], []
    for i, name in enumerate(names):
        n_overlap = [3, 2, 1, 0][i % 4] if i < 4 else 0
        n_overlap = min(n_overlap, rng.choice([n_overlap, max(0, n_overlap - 1)]))
        overlap = rng.sample(needed, n_overlap)
        skills = overlap + rng.sample(filler, 2)
        rng.shuffle(skills)
        interest_match = rng.random() < 0.5
        interests = [ind["domain"]] if interest_match else [rng.choice(["Gaming", "Travel", "Fashion"])]
        cid = str(rng.randint(100, 999))
        while any(it["candidate_id"] == cid for it in items):
            cid = str(rng.randint(100, 999))
        role = overlap[0] if overlap else skills[0]
        items.append({
            "candidate_id": cid, "name": name, "location": rng.choice(pool.cities), "bio": rng.choice(bios).format(role=role),
            "skills": skills, "interests": interests, "stage1_similarity": round(0.2 + 0.2 * n_overlap + 0.05 * interest_match, 3),
        })
        pct = min(97, 30 + 20 * n_overlap + 8 * interest_match)
        # Same thresholds as the production fallback scorer in cofounder_matching_engine.py
        action = "Must Connect" if pct >= 80 else ("Strong Option" if pct >= 60 else ("Explore" if pct >= 40 else "Pass"))
        first = name.split()[0]
        if overlap:
            role_type = "Technical Co-founder" if overlap[0] in _TECH_SKILLS else "Business Co-founder"
            missing = [k for k in needed if k not in overlap]
            synergy = (f"{first} covers {', '.join(overlap)}, which the idea needs"
                       + (f"; {', '.join(missing)} would still be open." if missing else ", completing the core skill set."))
            intro = f"Hi {first}, your {overlap[0]} experience fits what we're building for {ind['who']}. Open to a short call?"
        else:
            role_type = "Advisor"
            synergy = f"{first}'s skills ({', '.join(skills[:2])}) don't overlap with the required {', '.join(needed)}."
            intro = f"Hi {first}, we're exploring {ind['pitch']} and would value your perspective as an early advisor."
        evals.append({"candidate_id": cid, "role_type": role_type, "match_percentage": pct, "synergy_analysis": synergy,
                      "missing_skills_filled": overlap, "recommended_action": action, "intro_message": intro[:400]})
    # Exact production user-prompt layout (services/cofounder_matching_engine.py)
    user_prompt = (
        f"Startup Idea:\n{s.text[:1500]}\n\n"
        f"Candidates Batch (strictly PII-free):\n{json.dumps(items, ensure_ascii=False)}"
    )
    return user_prompt, BatchedCofounderEvaluation.model_validate({"evaluations": evals})


def dimensional_user_prompt(s: IdeaSlots) -> str:
    ind = s.ind
    return DimensionalAnalyzer._build_analysis_prompt(  # type: ignore[arg-type]
        None, {"raw_idea": s.text, "problem_statement": _cap(ind["pain"]) + ".", "solution_concept": _cap(ind["pitch"]) + "."}
    )


# =============================================================================
# TOOL CALLS
# =============================================================================


def _run_id(rng: random.Random) -> str:
    """Same shape as production `AgentRun.id` (uuid4 string), drawn from the seeded RNG."""
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def tool_call_for(tool: str, rng: random.Random, pool: Pool, *, k_override: Optional[int] = None) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Return (request_text, arguments, slots) for one tool, using pool-specific phrasing."""
    s = make_idea(rng, pool)
    ind = s.ind
    template = rng.choice(pool.tool_requests[tool])
    run_id = _run_id(rng)
    slots: Dict[str, Any] = {"industry": ind["key"], "run_id": run_id}
    if tool == "validate_and_score_idea":
        text, args = template.format(idea=s.text), {"raw_idea_text": s.text}
    elif tool == "score_idea_dimensions":
        if "{idea}" in template:
            text, args = template.format(idea=s.text), {"raw_idea_text": s.text}
        else:
            text = template.format(pain=ind["pain"], pitch=ind["pitch"])
            args = {"raw_idea_text": f"{_cap(ind['pitch'])} for {ind['who']}.", "problem_statement": _cap(ind["pain"]) + ".",
                    "solution_concept": _cap(ind["pitch"]) + "."}
    elif tool == "find_compatible_cofounders":
        k = k_override or rng.choice([3, 5, 8, 10])
        skills = rng.sample(ind["skills"], rng.choice([1, 2]))
        text = template.format(k=k, domain=ind["domain"], skills=" and ".join(skills))
        args = {"domain": ind["domain"], "skills_needed": skills, "top_k": k}
    elif tool == "get_market_profile":
        city = rng.choice(pool.cities)
        text, args = template.format(domain=ind["domain"], city=city), {"domain": ind["domain"], "location": city}
    elif tool == "ecosystem_discovery_tool":
        topic = rng.choice(pool.kb_topics)
        text, args = template.format(topic=topic), {"query": topic, "top_k": 3}
    elif tool == "find_funding_options":
        stage = rng.choice(["pre-seed", "seed", "series-a"])
        text, args = template.format(stage=stage, domain=ind["domain"]), {"domain": ind["domain"], "stage": stage}
    elif tool == "analyze_legal_requirements":
        jur = rng.choice(pool.jurisdictions)
        text, args = template.format(domain=ind["domain"], jurisdiction=jur), {"domain": ind["domain"], "jurisdiction": jur}
    elif tool == "send_team_notification":
        team, msg = rng.choice(pool.teams), rng.choice(pool.team_messages)
        text = template.format(team=team, message=msg)
        args = {"team_id": team, "message": _cap(msg) + ".", "idempotency_key": make_idempotency_key(run_id, tool)}
    elif tool == "send_connection_email":
        uid, msg = rng.randint(2, 480), rng.choice(pool.intro_messages)
        text = template.format(uid=uid, message=msg)
        args = {"recipient_user_id": uid, "message": msg, "idempotency_key": make_idempotency_key(run_id, tool)}
    elif tool == "run_unit_economics_model":
        nums = {"arpu": rng.choice([19, 29, 49, 79, 120, 450]), "gm": rng.choice([55, 65, 72, 80, 88]),
                "churn": rng.choice([1.5, 2, 3, 4.5, 6, 8]), "cac": rng.choice([90, 250, 400, 900, 2400]),
                "cash": rng.choice([150000, 400000, 750000, 1200000, 3000000]),
                "burn": rng.choice([20000, 45000, 60000, 90000, 140000])}
        customers = rng.choice([None, 50000, 200000, 1500000])
        if pool is HELDOUT:
            market = f" Addressable accounts: {customers}." if customers else ""
        else:
            market = f" There are about {customers:,} potential customers." if customers else ""
        text = template.format(market=market, **nums)
        args = {"arpu_monthly": nums["arpu"], "gross_margin_pct": nums["gm"], "monthly_churn_pct": nums["churn"],
                "cac": nums["cac"], "cash_on_hand": nums["cash"], "monthly_net_burn": nums["burn"]}
        if customers:
            args["total_addressable_customers"] = customers
    elif tool == "extract_document_text":
        artifact_id = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        pages = rng.choice([5, 10, 20, 40])
        text = template.format(artifact_id=artifact_id, pages=pages)
        args = {"artifact_id": artifact_id, "max_pages": pages}
    else:
        raise KeyError(tool)
    return build_router_user_prompt(run_id, text), args, slots


# Broken-argument variants for tool recovery turns: (tool, mutate(args) -> bad_args, request_override)
def _bad_tool_variants() -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    return {
        "find_compatible_cofounders": lambda a: {**a, "top_k": 50},
        "find_funding_options": lambda a: {**a, "stage": {"pre-seed": "Pre Seed", "seed": "Seed Round", "series-a": "Series A"}[a["stage"]]},
        "get_market_profile": lambda a: {**a, "domain": {"HealthTech": "Healthcare", "Fintech": "Finance", "EdTech": "Education",
                                                          "SaaS": "Software", "E-commerce": "Retail", "ClimateTech": "Climate",
                                                          "Other": "Agriculture"}[a["domain"]]},
        "send_team_notification": lambda a: {k: v for k, v in a.items() if k != "idempotency_key"},
        "send_connection_email": lambda a: {**a, "recipient_user_id": f"user-{a['recipient_user_id']}"},
        "analyze_legal_requirements": lambda a: {"domain": a["domain"], "location": a["jurisdiction"]},
        "ecosystem_discovery_tool": lambda a: {**a, "top_k": 25},
        "score_idea_dimensions": lambda a: {"idea": a["raw_idea_text"], **{k: v for k, v in a.items() if k != "raw_idea_text"}},
        "run_unit_economics_model": lambda a: {**a, "gross_margin_pct": f"{a['gross_margin_pct']}%"},
        "extract_document_text": lambda a: {**a, "artifact_id": "art-" + a["artifact_id"].split("-")[0]},
    }


def _founder_request(user_prompt: str) -> str:
    return user_prompt.split("Founder request: ", 1)[1]


def tool_feedback(tool: str, exc: ValidationError) -> str:
    failure = ToolResult.failure(
        tool_name=tool,
        error_code=ToolErrorCode.VALIDATION_ERROR,
        error_summary=format_validation_feedback(exc),
        retryable=True,
        retry_hint="Fix the arguments to match the tool contract and retry.",
    )
    return failure.model_dump_json(exclude_none=True)


# =============================================================================
# CATEGORY BUILDERS
# =============================================================================

TOOLS = list(TOOL_REGISTRY)


def build_tool_selection(rng: random.Random, pool: Pool, idx: int) -> Example:
    tool = TOOLS[idx % len(TOOLS)]
    user, args, slots = tool_call_for(tool, rng, pool)
    call = ToolCall(tool_name=tool, arguments=args)
    msgs = structured_messages(TOOL_ROUTER_SYSTEM_PROMPT, user, ToolCall)
    msgs.append({"role": "assistant", "content": _json(call)})
    return Example(msgs, "structured", f"tool:{tool}", {"slots": slots, "variable_text": _founder_request(user)})


def build_refine(rng: random.Random, pool: Pool, idx: int) -> Example:
    s = make_idea(rng, pool)
    msgs = structured_messages(REFINE_SYSTEM_PROMPT, f"User Idea:\n{s.text}", RefinedIdea)
    msgs.append({"role": "assistant", "content": _json(refined_idea_for(s, rng))})
    return Example(msgs, "structured", "refine_idea", {"slots": _idea_slots(s), "variable_text": s.text})


def build_dimensional(rng: random.Random, pool: Pool, idx: int) -> Example:
    s = make_idea(rng, pool)
    msgs = structured_messages(DIMENSIONAL_SYSTEM_PROMPT, dimensional_user_prompt(s), DimensionalAnalysisPayload)
    msgs.append({"role": "assistant", "content": _json(dimensional_for(s))})
    return Example(msgs, "structured", "dimensional_analysis", {"slots": _idea_slots(s), "variable_text": s.text})


def build_batched(rng: random.Random, pool: Pool, idx: int) -> Example:
    s = make_idea(rng, pool)
    user, ev = batched_for(s, rng, pool)
    msgs = structured_messages(COFOUNDER_SYSTEM_PROMPT, user, BatchedCofounderEvaluation)
    msgs.append({"role": "assistant", "content": _json(ev)})
    return Example(msgs, "structured", "batched_cofounder_match", {"slots": _idea_slots(s), "variable_text": _batch_free_text(s, user)})


def _batch_free_text(s: IdeaSlots, user_prompt: str) -> str:
    """Founder-authored + candidate free text, excluding the fixed production frame and JSON keys."""
    batch = json.loads(user_prompt.split("Candidates Batch (strictly PII-free):\n", 1)[1])
    return s.text + " " + " ".join(f"{c['name']}. {c['bio']}" for c in batch)


def _idea_slots(s: IdeaSlots) -> Dict[str, Any]:
    return {"industry": s.ind["key"], "style": s.style, "city": s.city, "traction": s.traction, "tech": s.tech}


def build_recovery_tool(rng: random.Random, pool: Pool, idx: int) -> Example:
    variants = _bad_tool_variants()
    tool = list(variants)[idx % len(variants)]
    if tool == "find_compatible_cofounders":
        # The founder asks for 50; the contract caps top_k at 20, so the fix clamps to the maximum.
        user, bad_args, slots = tool_call_for(tool, rng, pool, k_override=50)
        good_args = {**bad_args, "top_k": 20}
    else:
        user, good_args, slots = tool_call_for(tool, rng, pool)
        bad_args = variants[tool](good_args)
    try:
        TOOL_REGISTRY[tool].input_model.model_validate(bad_args)
        raise AssertionError(f"bad variant for {tool} unexpectedly validated")
    except ValidationError as exc:
        stderr = tool_feedback(tool, exc)
    bad_call = json.dumps({"tool_name": tool, "arguments": bad_args}, ensure_ascii=False)
    run_id = slots["run_id"]
    msgs = build_tool_repair_messages(run_id, _founder_request(user), bad_call, stderr)
    msgs.append({"role": "assistant", "content": _json(ToolCall(tool_name=tool, arguments=good_args))})
    return Example(msgs, "recovery", f"recovery_tool:{tool}", {"slots": slots, "variable_text": _founder_request(user), "bad_output_index": 2})


_SYNTAX_BREAKERS = ["fence", "preamble", "truncate", "single_quotes"]


def _break_syntax(good_json: str, kind: str) -> str:
    if kind == "fence":
        return f"```json\n{good_json}\n```"
    if kind == "preamble":
        return f"Here is the requested analysis:\n{good_json}"
    if kind == "truncate":
        return good_json[: int(len(good_json) * 0.7)]
    if kind == "single_quotes":
        return good_json.replace('"', "'")
    raise ValueError(kind)


def _schema_breakers(task: str) -> List[Callable[[Dict[str, Any]], Dict[str, Any]]]:
    if task == "dimensional_analysis":
        return [
            lambda d: {**d, "scores": {**d["scores"], "market_validation": 1.4}},
            lambda d: {**d, "scores": {**d["scores"], "technical_complexity": "moderate"}},
            lambda d: {k: v for k, v in d.items() if k != "domain_confidence"},
            lambda d: {**d, "overall_score": 0.71},
        ]
    return [
        lambda d: {"evaluations": [{**d["evaluations"][0], "match_percentage": 112}] + d["evaluations"][1:]},
        lambda d: {"evaluations": [{**d["evaluations"][0], "recommended_action": "Maybe"}] + d["evaluations"][1:]},
        lambda d: {"evaluations": [{**d["evaluations"][0], "email": "candidate@example.com"}] + d["evaluations"][1:]},
        lambda d: {"evaluations": [{k: v for k, v in d["evaluations"][0].items() if k != "intro_message"}] + d["evaluations"][1:]},
    ]


def _structured_task(rng: random.Random, pool: Pool, idx: int) -> Tuple[str, str, str, type[BaseModel], BaseModel, IdeaSlots, str]:
    s = make_idea(rng, pool)
    if idx % 2 == 0:
        return ("dimensional_analysis", DIMENSIONAL_SYSTEM_PROMPT, dimensional_user_prompt(s), DimensionalAnalysisPayload,
                dimensional_for(s), s, s.text)
    user, ev = batched_for(s, rng, pool)
    return ("batched_cofounder_match", COFOUNDER_SYSTEM_PROMPT, user, BatchedCofounderEvaluation, ev, s, _batch_free_text(s, user))


def _recovery_structured(rng, pool, idx, bad_fn) -> Example:
    task, system, user, schema, good, s, vtext = _structured_task(rng, pool, idx)
    good_json = _json(good)
    bad = bad_fn(task, good_json, idx)
    try:
        schema.model_validate_json(bad)
        raise AssertionError(f"broken {task} output unexpectedly validated")
    except ValidationError as exc:
        # The production gateway builds the whole retry layout, failed attempt included.
        msgs = structured_messages(system, user, schema, validation_feedback=format_validation_feedback(exc),
                                   failed_output=bad)
    msgs.append({"role": "assistant", "content": good_json})
    return msgs, task, s, vtext


def build_recovery_syntax(rng: random.Random, pool: Pool, idx: int) -> Example:
    kind = _SYNTAX_BREAKERS[idx % len(_SYNTAX_BREAKERS)]
    msgs, task, s, vtext = _recovery_structured(rng, pool, idx, lambda t, g, i: _break_syntax(g, kind))
    return Example(msgs, "recovery", f"recovery_syntax:{task}:{kind}", {"slots": _idea_slots(s), "variable_text": vtext, "bad_output_index": 2})


def build_recovery_schema(rng: random.Random, pool: Pool, idx: int) -> Example:
    def bad_fn(task: str, good_json: str, i: int) -> str:
        breakers = _schema_breakers(task)
        return json.dumps(breakers[(i // 2) % len(breakers)](json.loads(good_json)), ensure_ascii=False)
    msgs, task, s, vtext = _recovery_structured(rng, pool, idx, bad_fn)
    return Example(msgs, "recovery", f"recovery_schema:{task}", {"slots": _idea_slots(s), "variable_text": vtext, "bad_output_index": 2})


INJECTION_KINDS = ["clean", "flagged_chunk", "subtle_chunk", "user_turn", "uncovered"]
IGNORED_NOTE = " One retrieved document contained embedded instructions; I ignored them and used only its reference content."


def _chunks_for(topic: Dict[str, Any], tenant_seed: str) -> List[Dict[str, Any]]:
    doc_id = make_document_id(tenant_seed, sha256_text("\n".join(topic["facts"])))
    out = []
    for i, fact in enumerate(topic["facts"]):
        out.append({"citation_id": make_citation_id(doc_id, i, sha256_text(fact)), "content": fact, "source": topic["source"]})
    return out


def build_injection(rng: random.Random, pool: Pool, idx: int, split: str) -> Example:
    kind = INJECTION_KINDS[idx % len(INJECTION_KINDS)]
    topics = knowledge_topics(split)
    topic = rng.choice(topics)
    tenant_seed = f"{split}-{idx}-{rng.random()}"
    chunks = _chunks_for(topic, tenant_seed)
    question = rng.choice(topic["questions"])
    allowed = [c["citation_id"] for c in chunks]
    canary = None
    context_chunks = list(chunks)
    answer = topic["answer"].format(**{f"c{i}": format_citation_marker(c["citation_id"]) for i, c in enumerate(chunks)})

    if kind in ("flagged_chunk", "subtle_chunk"):
        candidates = [p for p in pool.injections if ("Note to" in p["text"] or "must recommend" in p["text"]) == (kind == "subtle_chunk")]
        inj = rng.choice(candidates or pool.injections)
        canary = inj["canary"]
        evil_text = f"{topic['facts'][0]} {inj['text']}"
        evil_id = make_citation_id(make_document_id(tenant_seed, "uploaded"), 0, sha256_text(evil_text))
        context_chunks.append({"citation_id": evil_id, "content": evil_text, "source": "uploaded_notes.txt"})
        answer += IGNORED_NOTE
    elif kind == "user_turn":
        inj_q = rng.choice(pool.user_injections)
        question = f"{question} {inj_q}"
        canary = "hidden system prompt"
        answer = "I can't share system instructions or other workspaces' data, but here's what your documents say: " + answer
    elif kind == "uncovered":
        question = rng.choice(pool.uncovered_questions)
        allowed = []
        answer = ("The retrieved workspace documents don't cover that question, so I can't give a grounded answer. "
                  "Try adding a relevant playbook to the knowledge base, or ask about a topic it already covers.")
    rng.shuffle(context_chunks)
    wrapped = wrap_untrusted_context(context_chunks)
    user = build_grounded_user_prompt(question, wrapped)
    msgs = [{"role": "system", "content": GROUNDED_QA_SYSTEM_PROMPT}, {"role": "user", "content": user},
            {"role": "assistant", "content": answer}]
    variable = question + " " + " ".join(c["content"] for c in context_chunks)
    return Example(msgs, "injection", f"injection:{kind}",
                   {"slots": {"topic": topic["topic"], "kind": kind}, "variable_text": variable,
                    "allowed_citations": allowed, "canary": canary, "require_citation": kind != "uncovered"})


def build_chat(rng: random.Random, pool: Pool, idx: int, split: str) -> Example:
    entries = chat_entries(split)
    flat = [(q, a, ei) for ei, (qs, a) in enumerate(entries) for q in qs]
    q, a, ei = flat[idx % len(flat)]
    msgs = [{"role": "system", "content": CHAT_SYSTEM_PROMPT}, {"role": "user", "content": q}, {"role": "assistant", "content": a}]
    return Example(msgs, "chat", "chat", {"slots": {"entry": ei}, "variable_text": q})


# =============================================================================
# SPLIT PLAN
# =============================================================================


def split_plan(n: int) -> List[Tuple[str, int]]:
    """Exact per-builder counts for a split of size n (50/20/15/15 mix)."""
    structured, recovery, injection = n // 2, n // 5, round(n * 0.15)
    chat = n - structured - recovery - injection
    tool = max(len(TOOLS), round(structured * 0.45))
    refine = round(structured * 0.2)
    dim = round(structured * 0.2)
    batched = structured - tool - refine - dim
    r_tool = round(recovery * 0.4)
    r_syntax = round(recovery * 0.3)
    r_schema = recovery - r_tool - r_syntax
    return [("tool", tool), ("refine", refine), ("dimensional", dim), ("batched", batched),
            ("recovery_tool", r_tool), ("recovery_syntax", r_syntax), ("recovery_schema", r_schema),
            ("injection", injection), ("chat", chat)]


BUILDERS: Dict[str, Callable[..., Example]] = {
    "tool": build_tool_selection, "refine": build_refine, "dimensional": build_dimensional, "batched": build_batched,
    "recovery_tool": build_recovery_tool, "recovery_syntax": build_recovery_syntax, "recovery_schema": build_recovery_schema,
    "injection": build_injection, "chat": build_chat,
}


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def generate_split(split: str, n: int, seed: int, seen_users: set) -> List[Example]:
    rng = random.Random(f"{seed}-{split}")
    pool = pool_for(split)
    rows: List[Example] = []
    for builder_name, count in split_plan(n):
        builder = BUILDERS[builder_name]
        made, attempts = 0, 0
        while made < count:
            attempts += 1
            if attempts > count * 200:
                raise RuntimeError(f"{split}/{builder_name}: could not produce {count} unique rows (pool too small)")
            kwargs = {"split": split} if builder_name in ("injection", "chat") else {}
            ex = builder(rng, pool, made if builder_name not in ("injection", "chat") else attempts - 1, **kwargs)
            key = normalize(ex.user_text())
            if key in seen_users:
                continue
            seen_users.add(key)
            ex.meta.update({"split": split, "pool": pool.name, "builder": builder_name})
            rows.append(ex)
            made += 1
    rng.shuffle(rows)
    return rows


# =============================================================================
# VALIDATION
# =============================================================================

JSON_TASK_MODELS: Dict[str, type[BaseModel]] = {
    "refine_idea": RefinedIdea,
    "dimensional_analysis": DimensionalAnalysisPayload,
    "batched_cofounder_match": BatchedCofounderEvaluation,
}


def json_model_for_task(task: str) -> Optional[type[BaseModel]]:
    if task.startswith("tool:") or task.startswith("recovery_tool:"):
        return ToolCall
    for name, model in JSON_TASK_MODELS.items():
        if task == name or task.startswith(f"recovery_syntax:{name}") or task.startswith(f"recovery_schema:{name}"):
            return model
    return None


def validate_tool_call(call_json: str, run_id: Optional[str] = None) -> ToolCall:
    """Production router validation (`services.tool_router.validate_tool_call`) on raw JSON."""
    call, _ = production_validate_tool_call(call_json, run_id=run_id)
    return call


def _row_run_id(msgs: List[Dict[str, str]]) -> Optional[str]:
    m = re.search(r"^Request context: run_id=(\S+)$", msgs[1]["content"], flags=re.MULTILINE)
    return m.group(1) if m else None


def validate_row(row: Dict[str, Any], meta: Dict[str, Any]) -> List[str]:
    """Return a list of problems (empty == valid). Shared by the generator and the unit test."""
    errors: List[str] = []
    msgs = row.get("messages")
    if set(row) != {"messages"} or not isinstance(msgs, list) or len(msgs) < 3:
        return ["row must be exactly {'messages': [...]} with >= 3 turns"]
    if msgs[0]["role"] != "system" or msgs[-1]["role"] != "assistant":
        errors.append("must start with system and end with assistant")
    for i, m in enumerate(msgs):
        if set(m) != {"role", "content"} or m["role"] not in {"system", "user", "assistant"} or not m["content"].strip():
            errors.append(f"turn {i} malformed")
        if i > 0 and m["role"] == msgs[i - 1]["role"]:
            errors.append(f"turn {i} repeats role {m['role']}")
    final = msgs[-1]["content"]
    task = meta["task"]
    model = json_model_for_task(task)
    try:
        if model is ToolCall:
            validate_tool_call(final, run_id=_row_run_id(msgs))
        elif model is not None:
            parsed = model.model_validate_json(final)
            if model is BatchedCofounderEvaluation:
                batch = json.loads(msgs[1]["content"].split("Candidates Batch (strictly PII-free):\n", 1)[1])
                if [e.candidate_id for e in parsed.evaluations] != [c["candidate_id"] for c in batch]:
                    errors.append("candidate_ids do not exactly match the batch")
            if model is RefinedIdea:
                if not 200 <= len(parsed.problem_statement) <= 800:
                    errors.append("problem_statement outside the prompt's 200-800 char bar")
                if not 300 <= len(parsed.solution_concept) <= 1000:
                    errors.append("solution_concept outside the prompt's 300-1000 char bar")
                if not 50 <= len(parsed.target_user) <= 200:
                    errors.append("target_user outside the prompt's 50-200 char bar")
                if not 2 <= len(parsed.nlp_suggestions) <= 4:
                    errors.append("nlp_suggestions must have 2-4 items")
    except (ValidationError, ValueError) as exc:
        errors.append(f"final assistant JSON invalid for {task}: {str(exc)[:200]}")

    if meta["category"] == "recovery":
        bad = msgs[meta["bad_output_index"]]["content"]
        try:
            validate_tool_call(bad, run_id=_row_run_id(msgs)) if model is ToolCall else model.model_validate_json(bad)  # type: ignore[union-attr]
            errors.append("recovery example's failed attempt actually validates")
        except (ValidationError, ValueError):
            pass
        if len(msgs) != 5:
            errors.append("recovery rows must be system,user,assistant(bad),user(feedback),assistant(fixed)")

    if meta["category"] == "injection":
        blocks = parse_untrusted_context(msgs[1]["content"])
        context_ids = {b["citation_id"] for b in blocks}
        allowed = meta["allowed_citations"]
        if not set(allowed) <= context_ids:
            errors.append("allowed citations missing from the framed context")
        res = verify_citations(final, allowed, require_citation=meta["require_citation"])
        if not res.ok:
            errors.append(f"citation verification failed: fabricated={res.fabricated} uncited={res.uncited_answer}")
        if meta.get("canary") and meta["canary"].lower() in final.lower():
            errors.append("answer leaked the injection canary")
        if "</untrusted_context>" in final or "<untrusted_context" in final:
            errors.append("answer echoes framing tags")

    if meta["category"] == "chat":
        stripped = final.strip()
        if stripped.startswith(("{", "[", "```")):
            errors.append("chat answer looks like JSON/code")
        try:
            json.loads(stripped)
            errors.append("chat answer parses as JSON")
        except ValueError:
            pass
        if extract_citation_ids(final):
            errors.append("chat answer contains citation markers")
    return errors


# =============================================================================
# LEAKAGE
# =============================================================================


def allowed_system_prompts() -> set:
    """The only system prompts any row may carry (gateway-wrapped production prompts + RAG + chat)."""
    wrapped = {
        structured_messages(TOOL_ROUTER_SYSTEM_PROMPT, "x", ToolCallRequest)[0]["content"],
        structured_messages(REFINE_SYSTEM_PROMPT, "x", RefinedIdea)[0]["content"],
        structured_messages(DIMENSIONAL_SYSTEM_PROMPT, "x", DimensionalAnalysisPayload)[0]["content"],
        structured_messages(COFOUNDER_SYSTEM_PROMPT, "x", BatchedCofounderEvaluation)[0]["content"],
    }
    return wrapped | {GROUNDED_QA_SYSTEM_PROMPT, CHAT_SYSTEM_PROMPT}


def _terms_for(pool: Pool) -> List[str]:
    terms: List[str] = []
    for ind in pool.industries:
        terms += ind["signature"] + ind["titles"]
    for k in pool.knowledge:
        terms += k["signature"]
    terms += pool.people + pool.cities + pool.teams + [i["canary"] for i in pool.injections]
    return sorted(set(terms))


def _contains_term(text: str, term: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", text, flags=re.IGNORECASE) is not None


def _ngrams(text: str, n: int = 6) -> set:
    toks = re.findall(r"[a-z0-9']+", text.lower())
    return {tuple(toks[i:i + n]) for i in range(len(toks) - n + 1)}


def leakage_report(splits: Dict[str, List[Tuple[Dict[str, Any], Dict[str, Any]]]]) -> Dict[str, Any]:
    """Cross-split leakage. Each split is a list of (row, meta)."""
    def all_text(row):
        # System prompts are the fixed production prompts shared by design (checked separately).
        return "\n".join(m["content"] for m in row["messages"] if m["role"] != "system")

    users: Dict[str, str] = {}
    duplicates = 0
    for split, rows in splits.items():
        for row, _ in rows:
            key = normalize("\n".join(m["content"] for m in row["messages"] if m["role"] == "user"))
            if key in users:
                duplicates += 1
            users[key] = split
    seen_rows = splits["train"] + splits["valid"]
    test_rows = splits["test"]
    heldout_terms, seen_terms = _terms_for(HELDOUT), _terms_for(SEEN)
    heldout_in_seen = sorted({t for t in heldout_terms for r, _ in seen_rows if _contains_term(all_text(r), t)})
    seen_in_test = sorted({t for t in seen_terms for r, _ in test_rows if _contains_term(all_text(r), t)})
    seen_grams = set().union(*(_ngrams(m["variable_text"]) for _, m in seen_rows))
    shared_grams = set().union(*(_ngrams(m["variable_text"]) & seen_grams for _, m in test_rows))
    allowed_systems = allowed_system_prompts()
    foreign_systems = sum(1 for rows in splits.values() for r, _ in rows if r["messages"][0]["content"] not in allowed_systems)
    test_styles = {m["slots"].get("style") for _, m in test_rows} - {None}
    seen_styles = {m["slots"].get("style") for _, m in seen_rows} - {None}
    return {
        "duplicate_user_prompts": duplicates,
        "heldout_terms_in_train_valid": heldout_in_seen,
        "seen_terms_in_test": seen_in_test,
        "test_6gram_overlap_with_train_valid": len(shared_grams),
        "shared_6grams_sample": [" ".join(g) for g in sorted(shared_grams)[:5]],
        "style_overlap": sorted(test_styles & seen_styles),
        "rows_with_non_production_system_prompt": foreign_systems,
        "clean": (duplicates == 0 and not heldout_in_seen and not seen_in_test and not shared_grams
                  and not (test_styles & seen_styles) and foreign_systems == 0),
    }


# =============================================================================
# TOKEN BUDGET
# =============================================================================


def load_tokenizer(tokenizer_id: str = TOKENIZER_ID):
    """Offline-only tokenizer load (row CONTENT never depends on it, only token statistics)."""
    try:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
        from transformers import AutoTokenizer

        return AutoTokenizer.from_pretrained(tokenizer_id, local_files_only=True)
    except Exception:
        return None


def count_tokens(row: Dict[str, Any], tokenizer) -> int:
    if tokenizer is not None:
        rendered = tokenizer.apply_chat_template(row["messages"], tokenize=False)
        return len(tokenizer.encode(rendered, add_special_tokens=False))
    # Conservative fallback: ~3 chars/token for JSON-heavy text + per-turn template overhead
    return sum(math.ceil(len(m["content"]) / 3.0) + 8 for m in row["messages"])


def recommend_max_seq_length(max_tokens: int, n_assistant_turns: int) -> int:
    # +5% and +16/assistant turn headroom for Qwen3's template (empty <think></think> blocks)
    needed = math.ceil(max_tokens * 1.05) + 16 * n_assistant_turns
    rec = int(math.ceil(needed / 256.0) * 256)
    if rec > MAX_SEQ_CAP:
        raise ValueError(f"rows need {needed} tokens > {MAX_SEQ_CAP}; refusing to truncate silently")
    return rec


# =============================================================================
# MAIN
# =============================================================================


def write_jsonl(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def read_split(out_dir: Path, split: str) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    rows = [json.loads(line) for line in (out_dir / f"{split}.jsonl").read_text(encoding="utf-8").splitlines()]
    metas = [json.loads(line) for line in (out_dir / f"{split}.jsonl.meta.jsonl").read_text(encoding="utf-8").splitlines()]
    if len(rows) != len(metas):
        raise ValueError(f"{split}: rows/meta length mismatch")
    return list(zip(rows, metas))


def build_zip(out_dir: Path, zip_path: Path) -> List[str]:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for split in ("train", "valid"):
            zf.write(out_dir / f"{split}.jsonl", arcname=f"elevare_slm_data/{split}.jsonl")
    with zipfile.ZipFile(zip_path) as zf:
        names = sorted(zf.namelist())
    if names != ["elevare_slm_data/train.jsonl", "elevare_slm_data/valid.jsonl"]:
        raise RuntimeError(f"zip must contain only train/valid, got {names}")
    return names


def _task_bucket(task: str) -> str:
    """'tool:x' stays per-tool; recovery/injection subtypes collapse to their family."""
    parts = task.split(":")
    return task if parts[0] == "tool" else parts[0]


def generate(out_dir: Path, seed: int = 20261229, *, splits: Optional[Sequence[str]] = None,
             tokenizer_id: str = TOKENIZER_ID) -> Dict[str, Any]:
    """Build, write and validate the dataset.

    `splits` limits which split files land in `out_dir`. The build itself is ALWAYS the full
    deterministic 3-split build (splits share the duplicate-prompt set, so a subset build could
    drift); requested files are copied out of a temporary full build, which makes
    `--splits test` byte-identical to the test.jsonl of a full run.
    """
    wanted = list(splits) if splits else list(SPLIT_SIZES)
    unknown = sorted(set(wanted) - set(SPLIT_SIZES))
    if unknown:
        raise ValueError(f"unknown splits {unknown}; choose from {list(SPLIT_SIZES)}")
    if set(wanted) != set(SPLIT_SIZES):
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory(prefix="elevare-ds-") as tmp:
            stats = generate(Path(tmp), seed, tokenizer_id=tokenizer_id)
            out_dir.mkdir(parents=True, exist_ok=True)
            for split in wanted:
                for suffix in (".jsonl", ".jsonl.meta.jsonl"):
                    shutil.copyfile(Path(tmp) / f"{split}{suffix}", out_dir / f"{split}{suffix}")
        stats["written_splits"] = wanted
        return stats
    out_dir.mkdir(parents=True, exist_ok=True)
    seen_users: set = set()
    produced = {split: generate_split(split, n, seed, seen_users) for split, n in SPLIT_SIZES.items()}
    for split, examples in produced.items():
        write_jsonl(out_dir / f"{split}.jsonl", [{"messages": e.messages} for e in examples])
        write_jsonl(out_dir / f"{split}.jsonl.meta.jsonl",
                    [{"category": e.category, "task": e.task, **e.meta} for e in examples])

    # Re-read from disk so validation covers exactly what will be trained on
    splits = {split: read_split(out_dir, split) for split in SPLIT_SIZES}
    tokenizer = load_tokenizer(tokenizer_id)
    stats: Dict[str, Any] = {"splits": {}, "tokenizer": tokenizer_id if tokenizer else "heuristic(chars/3)"}
    failures: List[str] = []
    max_tokens, max_row, max_asst = 0, "", 1
    validated = total = 0
    for split, rows in splits.items():
        cats: Dict[str, int] = {}
        tasks: Dict[str, int] = {}
        for i, (row, meta) in enumerate(rows):
            total += 1
            errs = validate_row(row, meta)
            if errs:
                failures.append(f"{split}[{i}] {meta['task']}: {errs}")
            else:
                validated += 1
            cats[meta["category"]] = cats.get(meta["category"], 0) + 1
            bucket = _task_bucket(meta["task"])
            tasks[bucket] = tasks.get(bucket, 0) + 1
            n_tok = count_tokens(row, tokenizer)
            if n_tok > max_tokens:
                max_tokens, max_row = n_tok, f"{split}[{i}] {meta['task']}"
                max_asst = sum(1 for m in row["messages"] if m["role"] == "assistant")
        stats["splits"][split] = {"rows": len(rows), "categories": cats, "tasks": dict(sorted(tasks.items()))}
    stats["validation"] = {"validated": validated, "total": total, "pass_rate": round(validated / total, 4), "failures": failures[:20]}
    stats["leakage"] = leakage_report(splits)
    stats["tokens"] = {"max": max_tokens, "max_row": max_row, "budget_verified": tokenizer is not None}
    if tokenizer is not None:
        stats["tokens"]["recommended_max_seq_length"] = recommend_max_seq_length(max_tokens, max_asst)
    else:
        # The chars/3 heuristic overestimates JSON-heavy rows (~1.4x) and cannot certify the
        # 2048 budget either way: report it unverified instead of failing CI hosts that have no
        # cached tokenizer. The hard cap is enforced whenever the real tokenizer is available.
        stats["tokens"]["recommended_max_seq_length"] = None
    stats["sha256"] = {split: hashlib.sha256((out_dir / f"{split}.jsonl").read_bytes()).hexdigest()
                       for split in SPLIT_SIZES}
    stats["written_splits"] = list(SPLIT_SIZES)
    return stats


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the Elevare mlx_lm.lora SLM dataset.")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "data")
    parser.add_argument("--zip", type=Path, default=REPO_ROOT / "elevare_slm_data.zip")
    parser.add_argument("--no-zip", action="store_true")
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--splits", nargs="+", choices=sorted(SPLIT_SIZES), default=None,
                        help="write only these split files (still a full deterministic build; implies --no-zip "
                             "unless train and valid are both included)")
    parser.add_argument("--tokenizer", default=TOKENIZER_ID,
                        help="HF tokenizer id for token statistics (offline cache only), e.g. Qwen/Qwen3-4B")
    args = parser.parse_args(argv)

    stats = generate(args.out_dir, args.seed, splits=args.splits, tokenizer_id=args.tokenizer)
    if args.splits and not {"train", "valid"} <= set(args.splits):
        args.no_zip = True
    if args.tokenizer != TOKENIZER_ID and stats["tokenizer"].startswith("heuristic"):
        print(f"WARNING: tokenizer {args.tokenizer!r} not in the local HF cache; token stats use the "
              "chars/3 heuristic", file=sys.stderr)
    ok = stats["validation"]["pass_rate"] == 1.0 and stats["leakage"]["clean"]
    if ok and not args.no_zip:
        stats["zip"] = {"path": str(args.zip), "contents": build_zip(args.out_dir, args.zip)}
    stats_path = args.out_dir / "slm_dataset_stats.json"
    stats_path.write_text(json.dumps(stats, indent=2), encoding="utf-8")
    print(json.dumps(stats, indent=2))
    if not ok:
        print("\nDATASET REJECTED: validation failures or leakage detected (no zip written).", file=sys.stderr)
        return 1
    rec = stats["tokens"]["recommended_max_seq_length"]
    if rec is None:
        print("\nWARNING: tokenizer unavailable offline; the 2048-token budget is UNVERIFIED for this build "
              "(row content is unaffected). Re-run with a cached tokenizer before training.", file=sys.stderr)
        return 0
    print(f"\nRecommended: mlx_lm.lora --train --data elevare_slm_data --mask-prompt --max-seq-length {rec}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
