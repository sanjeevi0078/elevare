"""
2-Stage Hybrid Cofounder Matching Engine (Zero N+1 LLM Loop)
============================================================

Stage 1 ($0, air-gapped, strictly tenant-scoped):
  - Fetches active candidates strictly within `tenant_id` (excluding caller).
  - Ranks candidates via `EMBEDDING_MODE`:
      * `lexical` (default): deterministic TF-IDF cosine similarity (70%) +
        Jaccard skill overlap (30%) — 0 GB model weights, zero Hugging Face calls.
      * `sentence_transformers`: dense `all-MiniLM-L6-v2` cosine + Jaccard with
        automatic fallback to `lexical` when offline.
  - Selects top-K candidates (`K <= 12`) with all email PII stripped.

Stage 2 (EXACTLY 1 batched structured LLM call):
  - Sends all Stage-1 top-K candidates in a single constrained-JSON batch call to
    `ModelGateway` (`ModelTier.TIER1`, auto-escalating to `TIER2` on failure).
  - Gracefully degrades to deterministic Stage-1 heuristic scores if the backend
    is unavailable or a budget circuit breaker trips (never crashes with 500).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from sqlalchemy import select
from sqlalchemy.orm import Session

from config import Environment, settings
from contracts.tools import BatchedCofounderEvaluation
from exceptions import BudgetExceededError, ModelGatewayUnavailableError
from models.user_models import User
from services.model_gateway import ModelGateway, ModelTier, RunBudget, get_model_gateway

logger = logging.getLogger(__name__)

MAX_STAGE2_BATCH_SIZE = 12


# --- DATA MODELS ---

class AIMatchResult(BaseModel):
    """AI-analyzed match result with explainability (email PII stripped)."""

    id: str
    name: str
    role_type: str = "Co-founder"
    match_percentage: int
    synergy_analysis: str
    missing_skills_filled: List[str]
    recommended_action: str
    intro_message: str
    location: Optional[str] = None
    bio: Optional[str] = None
    skills: List[str] = Field(default_factory=list)
    interests: List[str] = Field(default_factory=list)

    username: Optional[str] = None
    linkedin_url: Optional[str] = None
    github_username: Optional[str] = None
    avatar_url: Optional[str] = None
    profile_url: Optional[str] = None
    source: str = "local"


class FounderProfile(BaseModel):
    """Represents a potential co-founder profile from any source."""

    id: str = Field(..., description="Unique identifier (e.g., github_username)")
    name: Optional[str] = None
    source: str = Field(..., description="Origin of the data (e.g., 'github', 'local')")
    profile_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    github_username: Optional[str] = None
    avatar_url: Optional[str] = None
    skills: List[str] = Field(default_factory=list)
    interests: List[str] = Field(default_factory=list)
    bio: Optional[str] = None
    location: Optional[str] = None
    activity_score: float = 0.0
    raw_data: Dict[str, Any] = Field(default_factory=dict)


class IdeaRequirements(BaseModel):
    """Structured requirements extracted from a user's startup idea."""

    domain: str
    required_skills: List[str]
    tech_stack: List[str]
    project_stage: str = "early"
    text_for_embedding: str


class MatchResult(BaseModel):
    """A single ranked co-founder match."""

    profile: FounderProfile
    match_score: float = Field(..., description="Similarity score (0.0 to 1.0)")
    domain_fit: bool = False
    why_matched: str
    intro_message: str


# --- STAGE 1: DETERMINISTIC AIR-GAPPED PRE-FILTER ---


def parse_user_idea(idea_text: str) -> IdeaRequirements:
    """Deterministic keyword & domain extractor for Stage-1 pre-filtering."""
    text_lower = (idea_text or "").lower()
    common_skills = [
        "python", "javascript", "typescript", "react", "node.js", "fastapi", "aws",
        "docker", "kubernetes", "ai", "ml", "pytorch", "marketing", "sales",
        "ui/ux", "fintech", "healthcare", "security", "compliance", "sql", "go", "rust",
    ]
    skills = [skill for skill in common_skills if skill in text_lower]

    domain = "Other"
    for d in ["fintech", "healthtech", "edtech", "saas", "e-commerce", "climatetech"]:
        if d in text_lower:
            domain = d.title()
            break

    return IdeaRequirements(
        domain=domain,
        required_skills=list(dict.fromkeys(skills)),
        tech_stack=list(dict.fromkeys(skills)),
        text_for_embedding=f"Idea for a {domain} startup. Skills: {', '.join(skills)}. {idea_text}",
    )


def _candidate_text(candidate: Dict[str, Any]) -> str:
    parts = [
        candidate.get("bio") or "",
        " ".join(candidate.get("skills") or []),
        " ".join(candidate.get("interests") or []),
        candidate.get("location") or "",
    ]
    return " ".join(p.strip() for p in parts if p and p.strip())


