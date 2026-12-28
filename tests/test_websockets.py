import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect


def test_websocket_connection_success(client: TestClient, founder_auth):
    token = founder_auth["access_token"]
    with client.websocket_connect(
        f"/api/v1/collaboration/ws/team/team-123?token={token}"
    ) as websocket:
        data = websocket.receive_json()
        assert data["type"] == "system"
        assert data["message"] == "Connected to team team-123"
        assert data["tenant_id"] == founder_auth["tenant_id"]


def test_websocket_connection_no_token_rejected(client: TestClient):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/v1/collaboration/ws/team/team-123"):
            pass
    assert exc.value.code == 1008


def test_websocket_connection_invalid_token_rejected(client: TestClient):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/v1/collaboration/ws/team/team-123?token=invalid_token"):
            pass
    assert exc.value.code == 1008


def test_websocket_messaging(client: TestClient, founder_auth):
    token = founder_auth["access_token"]
    with client.websocket_connect(
        f"/api/v1/collaboration/ws/team/team-123?token={token}"
    ) as websocket:
        websocket.receive_json()  # welcome
        websocket.receive_json()  # join notification

        websocket.send_json({"type": "chat", "message": "Hello World"})

        response = websocket.receive_json()
        assert response["type"] == "chat"
        assert response["message"] == "Hello World"
        assert response["team_id"] == "team-123"
        assert response["tenant_id"] == founder_auth["tenant_id"]
        assert response["sender_id"] == founder_auth["user"].id
