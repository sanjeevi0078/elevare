"""Event Discovery Service (Routed through zero-key ModelGateway)."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Optional

import requests

from contracts.tools import EventListPayload
from exceptions import BudgetExceededError, ModelGatewayUnavailableError
from services.model_gateway import ModelGateway, ModelTier, get_model_gateway

logger = logging.getLogger(__name__)


class EventScout:
    def __init__(self, gateway: Optional[ModelGateway] = None):
        self.gateway = gateway or get_model_gateway()
        self.serp_api_key = os.getenv("SERP_API_KEY")

    def find_events(
        self,
        interest: str,
        location: str,
        stage: str,
        *,
        tenant_id: str = "default",
    ) -> dict:
        """Searches for startup events (optional SerpAPI) and structures via ModelGateway."""
        queries = [
            f"upcoming {interest} startup conferences {location}",
            f"{interest} startup networking events {location}",
        ]
        if stage == "early":
            queries.append(f"{interest} hackathons and workshops {location}")
        elif stage == "growth":
            queries.append(f"startup pitch competitions {interest} {location}")

        search_results = []
        if self.serp_api_key:
            for q in queries:
                try:
                    resp = requests.get(
                        "https://serpapi.com/search",
                        params={"q": q, "api_key": self.serp_api_key, "num": 5, "engine": "google"},
                        timeout=10,
                    )
                    for item in resp.json().get("organic_results", [])[:3]:
                        search_results.append(
                            {
                                "title": item.get("title", ""),
                                "link": item.get("link", ""),
                                "snippet": item.get("snippet", ""),
                            }
                        )
                except Exception as exc:
                    logger.warning(f"SerpAPI query failed for {q!r}: {exc}")
        else:
            search_results = [
                {
                    "title": f"{interest} Founders Networking — {location}",
                    "link": "https://www.meetup.com/find",
                    "snippet": f"Monthly founder networking and pitch review for {interest} builders in {location}.",
                },
                {
                    "title": "Global Startup Builders Conference",
                    "link": "https://techcrunch.com/events",
                    "snippet": "Flagship founder, product, and seed-investor conference.",
                },
            ]

        current_date = datetime.now(timezone.utc).strftime("%B %Y")
        system_prompt = (
            f"Act as a Startup Event Curator. Today is {current_date}. "
            "Extract structured upcoming startup events from the supplied search results."
        )
        user_prompt = (
            f"Domain: {interest}\nLocation: {location}\nStage: {stage}\n"
            f"Raw Search Data:\n{str(search_results)[:3000]}"
        )

        try:
            gw_result = self.gateway.generate_structured_sync(
                task_name="event_scout",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_model=EventListPayload,
                tier=ModelTier.TIER1,
                tenant_id=tenant_id,
            )
            events = [
                {
                    "title": e.title,
                    "category": e.type,
                    "date": e.date,
                    "location": e.location,
                    "description": e.relevance,
                    "price": e.price or "Free",
                    "url": e.url or "https://www.meetup.com/find",
                    **({"tag": e.tag} if e.tag else {}),
                }
                for e in gw_result.parsed.events
            ]
            if events:
                return {"events": events}
        except (ModelGatewayUnavailableError, BudgetExceededError) as exc:
            logger.warning(f"EventScout degraded to fallback events: {exc.message}")

        return {
            "events": [
                {
                    "title": f"{interest} Founders Networking Night",
                    "category": "Networking",
                    "date": "Upcoming Month",
                    "location": location,
                    "description": f"Curated meetup for {interest} founders with mentor office hours.",
                    "price": "Free",
                    "url": "https://www.meetup.com/find",
                    "tag": "Featured",
                }
            ]
        }
