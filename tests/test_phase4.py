"""
Phase 4 Integration Tests (Updated for Strict JWT Auth, Tenant Room Scoping & Tool Contracts).
"""

from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient


def test_mentor_status_endpoint(client: TestClient):
    response = client.get("/api/v1/mentor/status")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "operational"
    assert data["knowledge_base"]["documents"] == 5


def test_mentor_topics_endpoint(client: TestClient):
    response = client.get("/api/v1/mentor/topics")
    assert response.status_code == 200
    topic_names = [t["name"] for t in response.json()["topics"]]
    assert "Product-Market Fit" in topic_names
    assert "Fundraising" in topic_names
    assert "Legal & Compliance" in topic_names


def test_mentor_ask_validation(client: TestClient, founder_auth):
    r1 = client.post("/api/v1/mentor/ask", headers=founder_auth["headers"], json={"question": "Hi"})
    assert r1.status_code == 422

    r2 = client.post("/api/v1/mentor/ask", headers=founder_auth["headers"], json={"question": ""})
    assert r2.status_code == 422


def test_collaboration_teams_endpoint_admin(client: TestClient, admin_auth):
    response = client.get("/api/v1/collaboration/teams", headers=admin_auth["headers"])
    assert response.status_code == 200
    data = response.json()
    assert "active_teams" in data
    assert "total_teams" in data


def test_collaboration_team_status(client: TestClient, founder_auth):
    response = client.get(
        "/api/v1/collaboration/team/test-team-123/status",
        headers=founder_auth["headers"],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["team_id"] == "test-team-123"
    assert data["tenant_id"] == founder_auth["tenant_id"]
    assert data["active_connections"] == 0
    assert data["is_active"] is False


def test_websocket_connection_authenticated(client: TestClient, founder_auth):
    team_id = "test-team-456"
    token = founder_auth["access_token"]

    with client.websocket_connect(f"/api/v1/collaboration/ws/team/{team_id}?token={token}") as ws:
        welcome = json.loads(ws.receive_text())
        assert welcome["type"] == "system"
        assert welcome["team_id"] == team_id
        assert welcome["tenant_id"] == founder_auth["tenant_id"]

        join_data = json.loads(ws.receive_text())
        assert join_data["type"] == "user_joined"

        ws.send_text("Hello from test!")
        broadcast_data = json.loads(ws.receive_text())
        assert broadcast_data["message"] == "Hello from test!"
        assert broadcast_data["sender_id"] == founder_auth["user"].id


def test_websocket_multi_user_same_tenant(client: TestClient, founder_auth, admin_auth):
    team_id = "multi-user-team"
    t1 = founder_auth["access_token"]
    t2 = admin_auth["access_token"]

    with client.websocket_connect(f"/api/v1/collaboration/ws/team/{team_id}?token={t1}") as ws1:
        ws1.receive_text()  # welcome
        ws1.receive_text()  # own join

        with client.websocket_connect(f"/api/v1/collaboration/ws/team/{team_id}?token={t2}") as ws2:
            ws2.receive_text()  # welcome
            join_msg = json.loads(ws1.receive_text())
            assert join_msg["type"] == "user_joined"
            ws2.receive_text()  # own join

            ws1.send_text("Message from user 1")
            msg1 = json.loads(ws1.receive_text())
            msg2 = json.loads(ws2.receive_text())
            assert msg1["message"] == "Message from user 1"
            assert msg2["message"] == "Message from user 1"


def test_websocket_tenant_isolation_same_room_name(
    client: TestClient, founder_auth, other_tenant_auth
):
    """Two different tenants connecting to room 'standup' MUST NOT see each other's messages."""
    t_a = founder_auth["access_token"]
    t_b = other_tenant_auth["access_token"]

    with client.websocket_connect(f"/api/v1/collaboration/ws/team/standup?token={t_a}") as ws_a:
        ws_a.receive_text()  # welcome A
        ws_a.receive_text()  # join A

        with client.websocket_connect(f"/api/v1/collaboration/ws/team/standup?token={t_b}") as ws_b:
            ws_b.receive_text()  # welcome B
            ws_b.receive_text()  # join B

            ws_a.send_text("Tenant A private message")
            echo_a = json.loads(ws_a.receive_text())
            assert echo_a["message"] == "Tenant A private message"

            # Tenant B sends its own message and receives ONLY its own message (no bleed from A)
            ws_b.send_text("Tenant B private message")
            echo_b = json.loads(ws_b.receive_text())
            assert echo_b["message"] == "Tenant B private message"
            assert echo_b["tenant_id"] == other_tenant_auth["tenant_id"]


def test_agent_tools_include_team_notification():
    from services.agent_tools import ALL_TOOLS

    tool_names = [t.name for t in ALL_TOOLS]
    assert "send_team_notification" in tool_names
    assert len(ALL_TOOLS) == 9


def test_collaboration_manager_singleton():
    from services.collaboration_manager import manager

    assert manager is not None
    assert hasattr(manager, "active_connections")
    assert hasattr(manager, "broadcast_message")


def test_full_integration_tenant_scoped_notification(client: TestClient, founder_auth):
    team_id = "integration-test-team"
    scoped_room = f"{founder_auth['tenant_id']}:{team_id}"
    token = founder_auth["access_token"]

    with client.websocket_connect(f"/api/v1/collaboration/ws/team/{team_id}?token={token}") as ws:
        ws.receive_text()  # welcome
        ws.receive_text()  # join

        from services.agent_tools import send_team_notification

        raw = asyncio.run(
            send_team_notification.ainvoke(
                {
                    "team_id": scoped_room,
                    "message": "Test notification from agent",
                    "idempotency_key": "notify-integration-001",
                }
            )
        )
        envelope = json.loads(raw)
        assert envelope["ok"] is True
        assert envelope["data"]["delivered"] is True

        agent_data = json.loads(ws.receive_text())
        assert agent_data["type"] == "agent_notification"
        assert "Test notification from agent" in agent_data["message"]
