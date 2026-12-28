"""Synthetic Profile Generator (Routed through zero-key ModelGateway)."""

from __future__ import annotations

import logging
import random
from typing import Any, Dict, List, Optional

from contracts.tools import SyntheticPersonaListPayload
from exceptions import BudgetExceededError, ModelGatewayUnavailableError
from services.model_gateway import ModelGateway, ModelTier, get_model_gateway

logger = logging.getLogger(__name__)

FALLBACK_BIOS = [
    "Former operator scaling early-stage teams; blends product intuition with revenue experimentation.",
    "Healthcare operator launching clinical workflow pilots across multi-site networks.",
    "Ex-operations lead who redesigned onboarding and improved activation by 38%.",
    "Built enterprise partnerships funnels closing initial Fortune 500 pilots.",
    "Regulatory specialist navigating HIPAA, GDPR, and SOC 2 compliance readiness.",
]


class SyntheticProfileGenerator:
    def __init__(self, max_profiles: int = 5, gateway: Optional[ModelGateway] = None):
        self.max_profiles = max_profiles
        self.gateway = gateway or get_model_gateway()

    def _fallback(self, idea_text: str, domain_hint: str) -> List[Dict[str, Any]]:
        roles_pool = [
            "Business Strategist",
            "Medical Domain Expert",
            "Operations Architect",
            "Growth & Partnerships",
        ]
        names = ["Ava Lin", "Rohan Patel", "Maya Brooks", "Elena Ruiz"]
        profiles: List[Dict[str, Any]] = []
        for i in range(min(self.max_profiles, 4)):
            role = roles_pool[i]
            name = names[i]
            match = 86 - i * 6
            profiles.append(
                {
                    "name": name,
                    "role_type": role,
                    "bio": FALLBACK_BIOS[i % len(FALLBACK_BIOS)],
                    "top_strengths": [
                        "Market Framing",
                        "Customer Discovery",
                        "Strategic Partnerships",
                        "Operational Scaling",
                    ],
                    "strategic_value": f"Augments technical depth with {role.lower()} leverage.",
                    "match_percentage": match,
                    "synergy_analysis": f"{role} persona complements technical gaps for '{domain_hint}'.",
                    "recommended_action": "Must Connect" if match >= 85 else ("Strong Option" if match >= 75 else "Explore"),
                    "intro_message": f"Hi {name.split()[0]}, exploring {domain_hint} and think our skills complement nicely!",
                    "source": "synthetic",
                }
            )
        return profiles

    def generate(
        self, idea_text: str, domain_hint: str, *, tenant_id: str = "default"
    ) -> List[Dict[str, Any]]:
        system_prompt = (
            "Generate senior non-technical cofounder persona profiles (marked source='synthetic') "
            "to complement a technical founding team."
        )
        user_prompt = (
            f"Domain Hint: {domain_hint}\n"
            f"Idea Summary: {idea_text[:1000]}\n"
            f"Generate up to {self.max_profiles} differentiated complementary personas."
        )
        try:
            res = self.gateway.generate_structured_sync(
                task_name="synthetic_profile_generator",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_model=SyntheticPersonaListPayload,
                tier=ModelTier.TIER1,
                tenant_id=tenant_id,
            )
            normalized = [p.model_dump() for p in res.parsed.profiles[: self.max_profiles]]
            return normalized or self._fallback(idea_text, domain_hint)
        except (ModelGatewayUnavailableError, BudgetExceededError) as exc:
            logger.warning(f"SyntheticProfileGenerator degraded to fallback: {exc.message}")
            return self._fallback(idea_text, domain_hint)


__all__ = ["SyntheticProfileGenerator"]
