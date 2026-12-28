"""
Market Profiling API (formerly api/mcp.py).

Mounted at `/api/v1/market-profile` to reserve `/mcp` exclusively for
the Model Context Protocol (MCP) Streamable HTTP server.
"""

from __future__ import annotations

import redis
from fastapi import APIRouter, Depends

from config import settings
from exceptions import ExternalServiceError, RedisError
from logger import logger
from models.idea_model import MarketViabilityProfile, RefinedIdea
from security import Principal, get_current_principal
from services.market_profiling_service import MarketProfilingService

router = APIRouter(prefix="/market-profile", tags=["Market Profiling"])


def get_redis() -> redis.Redis:
    return redis.from_url(settings.REDIS_URL)


def get_market_profiling_service(
    r: redis.Redis = Depends(get_redis),
) -> MarketProfilingService:
    return MarketProfilingService(redis_client=r)


@router.post("/profile", response_model=MarketViabilityProfile)
def get_profile(
    refined: RefinedIdea,
    _principal: Principal = Depends(get_current_principal),
    svc: MarketProfilingService = Depends(get_market_profiling_service),
) -> MarketViabilityProfile:
    try:
        return svc.get_concept_profile(refined)
    except Exception as e:
        logger.error(f"Failed to compute market profile: {e}", exc_info=True)
        raise ExternalServiceError(
            service_name="Market Profiling Service",
            message="Failed to compute market profile",
            original_error=e,
        )


@router.get("/cache-key")
def cache_key(
    domain: str,
    location: str | None = None,
    _principal: Principal = Depends(get_current_principal),
    svc: MarketProfilingService = Depends(get_market_profiling_service),
):
    try:
        key = svc._generate_cache_key(domain, location or "GLOBAL")
        return {"cache_key": key}
    except Exception as e:
        logger.error(f"Failed to generate cache key: {e}", exc_info=True)
        raise RedisError(message="Failed to generate cache key", original_error=e)


@router.get("/status")
def market_profile_status(
    _principal: Principal = Depends(get_current_principal),
    r: redis.Redis = Depends(get_redis),
):
    """Report Redis health and approximate cache size for Market Profiling keys."""
    try:
        pong = r.ping()
        # Matches MarketProfilingService.CACHE_PREFIX ("MCP:*") — fixes case-sensitivity bug
        pattern = f"{MarketProfilingService.CACHE_PREFIX}:*"
        total = 0
        sample = []
        cursor = 0
        for _ in range(5):
            cursor, keys = r.scan(cursor=cursor, match=pattern, count=200)
            total += len(keys)
            if len(sample) < 5:
                sample.extend(
                    [k.decode("utf-8") if isinstance(k, bytes) else k for k in keys[: 5 - len(sample)]]
                )
            if cursor == 0:
                break
        return {
            "reachable": bool(pong),
            "db": r.connection_pool.connection_kwargs.get("db", 0),
            "key_count": total,
            "sample_keys": sample,
        }
    except Exception as e:
        logger.exception("Market profile status error")
        return {"reachable": False, "error": str(e)}