def _stage1_lexical_scores(
    idea_text: str, candidates: List[Dict[str, Any]]
) -> List[float]:
    """True 0-GB deterministic TF-IDF cosine (70%) + Jaccard skill overlap (30%)."""
    if not candidates:
        return []

    req = parse_user_idea(idea_text)
    req_skills = {s.lower() for s in req.required_skills}
    corpus = [idea_text] + [_candidate_text(c) for c in candidates]

    # TF-IDF cosine similarity (0 GB, zero network calls)
    try:
        vectorizer = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), max_features=2048)
        matrix = vectorizer.fit_transform(corpus)
        cos_scores = cosine_similarity(matrix[0:1], matrix[1:]).flatten()
    except ValueError:
        # Happens if corpus has only stop words / empty tokens
        cos_scores = [0.0] * len(candidates)

    scores: List[float] = []
    for idx, cand in enumerate(candidates):
        sem = float(max(0.0, min(1.0, cos_scores[idx])))
        cand_skills = {s.lower().strip() for s in cand.get("skills") or [] if s}
        if req_skills and cand_skills:
            jaccard = len(req_skills & cand_skills) / max(1, len(req_skills | cand_skills))
        else:
            jaccard = 0.0
        domain_bonus = (
            0.1
            if req.domain.lower() != "other"
            and req.domain.lower() in _candidate_text(cand).lower()
            else 0.0
        )
        combined = min(1.0, round(0.7 * sem + 0.3 * jaccard + domain_bonus, 4))
        scores.append(combined)
    return scores


def _stage1_prefilter(
    idea_text: str,
    candidates: List[Dict[str, Any]],
    *,
    top_k: int,
    embedding_mode: Optional[str] = None,
) -> List[Tuple[Dict[str, Any], float]]:
    """Rank candidates via Stage 1 air-gapped filter and slice top-K (capped <= 12)."""
    if not candidates:
        return []

    mode = embedding_mode or settings.EMBEDDING_MODE
    scores: Optional[List[float]] = None

    if mode == "sentence_transformers":
        try:
            from services.matching_service import get_embedding_model

            model = get_embedding_model()
            idea_vec = model.encode(idea_text, convert_to_numpy=True).reshape(1, -1)
            cand_texts = [_candidate_text(c) or "founder" for c in candidates]
            cand_vecs = model.encode(cand_texts, convert_to_numpy=True)
            raw_cos = cosine_similarity(idea_vec, cand_vecs).flatten()
            req_skills = {s.lower() for s in parse_user_idea(idea_text).required_skills}
            scores = []
            for idx, cand in enumerate(candidates):
                sem = float(max(0.0, min(1.0, (raw_cos[idx] + 1.0) / 2.0)))
                cand_skills = {s.lower() for s in cand.get("skills") or [] if s}
                jaccard = (
                    len(req_skills & cand_skills) / max(1, len(req_skills | cand_skills))
                    if (req_skills and cand_skills)
                    else 0.0
                )
                scores.append(round(0.7 * sem + 0.3 * jaccard, 4))
        except Exception as exc:
            logger.warning(
                f"sentence_transformers unavailable ({exc}); falling back to 0-GB lexical TF-IDF Stage 1"
            )

    if scores is None:
        scores = _stage1_lexical_scores(idea_text, candidates)

    paired = list(zip(candidates, scores))
    paired.sort(key=lambda pair: pair[1], reverse=True)
    capped_k = min(max(1, top_k), MAX_STAGE2_BATCH_SIZE)
    return paired[:capped_k]


