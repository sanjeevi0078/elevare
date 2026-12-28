"""
Dimensional Analysis Service (Routed through Air-Gapped ModelGateway)
Analyzes startup ideas across 8 key dimensions using strict Pydantic v2
structured outputs (`DimensionalAnalysisPayload`) with automatic Tier-1 -> Tier-2
escalation and deterministic fallback explanations.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from contracts.tools import DimensionalAnalysisPayload
from exceptions import BudgetExceededError, ModelGatewayUnavailableError
from services.model_gateway import ModelGateway, ModelTier, RunBudget, get_model_gateway

logger = logging.getLogger(__name__)

DIMENSIONAL_SYSTEM_PROMPT = """You are a Senior Venture Capital Analyst evaluating a startup idea across 8 dimensions.
Be realistic and specific. Reference concrete terms from the user's idea in explanations.
Avoid generic 0.5 scores when concrete evidence is present.
Choose 1-3 relevant domains from:
edtech, fintech, healthcare, saas, marketplace, ecommerce, social, productivity,
enterprise, consumer, deeptech, climate, biotech, crypto, gaming, media, travel, foodtech, assistivetech."""


class DimensionalAnalyzer:
    """8-dimensional startup evaluator powered by the zero-key local ModelGateway."""

    def __init__(self, gateway: Optional[ModelGateway] = None):
        self.gateway = gateway or get_model_gateway()
        self.active_model: Optional[str] = self.gateway.get_profile(ModelTier.TIER1).model_id

    def analyze_dimensions(
        self,
        idea_context: Dict[str, Any],
        *,
        tenant_id: str = "default",
        budget: Optional[RunBudget] = None,
    ) -> Dict[str, Any]:
        """Extract 8 dimensional scores via ModelGateway with deterministic fallback."""
        user_prompt = self._build_analysis_prompt(idea_context)

        try:
            gw_result = self.gateway.generate_structured_sync(
                task_name="dimensional_analysis",
                system_prompt=DIMENSIONAL_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                schema_model=DimensionalAnalysisPayload,
                tier=ModelTier.TIER1,
                tenant_id=tenant_id,
                budget=budget,
            )
            payload = gw_result.parsed
            self.active_model = gw_result.model_id

            validated = self._validate_dimensions(payload.model_dump())
            if not validated["explanations"]:
                validated["explanations"] = self._generate_explanations(
                    validated["scores"], idea_context
                )
            validated["focus_areas"] = payload.focus_areas[:3]
            validated["top_strengths"] = payload.top_strengths[:2]
            validated["active_model"] = gw_result.model_id
            validated["tier_used"] = gw_result.tier_used.value
            validated["fallback_triggered"] = gw_result.fallback_triggered
            return validated

        except (ModelGatewayUnavailableError, BudgetExceededError) as exc:
            logger.warning(f"Dimensional analysis degraded to defaults: {exc.message}")
            default_result = self._get_default_dimensions()
            default_result["explanations"] = self._generate_explanations(
                default_result["scores"], idea_context
            )
            default_result["active_model"] = None
            default_result["degraded"] = True
            default_result["errors"] = [exc.message]
            return default_result

    def _build_analysis_prompt(self, context: Dict[str, Any]) -> str:
        raw_idea = context.get("raw_idea", "")
        validation = context.get("validation_profile") or {}
        problem = context.get("problem_statement") or validation.get("problem_statement", "N/A")
        solution = context.get("solution_concept") or validation.get("solution_concept", "N/A")
        return (
            f"Startup Concept:\n{raw_idea}\n\n"
            f"Problem Statement: {problem}\n"
            f"Solution Concept: {solution}\n\n"
            "Score all 8 dimensions (0.00-1.00; technical_complexity in low/medium/high), "
            "provide specific explanations citing the idea text, list up to 3 focus_areas, "
            "2 top_strengths, and classify domain + domain_confidence."
        )

    def _validate_dimensions(self, result: Dict[str, Any]) -> Dict[str, Any]:
        scores = dict(result.get("scores") or {})
        numeric_dimensions = [
            "problem_clarity",
            "problem_significance",
            "solution_specificity",
            "market_validation",
            "technical_viability",
            "differentiation",
            "scalability",
        ]
        for key in numeric_dimensions:
            try:
                scores[key] = max(0.0, min(1.0, float(scores.get(key, 0.5))))
            except (ValueError, TypeError):
                scores[key] = 0.5

        if scores.get("technical_complexity") not in ("low", "medium", "high"):
            scores["technical_complexity"] = "medium"

        domain = result.get("domain") or ["general"]
        if not isinstance(domain, list) or not domain:
            domain = ["general"]

        try:
            confidence = max(0.0, min(1.0, float(result.get("domain_confidence", 0.5))))
        except (ValueError, TypeError):
            confidence = 0.5

        explanations = result.get("explanations") if isinstance(result.get("explanations"), dict) else {}
        return {
            "scores": scores,
            "domain": domain[:3],
            "domain_confidence": confidence,
            "explanations": explanations,
        }

    def _get_default_dimensions(self) -> Dict[str, Any]:
        return {
            "scores": {
                "problem_clarity": 0.5,
                "problem_significance": 0.5,
                "solution_specificity": 0.5,
                "technical_complexity": "medium",
                "market_validation": 0.5,
                "technical_viability": 0.5,
                "differentiation": 0.5,
                "scalability": 0.5,
            },
            "domain": ["general"],
            "domain_confidence": 0.3,
        }

    def _generate_explanations(
        self, scores: Dict[str, Any], context: Dict[str, Any]
    ) -> Dict[str, str]:
        vp = context.get("validation_profile") or {}
        problem = vp.get("problem_statement", "") or ""
        solution = vp.get("solution_concept", "") or ""
        target = vp.get("target_user", "") or ""
        explanations: Dict[str, str] = {}

        if "problem_clarity" in scores:
            s = float(scores["problem_clarity"])
            explanations["problem_clarity"] = (
                f"Clarity ({s:.2f}/1.0): {problem[:150] or 'Define who experiences the pain and when it occurs.'}"
            )
        if "problem_significance" in scores:
            s = float(scores["problem_significance"])
            explanations["problem_significance"] = (
                f"Impact ({s:.2f}/1.0): Quantify customer pain frequency and cost of inaction."
            )
        if "solution_specificity" in scores:
            s = float(scores["solution_specificity"])
            explanations["solution_specificity"] = (
                f"Specificity ({s:.2f}/1.0): {solution[:150] or 'Specify concrete product mechanism and MVP workflow.'}"
            )
        if "market_validation" in scores:
            s = float(scores["market_validation"])
            explanations["market_validation"] = (
                f"Market validation ({s:.2f}/1.0): Validate demand via 15+ structured customer discovery interviews."
            )
        if "technical_complexity" in scores:
            c = str(scores["technical_complexity"]).lower()
            explanations["technical_complexity"] = (
                f"Technical complexity ({c}): Scope MVP architecture to match founding team execution speed."
            )
        if "technical_viability" in scores:
            s = float(scores["technical_viability"])
            explanations["technical_viability"] = (
                f"Technical viability ({s:.2f}/1.0): Achievable with modern open-source infrastructure."
            )
        if "differentiation" in scores:
            s = float(scores["differentiation"])
            explanations["differentiation"] = (
                f"Differentiation ({s:.2f}/1.0): Clarify unfair advantage versus incumbent tools."
            )
        if "scalability" in scores:
            s = float(scores["scalability"])
            explanations["scalability"] = (
                f"Scalability ({s:.2f}/1.0): Target segment ({target or 'initial niche'}) expansion path."
            )
        return explanations

    def calculate_overall_score(self, scores: Dict[str, Any]) -> float:
        weights = {
            "problem_clarity": 0.15,
            "problem_significance": 0.20,
            "solution_specificity": 0.10,
            "market_validation": 0.20,
            "technical_viability": 0.10,
            "differentiation": 0.15,
            "scalability": 0.10,
        }
        total_score = 0.0
        total_weight = 0.0
        for dim, weight in weights.items():
            if dim in scores and isinstance(scores[dim], (int, float)):
                total_score += float(scores[dim]) * weight
                total_weight += weight
        return total_score / total_weight if total_weight > 0 else 0.5

    def get_score_interpretation(self, overall_score: float) -> Dict[str, Any]:
        if overall_score >= 0.8:
            return {"level": "excellent", "message": "Excellent! Strong foundation for a startup", "emoji": "🚀", "color": "green"}
        if overall_score >= 0.6:
            return {"level": "good", "message": "Good potential with some refinements needed", "emoji": "✅", "color": "blue"}
        if overall_score >= 0.4:
            return {"level": "moderate", "message": "Moderate potential - focus on key improvements", "emoji": "⚠️", "color": "yellow"}
        return {"level": "needs_work", "message": "Needs significant development before pursuing", "emoji": "⚙️", "color": "red"}
