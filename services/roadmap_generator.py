"""Roadmap Generator routed through zero-key ModelGateway (Tier 2)."""

from __future__ import annotations

import logging
from typing import Optional

from contracts.tools import RoadmapGenerationPayload
from exceptions import BudgetExceededError, ModelGatewayUnavailableError
from services.model_gateway import ModelGateway, ModelTier, get_model_gateway

logger = logging.getLogger(__name__)


class RoadmapGenerator:
    def __init__(self, gateway: Optional[ModelGateway] = None):
        self.gateway = gateway or get_model_gateway()

    def generate_roadmap(self, idea_context: dict, *, tenant_id: str = "default") -> dict:
        """Generates a 3-phase strategic execution roadmap via ModelGateway."""
        title = idea_context.get("idea_title", "Startup")
        domain = idea_context.get("core_domain", "General")
        solution = idea_context.get("solution_concept", "")

        system_prompt = (
            "Act as a veteran CTO and Product Manager creating a domain-specific execution roadmap. "
            "Include regulatory/compliance milestones when relevant (HIPAA for HealthTech, PCI/KYC for Fintech)."
        )
        user_prompt = f"Startup: {title} ({domain})\nSolution: {solution}\nGenerate a 3-5 phase execution roadmap."

        try:
            result = self.gateway.generate_structured_sync(
                task_name="roadmap_generator",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_model=RoadmapGenerationPayload,
                tier=ModelTier.TIER2,
                tenant_id=tenant_id,
            )
            return result.parsed.model_dump()
        except (ModelGatewayUnavailableError, BudgetExceededError) as exc:
            logger.warning(f"Roadmap generation degraded: {exc.message}")
            return {"error": "Model gateway unavailable", "degraded": True}
