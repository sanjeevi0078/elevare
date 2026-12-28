"""Async Event Scout Generator (Routed through zero-key ModelGateway)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from contracts.tools import EventListPayload
from exceptions import BudgetExceededError, ModelGatewayUnavailableError
from services.model_gateway import ModelGateway, ModelTier, get_model_gateway

logger = logging.getLogger(__name__)

FALLBACK_EVENTS = [
    {
        "title": "Global Founder Catalyst Summit",
        "date": "Upcoming Quarter",
        "location": "Virtual",
        "type": "Conference",
        "relevance": "High-density networking + investors scouting early-stage software innovation.",
    },
    {
        "title": "NextGen Innovation Hack Weekend",
        "date": "Next Month",
        "location": "Bangalore, India",
        "type": "Hackathon",
        "relevance": "Ideal for rapid prototyping and recruiting technical collaborators.",
    },
    {
        "title": "Strategic Venture Pitch Forum",
        "date": "Upcoming Quarter",
        "location": "San Francisco, CA",
        "type": "Summit",
        "relevance": "Focused investor roundtables for domain-specific ventures.",
    },
]


class AsyncEventScout:
    def __init__(self, gateway: Optional[ModelGateway] = None):
        self.gateway = gateway or get_model_gateway()

    async def generate(self, idea_text: str, *, tenant_id: str = "default") -> List[Dict[str, Any]]:
        today = datetime.now(timezone.utc).strftime("%B %d, %Y")
        system_prompt = (
            f"Act as a founder-focused Event Intelligence Engine. Today is {today}. "
            "Produce up to 5 relevant startup event recommendations (Hackathon | Conference | Summit) "
            "aligned to the founder's domain."
        )
        user_prompt = f"Startup Idea: {idea_text[:1000]}"

        try:
            res = await self.gateway.generate_structured(
                task_name="async_event_scout",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_model=EventListPayload,
                tier=ModelTier.TIER1,
                tenant_id=tenant_id,
            )
            cleaned = [
                {
                    "title": e.title,
                    "date": e.date,
                    "location": e.location,
                    "type": e.type,
                    "relevance": e.relevance,
                }
                for e in res.parsed.events[:5]
            ]
            return cleaned or FALLBACK_EVENTS
        except (ModelGatewayUnavailableError, BudgetExceededError) as exc:
            logger.warning(f"AsyncEventScout degraded to fallback events: {exc.message}")
            return FALLBACK_EVENTS


__all__ = ["AsyncEventScout"]
