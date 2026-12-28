"""
Unit tests for DimensionalAnalyzer deterministic scoring, validation, and fallback behavior.
"""

from __future__ import annotations

from services.dimensional_analyzer import DimensionalAnalyzer


def test_dimensional_analyzer_validation_and_weighted_score():
    analyzer = DimensionalAnalyzer()

    raw_result = {
        "scores": {
            "problem_clarity": 0.85,
            "problem_significance": 0.80,
            "solution_specificity": 0.75,
            "technical_complexity": "medium",
            "market_validation": 0.65,
            "technical_viability": 0.90,
            "differentiation": 0.70,
            "scalability": 0.80,
        },
        "domain": ["edtech", "saas"],
        "domain_confidence": 0.88,
        "explanations": {
            "problem_clarity": "Clear pain point for college students organizing study sessions."
        },
    }

    validated = analyzer._validate_dimensions(raw_result)
    assert validated["domain"] == ["edtech", "saas"]
    assert validated["domain_confidence"] == 0.88
    assert validated["scores"]["technical_complexity"] == "medium"

    overall = analyzer.calculate_overall_score(validated["scores"])
    assert 0.70 <= overall <= 0.85

    interpretation = analyzer.get_score_interpretation(overall)
    assert interpretation["level"] in {"good", "excellent"}


def test_dimensional_analyzer_fallback_explanations():
    analyzer = DimensionalAnalyzer()
    defaults = analyzer._get_default_dimensions()
    explanations = analyzer._generate_explanations(
        defaults["scores"],
        {
            "validation_profile": {
                "problem_statement": "Students struggle to find aligned study groups.",
                "solution_concept": "Course-based schedule matcher.",
                "target_user": "College students",
            }
        },
    )
    assert len(explanations) == 8
    assert "problem_clarity" in explanations
    assert "scalability" in explanations
