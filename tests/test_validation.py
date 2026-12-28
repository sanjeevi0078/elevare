import json
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.validation as val_mod
from security import Principal, get_current_principal


@pytest.fixture
def test_app():
    app = FastAPI()
    app.include_router(val_mod.router)

    # Override auth dependency cleanly for isolated validation contract unit tests
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=1,
        tenant_id="test-tenant-1",
        role="founder",
        email="founder@example.com",
        name="Test Founder",
    )
    return TestClient(app)


def _make_openai_mock(response_text: str):
    class DummyChatCompletion:
        @staticmethod
        def create(*args, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=response_text))]
            )

    dummy = SimpleNamespace(ChatCompletion=DummyChatCompletion)
    dummy.error = SimpleNamespace(APIError=type("APIError", (Exception,), {}))
    return dummy


def _make_openai_raising(exc: Exception):
    class DummyChatCompletion:
        @staticmethod
        def create(*args, **kwargs):
            raise exc

    dummy = SimpleNamespace(ChatCompletion=DummyChatCompletion)
    dummy.error = SimpleNamespace(APIError=type("APIError", (Exception,), {}))
    return dummy


def _refined_idea_json():
    payload = {
        "idea_title": "Smart Grocery List",
        "problem_statement": "People forget what to buy and overspend.",
        "solution_concept": "An app that builds lists from receipts and habits.",
        "target_user": "Busy parents",
        "core_domain": "consumer-apps",
        "suggested_location": "US",
        "nlp_suggestions": ["add recipe import", "share lists with family"],
        "initial_feasibility_score": 4.0,
    }
    return json.dumps(payload)


def _market_profile_dict(score: float = 4.0):
    return {
        "idea_title": "Smart Grocery List",
        "core_domain": "Other",
        "suggested_location": "US",
        "market_viability_score": score,
        "community_engagement_score": 0.0,
        "rationale": "Mocked profile for tests",
        "viability_rationale": "Mocked profile for tests",
        "raw_trend_score": 0.8,
        "raw_competitor_count": 5,
    }


def test_happy_path(test_app, monkeypatch):
    mock_openai = _make_openai_mock(_refined_idea_json())
    monkeypatch.setitem(sys.modules, "openai", mock_openai)
    monkeypatch.setattr(val_mod.MCP_SERVICE, "get_concept_profile", lambda refined: _market_profile_dict(score=4.0))

    resp = test_app.post("/refine-idea", json={"raw_idea_text": "some idea text for testing"})
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert "refined_idea" in body
    assert "market_profile" in body
    assert "overall_confidence_score" in body
    assert float(body["overall_confidence_score"]) > 3.0


def test_mcp_failure_degradation(test_app, monkeypatch):
    mock_openai = _make_openai_mock(_refined_idea_json())
    monkeypatch.setitem(sys.modules, "openai", mock_openai)

    fallback = _market_profile_dict(score=0.0)
    fallback["viability_rationale"] = "external fetch failed: timeout"
    monkeypatch.setattr(val_mod.MCP_SERVICE, "get_concept_profile", lambda refined: fallback)

    resp = test_app.post("/refine-idea", json={"raw_idea_text": "some idea text for testing"})
    assert resp.status_code == 200, resp.text
    body = resp.json()

    feasibility = float(body["refined_idea"].get("initial_feasibility_score", 0.0))
    overall = float(body["overall_confidence_score"])

    assert abs(overall - (0.5 * feasibility)) < 1e-6
    assert "failed" in body["market_profile"]["viability_rationale"].lower()


def test_llm_failure_returns_500(test_app, monkeypatch):
    mock_openai = _make_openai_raising(Exception("simulated openai failure"))
    monkeypatch.setitem(sys.modules, "openai", mock_openai)

    resp = test_app.post("/refine-idea", json={"raw_idea_text": "some idea text for testing"})
    assert resp.status_code == 500
    assert "detail" in resp.json()
