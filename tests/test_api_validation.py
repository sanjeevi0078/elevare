from fastapi.testclient import TestClient


def test_refine_idea_success(client: TestClient, founder_auth):
    """Test authenticated /refine-idea via zero-key local MOCK ModelGateway."""
    response = client.post(
        "/refine-idea",
        headers=founder_auth["headers"],
        json={
            "raw_idea_text": "I want to build a SaaS platform that helps developers automate API testing."
        },
    )

    assert response.status_code == 200
    data = response.json()

    assert "refined_idea" in data
    assert "market_profile" in data
    assert "overall_confidence_score" in data
    assert data["refined_idea"]["idea_title"]
    assert data["refined_idea"]["core_domain"] in {
        "Fintech",
        "HealthTech",
        "EdTech",
        "SaaS",
        "E-commerce",
        "ClimateTech",
        "Other",
    }


def test_refine_idea_too_short(client: TestClient, founder_auth):
    """Test validation for short input."""
    response = client.post(
        "/refine-idea",
        headers=founder_auth["headers"],
        json={"raw_idea_text": "Short"},
    )

    assert response.status_code == 422
