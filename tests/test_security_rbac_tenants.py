"""
Sprint 1 Security, RBAC, and Multi-Tenant Isolation Verification Suite
======================================================================
Proves fail-closed JWT enforcement, admin RBAC gating, anti-privilege-escalation,
zero PII email leakage, strict WebSocket authentication, and cross-tenant isolation.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

SAMPLE_FULL_IDEA_PROFILE = {
    "refined_idea": {
        "idea_title": "Tenant A Secret Fintech",
        "problem_statement": "SMBs struggle to reconcile cross-border treasury flows.",
        "solution_concept": "Automated multi-currency ledger with anomaly detection.",
        "target_user": "Series A SaaS CFOs",
        "core_domain": "Fintech",
        "suggested_location": "US",
        "nlp_suggestions": ["Narrow initial corridor to US-EU"],
        "initial_feasibility_score": 4.2,
    },
    "market_profile": {
        "idea_title": "Tenant A Secret Fintech",
        "core_domain": "Fintech",
        "suggested_location": "US",
        "market_viability_score": 4.0,
        "community_engagement_score": 0.0,
        "rationale": "Strong trend and moderate competition.",
        "raw_trend_score": 0.8,
        "raw_competitor_count": 15,
    },
    "overall_confidence_score": 4.1,
}


# =============================================================================
# 1. UNAUTHENTICATED ACCESS MUST FAIL CLOSED (401)
# =============================================================================


@pytest.mark.parametrize(
    "method,path,json_body",
    [
        ("GET", "/api/v1/auth/me", None),
        ("DELETE", "/api/v1/admin/clear?confirm=true", None),
        ("POST", "/api/v1/admin/ingest/text", {"text": "Injected text payload here", "source_name": "evil"}),
        ("GET", "/api/v1/admin/stats", None),
        ("GET", "/api/v1/admin/query?q=fundraising", None),
        ("GET", "/api/v1/admin/health", None),
        ("POST", "/api/connect/send", {"recipient_id": 1, "message": "Hello there!"}),
        ("GET", "/api/connect/history/1", None),
        ("GET", "/matching/users", None),
        ("POST", "/matching/users", {"name": "Spoof", "email": "spoof@example.com"}),
        ("POST", "/matching/find-cofounders", {"idea_text": "An AI fintech reconciliation platform"}),
        ("GET", "/ideas/", None),
        ("POST", "/ideas/", SAMPLE_FULL_IDEA_PROFILE),
        ("POST", "/roadmap/generate?idea_id=1", None),
        ("GET", "/api/v1/agent/status", None),
        ("POST", "/api/v1/agent/invoke", {"raw_idea": "A B2B fintech reconciliation platform", "stream": False}),
        ("GET", "/api/v1/agent/conversations/default", None),
        ("POST", "/api/v1/mentor/ask", {"question": "How do I raise a seed round?"}),
        ("GET", "/api/v1/market-profile/cache-key?domain=Fintech", None),
        ("POST", "/refine-idea", {"raw_idea_text": "A B2B fintech reconciliation platform"}),
        ("POST", "/idea/crystallize", {"raw_idea_text": "A B2B fintech reconciliation platform"}),
        ("POST", "/events/discover", {"interest": "Fintech", "location": "US", "stage": "early"}),
        ("GET", "/api/v1/collaboration/teams", None),
        ("GET", "/api/v1/collaboration/team/room-1/status", None),
    ],
)
def test_unauthenticated_requests_rejected_401(client: TestClient, method: str, path: str, json_body):
    resp = client.request(method, path, json=json_body)
    assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}: {resp.text}"


def test_refresh_token_rejected_on_access_endpoints(client: TestClient, founder_auth):
    refresh_headers = {"Authorization": f"Bearer {founder_auth['refresh_token']}"}
    resp = client.get("/api/v1/auth/me", headers=refresh_headers)
    assert resp.status_code == 401


def test_refresh_token_exchanges_cleanly(client: TestClient, founder_auth):
    resp = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": founder_auth["refresh_token"]},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["tenant_id"] == founder_auth["tenant_id"]
    assert data["role"] == "founder"
    assert data["access_token"]


# =============================================================================
# 2. RBAC ENFORCEMENT & ANTI-PRIVILEGE-ESCALATION
# =============================================================================


@pytest.mark.parametrize(
    "method,path,json_body",
    [
        ("DELETE", "/api/v1/admin/clear?confirm=true", None),
        ("POST", "/api/v1/admin/ingest/text", {"text": "Unauthorized admin ingestion attempt", "source_name": "x"}),
        ("GET", "/api/v1/admin/stats", None),
        ("GET", "/api/v1/admin/query?q=fundraising", None),
        ("GET", "/api/v1/admin/health", None),
        ("POST", "/matching/users", {"name": "Injected", "email": "inj@example.com"}),
        ("GET", "/api/v1/collaboration/teams", None),
        ("GET", "/test-validation-flow", None),
    ],
)
def test_founder_forbidden_from_admin_endpoints_403(
    client: TestClient, founder_auth, method: str, path: str, json_body
):
    resp = client.request(method, path, headers=founder_auth["headers"], json=json_body)
    assert resp.status_code == 403, f"Founder was allowed on {method} {path}: {resp.status_code}"


def test_admin_can_access_admin_endpoints(client: TestClient, admin_auth):
    resp = client.get("/api/v1/admin/health", headers=admin_auth["headers"])
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"


def test_public_registration_cannot_self_escalate_or_forge_tenant(client: TestClient):
    # Attempting to pass tenant_id is rejected by extra="forbid"
    resp_forged = client.post(
        "/api/v1/auth/register",
        json={
            "email": "attacker@example.com",
            "password": "Password123!",
            "name": "Attacker",
            "tenant_id": "00000000-0000-0000-0000-000000000001",
        },
    )
    assert resp_forged.status_code == 422

    # Even if passing role="admin" (aliased to role_title/personality), RBAC role MUST remain "founder"
    resp_ok = client.post(
        "/api/v1/auth/register",
        json={
            "email": "founder.new@example.com",
            "password": "Password123!",
            "name": "New Founder",
            "role": "admin",
        },
    )
    assert resp_ok.status_code == 200
    data = resp_ok.json()
    assert data["role"] == "founder"
    assert data["tenant_id"]

    # Confirm the issued token CANNOT access admin routes
    admin_attempt = client.get(
        "/api/v1/admin/health",
        headers={"Authorization": f"Bearer {data['access_token']}"},
    )
    assert admin_attempt.status_code == 403


# =============================================================================
# 3. MULTI-TENANT ISOLATION & ZERO EMAIL PII LEAKAGE
# =============================================================================


def test_matching_users_tenant_isolated_and_strips_email_pii(
    client: TestClient, founder_auth, other_tenant_auth, admin_auth
):
    resp_a = client.get("/matching/users", headers=founder_auth["headers"])
    assert resp_a.status_code == 200
    users_a = resp_a.json()
    names_a = {u["name"] for u in users_a}

    assert "Founder A" in names_a
    assert "Admin A" in names_a
    assert "Founder B" not in names_a  # Tenant B strictly invisible

    # Email PII must NEVER appear in public peer listing
    for u in users_a:
        assert "email" not in u

    # Direct IDOR lookup of Tenant B user fails with 404
    idor_resp = client.get(
        f"/matching/users/{other_tenant_auth['user'].id}",
        headers=founder_auth["headers"],
    )
    assert idor_resp.status_code == 404


def test_ideas_and_roadmaps_strictly_tenant_isolated(
    client: TestClient, founder_auth, other_tenant_auth
):
    # Tenant A creates a private idea
    create_resp = client.post(
        "/ideas/",
        headers=founder_auth["headers"],
        json=SAMPLE_FULL_IDEA_PROFILE,
    )
    assert create_resp.status_code == 200
    idea = create_resp.json()
    idea_id = idea["id"]
    assert idea["tenant_id"] == founder_auth["tenant_id"]
    assert idea["user_id"] == str(founder_auth["user"].id)

    # Tenant B cannot read, like, list, or generate roadmap for Tenant A's private idea
    assert client.get(f"/ideas/{idea_id}", headers=other_tenant_auth["headers"]).status_code == 403
    assert client.post(f"/ideas/{idea_id}/like", headers=other_tenant_auth["headers"]).status_code == 403
    assert (
        client.post(f"/roadmap/generate?idea_id={idea_id}", headers=other_tenant_auth["headers"]).status_code
        == 403
    )
    assert client.get("/ideas/", headers=other_tenant_auth["headers"]).json() == []

    # Private ideas never leak to Global Public Idea Wall
    pub_resp = client.get("/ideas/public")
    assert pub_resp.status_code == 200
    assert pub_resp.json()["ideas"] == []

    # Tenant A can atomically like their own idea
    like_resp = client.post(f"/ideas/{idea_id}/like", headers=founder_auth["headers"])
    assert like_resp.status_code == 200
    assert like_resp.json()["likes"] == 1


def test_connect_derives_sender_from_jwt_and_blocks_cross_tenant(
    client: TestClient, founder_auth, admin_auth, other_tenant_auth
):
    # Passing caller-forged sender_id is rejected by extra="forbid"
    forged = client.post(
        "/api/connect/send",
        headers=founder_auth["headers"],
        json={
            "sender_id": admin_auth["user"].id,
            "recipient_id": admin_auth["user"].id,
            "message": "Forged sender attempt",
        },
    )
    assert forged.status_code == 422

    # Cross-tenant outreach blocked with 403
    cross_tenant = client.post(
        "/api/connect/send",
        headers=founder_auth["headers"],
        json={
            "recipient_id": other_tenant_auth["user"].id,
            "message": "Trying to message another tenant",
        },
    )
    assert cross_tenant.status_code == 403

    # Same-tenant outreach succeeds and binds sender_id strictly to JWT user (and hides recipient email)
    same_tenant = client.post(
        "/api/connect/send",
        headers=founder_auth["headers"],
        json={
            "recipient_id": admin_auth["user"].id,
            "message": "Let's collaborate on our fintech product!",
        },
    )
    assert same_tenant.status_code == 200
    body = same_tenant.json()
    assert body["sender_id"] == founder_auth["user"].id
    assert body["contact_info"] is None  # raw email never leaked


def test_agent_conversations_isolated_per_tenant(client: TestClient, founder_auth, other_tenant_auth):
    from api.agent import CONVERSATIONS

    CONVERSATIONS[f"{founder_auth['tenant_id']}:secret-conv"] = {
        "tenant_id": founder_auth["tenant_id"],
        "user_id": founder_auth["user"].id,
        "messages": [{"role": "user", "content": "Confidential IP"}],
    }

    # Tenant A reads their own conversation
    resp_a = client.get("/api/v1/agent/conversations/secret-conv", headers=founder_auth["headers"])
    assert resp_a.status_code == 200
    assert len(resp_a.json()["messages"]) == 1

    # Tenant B querying the exact same conversation_id gets empty namespace
    resp_b = client.get("/api/v1/agent/conversations/secret-conv", headers=other_tenant_auth["headers"])
    assert resp_b.status_code == 200
    assert resp_b.json()["messages"] == []


# =============================================================================
# 4. STRICT WEBSOCKET AUTH & TENANT ROOM ISOLATION
# =============================================================================


def test_websocket_rejects_missing_invalid_and_refresh_tokens(client: TestClient, founder_auth):
    # No token -> close 1008
    with pytest.raises(WebSocketDisconnect) as exc_missing:
        with client.websocket_connect("/api/v1/collaboration/ws/team/standup"):
            pass
    assert exc_missing.value.code == 1008

    # Invalid token -> close 1008
    with pytest.raises(WebSocketDisconnect) as exc_bad:
        with client.websocket_connect("/api/v1/collaboration/ws/team/standup?token=not-a-jwt"):
            pass
    assert exc_bad.value.code == 1008

    # Refresh token -> close 1008
    with pytest.raises(WebSocketDisconnect) as exc_refresh:
        with client.websocket_connect(
            f"/api/v1/collaboration/ws/team/standup?token={founder_auth['refresh_token']}"
        ):
            pass
    assert exc_refresh.value.code == 1008


def test_websocket_blocks_cross_tenant_room_hijack(client: TestClient, founder_auth, other_tenant_auth):
    # Tenant B trying to explicitly prefix Tenant A's namespace -> rejected 1008
    target_room = f"{founder_auth['tenant_id']}:standup"
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(
            f"/api/v1/collaboration/ws/team/{target_room}?token={other_tenant_auth['access_token']}"
        ):
            pass
    assert exc.value.code == 1008