def _local_heuristic_match(
    idea_text: str, candidate_profile: Dict[str, Any], stage1_score: Optional[float] = None
) -> AIMatchResult:
    """Deterministic fallback matcher used when ModelGateway is unavailable or budget trips."""
    req = parse_user_idea(idea_text)
    req_skills = {s.lower() for s in req.required_skills}
    candidate_skills = [s for s in candidate_profile.get("skills") or [] if s]
    cand_skill_set = {s.lower() for s in candidate_skills}

    if stage1_score is not None:
        pct = max(25, min(95, int(round(stage1_score * 100))))
    else:
        overlap = len(req_skills & cand_skill_set) / max(1, len(req_skills | cand_skill_set)) if req_skills else 0.3
        pct = max(25, min(95, int(round(overlap * 100))))

    inter = sorted(req_skills & cand_skill_set)
    if inter:
        synergy = f"Brings {len(inter)} matching skill(s) ({', '.join(inter[:4])}) aligned with this {req.domain} build."
    else:
        synergy = f"Complementary background for this {req.domain} startup based on profile relevance."

    action = "Must Connect" if pct >= 80 else ("Strong Option" if pct >= 60 else ("Explore" if pct >= 40 else "Pass"))
    name = candidate_profile.get("name") or "Candidate"
    preview = ", ".join(candidate_skills[:3]) or "product & engineering"

    return AIMatchResult(
        id=str(candidate_profile.get("id", "unknown")),
        name=name,
        role_type="Co-founder",
        match_percentage=pct,
        synergy_analysis=synergy,
        missing_skills_filled=candidate_skills[:4],
        recommended_action=action,
        intro_message=f"Hi {name.split()[0]}, your background in {preview} aligns with our {req.domain} concept — open to a quick chat?",
        location=candidate_profile.get("location"),
        bio=candidate_profile.get("bio"),
        skills=candidate_skills,
        interests=candidate_profile.get("interests") or [],
        username=candidate_profile.get("username"),
        linkedin_url=candidate_profile.get("linkedin_url"),
        github_username=candidate_profile.get("github_username"),
        avatar_url=candidate_profile.get("avatar_url"),
        profile_url=candidate_profile.get("profile_url"),
        source=candidate_profile.get("source", "local"),
    )


# --- STAGE 2: SINGLE BATCHED STRUCTURED SCORING CALL ---


def get_smart_matches(
    idea_text: str,
    db: Session,
    top_k: int = 10,
    exclude_user_id: Optional[int] = None,
    tenant_id: Optional[str] = None,
    *,
    gateway: Optional[ModelGateway] = None,
    budget: Optional[RunBudget] = None,
) -> List[AIMatchResult]:
    """2-Stage Tenant-Scoped Cofounder Matching Funnel (ZERO N+1 LLM calls).

    Stage 1: Deterministic TF-IDF/embedding + Jaccard pre-filter -> top-K (<=12).
    Stage 2: ONE single batched Tier-1 structured JSON call via ModelGateway.
    """
    query = select(User).where(User.is_active.is_(True))
    if tenant_id:
        query = query.where(User.tenant_id == tenant_id)
    if exclude_user_id is not None:
        query = query.where(User.id != exclude_user_id)

    all_users = list(db.scalars(query).all())
    if not all_users:
        return []

    # Build PII-free candidate dicts (explicitly NEVER include email)
    candidates: List[Dict[str, Any]] = []
    for user in all_users:
        candidates.append(
            {
                "id": str(user.id),
                "name": user.name,
                "bio": getattr(user, "personality", None) or getattr(user, "bio", None) or "",
                "location": user.location,
                "skills": [skill.name for skill in user.skills] if user.skills else [],
                "interests": [i.strip() for i in user.interest.split(",") if i.strip()] if user.interest else [],
                "username": getattr(user, "github_username", None),
                "linkedin_url": getattr(user, "linkedin_url", None),
                "github_username": getattr(user, "github_username", None),
                "avatar_url": getattr(user, "avatar_url", None),
                "profile_url": getattr(user, "profile_url", None),
                "source": getattr(user, "source", "local"),
            }
        )

    # Stage 1: Air-gapped pre-filter (0 GB lexical TF-IDF + Jaccard by default)
    shortlisted = _stage1_prefilter(idea_text, candidates, top_k=top_k)
    if not shortlisted:
        return []

    candidate_by_id = {c["id"]: (c, s1) for c, s1 in shortlisted}

    # Build compact, PII-free batch payload for Stage 2
    batch_prompt_items = [
        {
            "candidate_id": c["id"],
            "name": c["name"],
            "location": c["location"] or "Unspecified",
            "bio": (c["bio"] or "")[:240],
            "skills": c["skills"][:8],
            "interests": c["interests"][:5],
            "stage1_similarity": s1,
        }
        for c, s1 in shortlisted
    ]

    system_prompt = (
        "You are an expert startup cofounder evaluator. "
        "Evaluate ALL candidates in the provided JSON batch against the startup idea in a SINGLE response. "
        "Preserve each exact `candidate_id`. Never invent candidate IDs."
    )
    user_prompt = (
        f"Startup Idea:\n{idea_text[:1500]}\n\n"
        f"Candidates Batch (strictly PII-free):\n{json.dumps(batch_prompt_items, ensure_ascii=False)}"
    )

    gw = gateway or get_model_gateway()
    try:
        gw_result = gw.generate_structured_sync(
            task_name="batched_cofounder_match",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_model=BatchedCofounderEvaluation,
            tier=ModelTier.TIER1,
            tenant_id=tenant_id or "default",
            budget=budget,
        )
        eval_map = {e.candidate_id: e for e in gw_result.parsed.evaluations}
        results: List[AIMatchResult] = []

        for cid, (cand, s1) in candidate_by_id.items():
            ev = eval_map.get(cid)
            if ev is None:
                results.append(_local_heuristic_match(idea_text, cand, stage1_score=s1))
                continue
            results.append(
                AIMatchResult(
                    id=cid,
                    name=cand["name"],
                    role_type=ev.role_type,
                    match_percentage=ev.match_percentage,
                    synergy_analysis=ev.synergy_analysis,
                    missing_skills_filled=ev.missing_skills_filled[:4],
                    recommended_action=ev.recommended_action,
                    intro_message=ev.intro_message,
                    location=cand.get("location"),
                    bio=cand.get("bio"),
                    skills=cand.get("skills", []),
                    interests=cand.get("interests", []),
                    username=cand.get("username"),
                    linkedin_url=cand.get("linkedin_url"),
                    github_username=cand.get("github_username"),
                    avatar_url=cand.get("avatar_url"),
                    profile_url=cand.get("profile_url"),
                    source=cand.get("source", "local"),
                )
            )

        results.sort(key=lambda r: r.match_percentage, reverse=True)
        logger.info(
            f"✅ 2-stage cofounder match complete: {len(all_users)} pool -> {len(shortlisted)} Stage-1 -> "
            f"1 batched {gw_result.tier_used.value} call ({gw_result.model_id}, {gw_result.latency_ms}ms)"
        )
        return results[:top_k]

    except (ModelGatewayUnavailableError, BudgetExceededError) as exc:
        logger.warning(f"Stage-2 batched scoring degraded to Stage-1 heuristic: {exc.message}")
        fallback = [_local_heuristic_match(idea_text, c, stage1_score=s1) for c, s1 in shortlisted]
        fallback.sort(key=lambda r: r.match_percentage, reverse=True)
        return fallback[:top_k]


