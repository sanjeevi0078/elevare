"""
Market Profiling Service (formerly mcp_service.py).

Renamed from MCP (Market Concept Profiling) to eliminate naming collision
with Model Context Protocol (MCP). Also lazy-initializes Google Trends so
importing this module never opens outbound network connections.
"""

from __future__ import annotations

import json
import logging
import random
from typing import Any, Dict, Optional, Tuple

import redis
import requests

from config import settings
from models.idea_model import MarketViabilityProfile, RefinedIdea

logger = logging.getLogger(__name__)

_trends_client: Optional[Any] = None


def get_trends_client():
    """Lazily initialize Google Trends client on first external fetch."""
    global _trends_client
    if _trends_client is None:
        from pytrends.request import TrendReq

        _trends_client = TrendReq(hl="en-US", tz=360)
    return _trends_client


def get_redis_client() -> redis.Redis:
    """Get a Redis client instance."""
    return redis.from_url(settings.REDIS_URL)


class MarketProfilingService:
    """Market Concept Profiling service.

    Responsibilities:
    - Market fencing via Redis cache (deterministic cache keys `MCP:<DOMAIN>:<LOCATION>`)
    - Fetching external market signals (Google Trends + optional SerpApi)
    - Proprietary viability scoring
    """

    CACHE_PREFIX = "MCP"

    def __init__(self, redis_client: redis.Redis | None = None):
        if redis_client is None:
            self.redis = redis.from_url(settings.REDIS_URL)
        else:
            self.redis = redis_client

    def _generate_cache_key(self, domain: str, location: str) -> str:
        """Generate a deterministic cache key for market fencing."""
        domain_part = (domain or "OTHER").upper()
        location_part = (location or "GLOBAL").upper()
        return f"{self.CACHE_PREFIX}:{domain_part}:{location_part}"

    def _get_country_code(self, location: str | None) -> str:
        """Map a free-form location string to a two-letter country code for pytrends."""
        if not location:
            return ""
        location_map = {
            "india": "IN",
            "bangalore": "IN",
            "bengaluru": "IN",
            "london": "GB",
            "united kingdom": "GB",
            "uk": "GB",
            "usa": "US",
            "united states": "US",
            "seattle": "US",
            "paris": "FR",
            "france": "FR",
            "germany": "DE",
        }
        lower = location.lower()
        for key, code in location_map.items():
            if key in lower:
                return code
        return ""

    def _fetch_external_data(self, domain: str, location: str) -> Dict[str, Any]:
        """Fetch Google Trends interest and estimate competitor count."""
        keyword = (domain or "").strip() or "startup"
        geo_code = self._get_country_code(location)

        raw_trend_score: float = 0.0
        try:
            trends = get_trends_client()
            trends.build_payload(
                kw_list=[keyword],
                cat=0,
                timeframe="today 12-m",
                geo=geo_code,
                gprop="",
            )
            df = trends.interest_over_time()
            if not df.empty and keyword in df.columns:
                avg_interest = float(df[keyword].mean())
                raw_trend_score = round(max(0.0, min(1.0, avg_interest / 100.0)), 1)
            else:
                logger.info("Pytrends returned empty data for keyword=%s geo=%s", keyword, geo_code)
        except Exception:
            logger.exception("Pytrends fetch failed; defaulting trend score to 0.0")

        raw_competitor_count = 0
        if settings.SERP_API_KEY:
            try:
                params = {
                    "engine": "google",
                    "q": f"site:crunchbase.com {domain} {keyword}",
                    "api_key": settings.SERP_API_KEY,
                }
                resp = requests.get("https://serpapi.com/search", params=params, timeout=10)
                if resp.status_code == 200:
                    results = resp.json()
                    raw_competitor_count = len(results.get("organic_results", [])) * 3
            except Exception as e:
                logger.error(f"SERP API failed: {e}")

        if raw_competitor_count == 0 and settings.is_development:
            try:
                base = 60 if domain in {"Fintech", "SaaS"} else 25
                jitter = random.randint(-10, 10)
                raw_competitor_count = max(0, base + jitter)
            except Exception:
                raw_competitor_count = 0

        return {
            "raw_trend_score": raw_trend_score,
            "raw_competitor_count": raw_competitor_count,
        }

    def _calculate_viability_score(self, raw_data: Dict[str, Any]) -> Tuple[float, str]:
        """Proprietary scoring: Score = (Trend * 0.6) + (CompetitionBonus * 0.4)."""
        trend = float(raw_data.get("raw_trend_score", 0.0))
        competitors = int(raw_data.get("raw_competitor_count", 0))
        competition_bonus = max(0, 50 - competitors) / 10.0

        raw_score = (trend * 0.6) + (competition_bonus * 0.4)
        final_score = max(0.0, min(5.0, round(raw_score, 1)))

        rationale = (
            f"Trend({trend})*0.6 + CompetitionBonus({competition_bonus})*0.4 => {final_score}. "
            f"Competitors={competitors}."
        )
        return final_score, rationale

    def get_concept_profile(self, refined_idea: RefinedIdea) -> MarketViabilityProfile:
        """Produce a MarketViabilityProfile for a RefinedIdea with Redis caching."""
        domain = refined_idea.core_domain
        location = refined_idea.suggested_location or "GLOBAL"
        cache_key = self._generate_cache_key(domain, location)

        try:
            cached = self.redis.get(cache_key)
            if cached:
                try:
                    payload = json.loads(cached)
                    return MarketViabilityProfile.model_validate(payload)
                except Exception:
                    logger.warning("Cache hit but failed to deserialize profile; regenerating.")
        except Exception:
            logger.exception("Redis error during cache check")

        try:
            raw_data = self._fetch_external_data(domain, location)
        except Exception as e:
            logger.exception("Failed to fetch external data")
            return MarketViabilityProfile.model_validate(
                {
                    "idea_title": refined_idea.idea_title,
                    "core_domain": domain,
                    "suggested_location": refined_idea.suggested_location,
                    "market_viability_score": 0.0,
                    "community_engagement_score": 0.0,
                    "rationale": f"External data fetch failed: {e}",
                    "raw_trend_score": None,
                    "raw_competitor_count": None,
                }
            )

        try:
            score, rationale = self._calculate_viability_score(raw_data)
        except Exception as e:
            logger.exception("Scoring error")
            return MarketViabilityProfile.model_validate(
                {
                    "idea_title": refined_idea.idea_title,
                    "core_domain": domain,
                    "suggested_location": refined_idea.suggested_location,
                    "market_viability_score": 0.0,
                    "community_engagement_score": 0.0,
                    "rationale": f"Scoring failed: {e}",
                    "raw_trend_score": raw_data.get("raw_trend_score"),
                    "raw_competitor_count": raw_data.get("raw_competitor_count"),
                }
            )

        profile = MarketViabilityProfile.model_validate(
            {
                "idea_title": refined_idea.idea_title,
                "core_domain": domain,
                "suggested_location": refined_idea.suggested_location,
                "market_viability_score": score,
                "community_engagement_score": 0.0,
                "rationale": rationale,
                "raw_trend_score": raw_data.get("raw_trend_score"),
                "raw_competitor_count": raw_data.get("raw_competitor_count"),
            }
        )

        try:
            serialized = json.dumps(profile.model_dump())
            self.redis.set(cache_key, serialized, ex=86400)
        except Exception:
            logger.exception("Failed to write profile to Redis cache; continuing without cache.")

        return profile


__all__ = ["MarketProfilingService", "get_redis_client", "get_trends_client"]
