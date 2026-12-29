"""
Integration tests for Elevare API endpoints (PostgreSQL + JWT/RBAC).
"""

from __future__ import annotations

from fastapi.testclient import TestClient


class TestCORSConfiguration:
    def test_cors_preflight_request(self, client: TestClient):
        response = client.options(
            "/refine-idea",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
        )
        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"

    def test_cors_actual_request(self, client: TestClient):
        response = client.get("/", headers={"Origin": "http://localhost:3000"})
        assert response.status_code == 200
        assert "access-control-allow-origin" in response.headers


class TestRefineIdeaEndpoint:
    def test_empty_raw_idea_text(self, client: TestClient, founder_auth):
        response = client.post(
            "/refine-idea",
            headers=founder_auth["headers"],
            json={"raw_idea_text": ""},
        )
        assert response.status_code in [400, 422]

    def test_missing_raw_idea_text(self, client: TestClient, founder_auth):
        response = client.post(
            "/refine-idea",
            headers=founder_auth["headers"],
            json={},
        )
        assert response.status_code == 422

    def test_extra_fields_rejected(self, client: TestClient, founder_auth):
        response = client.post(
            "/refine-idea",
            headers=founder_auth["headers"],
            json={
                "raw_idea_text": "A fintech app for students",
                "extra_field": "should_be_rejected",
            },
        )
        assert response.status_code == 422

    def test_valid_input_returns_full_idea_profile(self, client: TestClient, founder_auth):
        response = client.post(
            "/refine-idea",
            headers=founder_auth["headers"],
            json={
                "raw_idea_text": (
                    "Problem: Students struggle with budgeting. "
                    "Solution: A mobile app that tracks expenses and provides insights. "
                    "Target User: College students in India."
                )
            },
        )
        assert response.status_code == 200
        data = response.json()

        assert "refined_idea" in data
        assert "market_profile" in data
        assert "overall_confidence_score" in data
        assert 0.0 <= float(data["overall_confidence_score"]) <= 5.0
        assert 0.0 <= float(data["refined_idea"]["initial_feasibility_score"]) <= 5.0
        assert 0.0 <= float(data["market_profile"]["market_viability_score"]) <= 5.0


class TestValidationFlowEndpoint:
    def test_validation_flow_passes_for_admin(self, client: TestClient, admin_auth):
        response = client.get("/test-validation-flow", headers=admin_auth["headers"])
        assert response.status_code == 200
        data = response.json()
        assert "PASSED" in data["cache_test"]
        assert "PASSED" in data["api_fail_test"]


class TestMarketProfileEndpoints:
    """Test renamed Market Profiling endpoints (`/api/v1/market-profile/*`)."""

    def test_cache_key_generation(self, client: TestClient, founder_auth):
        response = client.get(
            "/api/v1/market-profile/cache-key",
            headers=founder_auth["headers"],
            params={"domain": "Fintech", "location": "London"},
        )
        assert response.status_code == 200
        assert response.json()["cache_key"] == "MCP:FINTECH:LONDON"

    def test_cache_key_without_location(self, client: TestClient, founder_auth):
        response = client.get(
            "/api/v1/market-profile/cache-key",
            headers=founder_auth["headers"],
            params={"domain": "SaaS"},
        )
        assert response.status_code == 200
        assert response.json()["cache_key"] == "MCP:SAAS:GLOBAL"

    def test_market_profile_status_counts_uppercase_keys(
        self, client: TestClient, founder_auth, mock_redis
    ):
        mock_redis.set("MCP:FINTECH:LONDON", '{"ok": true}')
        response = client.get(
            "/api/v1/market-profile/status",
            headers=founder_auth["headers"],
        )
        assert response.status_code == 200
        data = response.json()
        assert data["reachable"] is True
        assert data["key_count"] == 1
        assert "MCP:FINTECH:LONDON" in data["sample_keys"]


class TestMatchingEndpoints:
    def test_admin_create_user_minimal(self, client: TestClient, admin_auth):
        response = client.post(
            "/matching/users",
            headers=admin_auth["headers"],
            json={"name": "Test User", "email": "test.minimal@example.com"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Test User"
        assert data["email"] == "test.minimal@example.com"
        assert data["tenant_id"] == admin_auth["tenant_id"]

    def test_admin_create_user_full(self, client: TestClient, admin_auth):
        response = client.post(
            "/matching/users",
            headers=admin_auth["headers"],
            json={
                "name": "Full User",
                "email": "full.user@example.com",
                "location": "Bangalore",
                "interest": "Fintech",
                "personality": "Analytical",
                "commitment_level": 0.8,
                "skills": ["Python", "React", "Product Management"],
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["commitment_level"] == 0.8
        assert len(data["skills"]) == 3

    def test_list_users_authenticated(self, client: TestClient, founder_auth):
        response = client.get("/matching/users", headers=founder_auth["headers"])
        assert response.status_code == 200
        assert isinstance(response.json(), list)

    def test_invalid_commitment_level(self, client: TestClient, admin_auth):
        response = client.post(
            "/matching/users",
            headers=admin_auth["headers"],
            json={
                "name": "Invalid User",
                "email": "invalid@example.com",
                "commitment_level": 1.5,
            },
        )
        assert response.status_code == 422


class TestHealthCheck:
    def test_root_endpoint(self, client: TestClient):
        # Probes / API clients (no explicit HTML preference) get a JSON index.
        response = client.get("/", headers={"Accept": "application/json"})
        assert response.status_code == 200
        body = response.json()
        assert body["console"] == "/console" and body["health"] == "/health"
        assert client.get("/").headers["content-type"].startswith("application/json")  # Accept: */*

    def test_root_redirects_browsers_to_operator_console(self, client: TestClient):
        browser = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        response = client.get("/", headers={"Accept": browser}, follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "/console"
        page = client.get("/", headers={"Accept": browser})
        assert page.status_code == 200 and "Operator Console" in page.text