# --- LEGACY COMPATIBLE HELPERS ---


def fetch_github_profiles(queries: List[str], max_per_query: int = 10) -> List[FounderProfile]:
    """Fetch developer profiles from GitHub based on search queries."""
    if not settings.FEATURE_REAL_GITHUB_API:
        if settings.ENVIRONMENT == Environment.DEVELOPMENT:
            return [
                FounderProfile(
                    id="mock_gh_user_1",
                    name="Alex Tech",
                    source="github",
                    profile_url="https://github.com/alexthedev",
                    skills=["python", "fastapi", "react"],
                    interests=["ai", "saas"],
                    bio="Building the future of AI assistants.",
                ),
                FounderProfile(
                    id="mock_gh_user_2",
                    name="Brenda Business",
                    source="github",
                    profile_url="https://github.com/brendabiz",
                    skills=["marketing", "strategy"],
                    interests=["fintech", "e-commerce"],
                    bio="Growth marketer for startups.",
                ),
            ]
        return []

    if not settings.GITHUB_API_TOKEN:
        return []

    profiles: List[FounderProfile] = []
    headers = {
        "Authorization": f"token {settings.GITHUB_API_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }
    with httpx.Client(timeout=15.0) as client:
        for q in queries:
            try:
                resp = client.get(
                    f"{settings.GITHUB_API_URL}/search/users",
                    params={"q": q, "per_page": max_per_query},
                    headers=headers,
                )
                if resp.status_code == 200:
                    for item in resp.json().get("items", []):
                        user_resp = client.get(item["url"], headers=headers)
                        if user_resp.status_code == 200:
                            ud = user_resp.json()
                            profiles.append(
                                FounderProfile(
                                    id=str(ud["id"]),
                                    name=ud.get("name") or ud["login"],
                                    source="github",
                                    profile_url=ud["html_url"],
                                    bio=ud.get("bio") or "",
                                )
                            )
            except Exception as e:
                logger.error(f"Error searching GitHub for {q}: {e}")
    return profiles


def fetch_founder_datasets() -> List[FounderProfile]:
    if settings.ENVIRONMENT != Environment.DEVELOPMENT:
        return []
    dataset_path = os.path.join(os.path.dirname(__file__), "founder_datasets", "dummy_founders.json")
    if not os.path.exists(dataset_path):
        return []
    try:
        with open(dataset_path, "r") as f:
            data = json.load(f)
        return [FounderProfile.model_validate(item) for item in data]
    except Exception as e:
        logger.error(f"Error loading founder dataset: {e}")
        return []


def merge_and_clean_profiles(profile_lists: List[List[FounderProfile]]) -> List[FounderProfile]:
    merged: Dict[str, FounderProfile] = {}
    for plist in profile_lists:
        for p in plist:
            if p.id not in merged:
                merged[p.id] = p
    return list(merged.values())
