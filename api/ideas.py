from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Literal, Optional

import redis
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from config import settings
from exceptions import AuthorizationError, ElevareException, IdeaNotFoundError, RedisError
from logger import logger
from models.idea_model import FullIdeaProfile
from security import Principal, assert_tenant_access, get_current_principal

router = APIRouter(tags=["ideas"])


def get_redis() -> redis.Redis:
    return redis.from_url(settings.REDIS_URL)


class IdeaRecord(BaseModel):
    id: int
    created_at: float
    user_id: str | None = None
    tenant_id: str | None = None
    visibility: Literal["private", "public"] = "private"
    refined_idea: Dict[str, Any]
    market_profile: Dict[str, Any]
    overall_confidence_score: float
    likes: int = 0


class PublicIdea(BaseModel):
    """Simplified opt-in public idea for the Global Idea Wall (no user PII)."""

    id: int
    title: str
    description: str
    category: str
    likes: int = 0
    created_at: str
    tags: List[str] = []
    status: str = "published"


class PublicIdeasResponse(BaseModel):
    ideas: List[PublicIdea]
    total: int
    page: int
    per_page: int


def _current_likes(r: redis.Redis, idea_id: int, fallback: int = 0) -> int:
    try:
        raw_likes = r.hget("ideas:likes", str(idea_id))
        if raw_likes is not None:
            return int(raw_likes)
    except Exception:
        pass
    return int(fallback)


@router.post("/", response_model=IdeaRecord)
def create_idea(
    profile: FullIdeaProfile,
    visibility: Literal["private", "public"] = Query(default="private"),
    principal: Principal = Depends(get_current_principal),
    r: redis.Redis = Depends(get_redis),
) -> IdeaRecord:
    """Create an idea strictly bound to the verified JWT principal's tenant and user_id."""
    try:
        new_id = int(r.incr("ideas:seq"))
        record = {
            "id": new_id,
            "created_at": time.time(),
            "user_id": str(principal.user_id),
            "tenant_id": principal.tenant_id,
            "visibility": visibility,
            "refined_idea": getattr(profile.refined_idea, "model_dump", lambda: profile.refined_idea)(),
            "market_profile": getattr(profile.market_profile, "model_dump", lambda: profile.market_profile)(),
            "overall_confidence_score": float(profile.overall_confidence_score),
            "likes": 0,
        }
        r.set(f"ideas:{new_id}", json.dumps(record))
        r.hset("ideas:likes", str(new_id), 0)
        r.lpush(f"tenant:{principal.tenant_id}:ideas:list", new_id)
        if visibility == "public":
            r.lpush("ideas:public:list", new_id)
        logger.info(
            f"Created idea {new_id} (visibility={visibility})",
            extra={"user_id": principal.user_id, "tenant_id": principal.tenant_id},
        )
        return IdeaRecord(**record)
    except ElevareException:
        raise
    except Exception as e:
        logger.error(f"Failed to save idea: {e}", exc_info=True)
        raise RedisError(message="Failed to save idea", original_error=e)


@router.get("/", response_model=List[IdeaRecord])
def list_ideas(
    limit: int = Query(default=20, ge=1, le=100),
    principal: Principal = Depends(get_current_principal),
    r: redis.Redis = Depends(get_redis),
) -> List[IdeaRecord]:
    """List ideas strictly within the authenticated principal's tenant."""
    try:
        ids = [
            int(x)
            for x in r.lrange(f"tenant:{principal.tenant_id}:ideas:list", 0, max(0, limit - 1))
        ]
        out: List[IdeaRecord] = []
        for i in ids:
            raw = r.get(f"ideas:{i}")
            if not raw:
                continue
            data = json.loads(raw)
            if data.get("tenant_id") != principal.tenant_id:
                continue
            data["likes"] = _current_likes(r, i, data.get("likes", 0))
            out.append(IdeaRecord(**data))
        return out
    except ElevareException:
        raise
    except Exception as e:
        logger.error(f"Failed to list ideas: {e}", exc_info=True)
        raise RedisError(message="Failed to list ideas", original_error=e)


@router.get("/public", response_model=PublicIdeasResponse)
def get_public_ideas(
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
    r: redis.Redis = Depends(get_redis),
) -> PublicIdeasResponse:
    """Return explicitly opt-in public ideas for the Global Idea Wall (no PII)."""
    try:
        start = (page - 1) * per_page
        end = start + per_page - 1

        ids = [int(x) for x in r.lrange("ideas:public:list", start, end)]
        total = int(r.llen("ideas:public:list"))

        public_ideas: List[PublicIdea] = []
        for idea_id in ids:
            raw = r.get(f"ideas:{idea_id}")
            if not raw:
                continue

            data = json.loads(raw)
            if data.get("visibility") != "public":
                continue

            refined = data.get("refined_idea", {})
            title = refined.get("idea_title", refined.get("refined_title", f"Idea #{idea_id}"))
            description = refined.get("solution_concept", refined.get("vision_statement", ""))
            category = refined.get("core_domain", refined.get("industry", "Other"))
            tags = refined.get("nlp_suggestions", refined.get("key_differentiators", []))
            if isinstance(tags, str):
                tags = [tags]

            public_ideas.append(
                PublicIdea(
                    id=idea_id,
                    title=title,
                    description=description,
                    category=category,
                    likes=_current_likes(r, idea_id, data.get("likes", 0)),
                    created_at=time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(data.get("created_at", 0))
                    ),
                    tags=tags[:5] if tags else [],
                    status="published",
                )
            )

        return PublicIdeasResponse(
            ideas=public_ideas,
            total=total,
            page=page,
            per_page=per_page,
        )
    except ElevareException:
        raise
    except Exception as e:
        logger.error(f"Failed to get public ideas: {e}", exc_info=True)
        raise RedisError(message="Failed to get public ideas", original_error=e)


@router.post("/{idea_id}/like")
def like_idea(
    idea_id: int,
    principal: Principal = Depends(get_current_principal),
    r: redis.Redis = Depends(get_redis),
) -> Dict[str, Any]:
    """Atomically increment likes via Redis HINCRBY with tenant visibility enforcement."""
    raw = r.get(f"ideas:{idea_id}")
    if not raw:
        raise IdeaNotFoundError(idea_id=idea_id)

    data = json.loads(raw)
    if data.get("visibility") != "public":
        assert_tenant_access(principal, data.get("tenant_id"))

    new_likes = int(r.hincrby("ideas:likes", str(idea_id), 1))
    logger.info(f"Idea {idea_id} liked by user={principal.user_id}. Total likes: {new_likes}")
    return {"id": idea_id, "likes": new_likes, "success": True}


@router.get("/{idea_id}", response_model=IdeaRecord)
def get_idea(
    idea_id: int,
    principal: Principal = Depends(get_current_principal),
    r: redis.Redis = Depends(get_redis),
) -> IdeaRecord:
    """Fetch an idea enforcing strict tenant isolation for private ideas."""
    raw = r.get(f"ideas:{idea_id}")
    if not raw:
        raise IdeaNotFoundError(idea_id=idea_id)

    data = json.loads(raw)
    if data.get("visibility") != "public":
        assert_tenant_access(principal, data.get("tenant_id"))

    data["likes"] = _current_likes(r, idea_id, data.get("likes", 0))
    return IdeaRecord(**data)
