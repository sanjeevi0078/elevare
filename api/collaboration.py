"""
Collaboration API (Strict WebSocket JWT Auth & Tenant Room Isolation)
Real-time team collaboration via WebSockets.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from db.database import get_sync_db
from exceptions import AuthenticationError, AuthorizationError
from security import (
    Principal,
    get_current_principal,
    require_role,
    scope_room_to_tenant,
    verify_ws_principal,
)
from services.collaboration_manager import manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/collaboration", tags=["Real-Time Collaboration"])


def _extract_ws_token(websocket: WebSocket, query_token: Optional[str]) -> Optional[str]:
    if query_token:
        return query_token
    auth_header = websocket.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return None


@router.websocket("/ws/team/{team_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    team_id: str,
    token: Optional[str] = Query(None),
    db: Session = Depends(get_sync_db),
):
    """Fail-closed authenticated, tenant-scoped WebSocket collaboration room."""
    raw_token = _extract_ws_token(websocket, token)
    try:
        principal = verify_ws_principal(raw_token, db)
        scoped_room = scope_room_to_tenant(principal.tenant_id, team_id)
    except (AuthenticationError, AuthorizationError) as exc:
        logger.warning(f"WebSocket rejected for room {team_id!r}: {exc.message}")
        await websocket.close(code=1008)  # Policy Violation
        return
    except Exception as exc:
        logger.warning(f"WebSocket authentication error: {exc}")
        await websocket.close(code=1008)
        return

    await manager.connect(websocket, scoped_room)

    welcome_msg = json.dumps(
        {
            "type": "system",
            "message": f"Connected to team {team_id}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "team_id": team_id,
            "tenant_id": principal.tenant_id,
        }
    )
    await manager.send_personal_message(welcome_msg, websocket)

    join_notification = json.dumps(
        {
            "type": "user_joined",
            "message": f"{principal.name} has joined",
            "user_id": principal.user_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "active_users": manager.get_team_connection_count(scoped_room),
        }
    )
    await manager.broadcast_message(join_notification, scoped_room)

    try:
        while True:
            data = await websocket.receive_text()

            try:
                message_data = json.loads(data)
                message_type = message_data.get("type", "chat")
                message_content = message_data.get("message", data)
            except json.JSONDecodeError:
                message_type = "chat"
                message_content = data

            formatted_message = json.dumps(
                {
                    "type": message_type,
                    "message": message_content,
                    "sender_id": principal.user_id,
                    "sender_name": principal.name,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "team_id": team_id,
                    "tenant_id": principal.tenant_id,
                }
            )

            await manager.broadcast_message(formatted_message, scoped_room)
            logger.info(
                f"📨 Message broadcast to room {scoped_room}: {str(message_content)[:50]}..."
            )

    except WebSocketDisconnect:
        manager.disconnect(websocket, scoped_room)

        leave_notification = json.dumps(
            {
                "type": "user_left",
                "message": f"{principal.name} has left the chat",
                "user_id": principal.user_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "active_users": manager.get_team_connection_count(scoped_room),
            }
        )
        await manager.broadcast_message(leave_notification, scoped_room)
        logger.info(f"🔌 User {principal.user_id} disconnected from room {scoped_room}")


@router.get("/teams")
async def get_active_teams(
    principal: Principal = Depends(require_role("admin")),
):
    """Admin-only list of active rooms within the admin's tenant."""
    prefix = f"{principal.tenant_id}:"
    tenant_rooms = [t for t in manager.get_all_teams() if t.startswith(prefix)]
    return {
        "active_teams": [
            {
                "team_id": room[len(prefix) :],
                "connections": manager.get_team_connection_count(room),
            }
            for room in tenant_rooms
        ],
        "total_teams": len(tenant_rooms),
    }


@router.get("/team/{team_id}/status")
async def get_team_status(
    team_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """Get connection status for a room inside the authenticated caller's tenant."""
    scoped_room = scope_room_to_tenant(principal.tenant_id, team_id)
    connection_count = manager.get_team_connection_count(scoped_room)
    return {
        "team_id": team_id,
        "tenant_id": principal.tenant_id,
        "active_connections": connection_count,
        "is_active": connection_count > 0,
    }
