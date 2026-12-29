"""
Connection Management API (JWT-Authenticated & Tenant-Scoped)
Handles cofounder connection requests, tracking, and communication.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from db.database import get_sync_db
from exceptions import AuthorizationError, ElevareException, UserNotFoundError
from logger import logger
from models.user_models import User
from security import Principal, assert_tenant_access, get_current_principal
from services.connection_service import deliver_connection_request, send_email  # noqa: F401 (re-export)

router = APIRouter(prefix="/connect", tags=["connections"])


class ConnectionRequest(BaseModel):
    """Request to connect with a potential cofounder.

    `sender_id` is intentionally excluded — sender identity is derived strictly
    from the verified JWT `Principal`.
    """

    recipient_id: int = Field(..., ge=1)
    message: str = Field(..., min_length=5, max_length=2000)
    idea_context: Optional[str] = Field(default=None, max_length=1000)

    model_config = ConfigDict(extra="forbid")


class ConnectionResponse(BaseModel):
    success: bool
    message: str
    connection_method: str  # 'email', 'linkedin', 'github', 'none'
    sender_id: int
    contact_info: Optional[str] = None


@router.post("/send", response_model=ConnectionResponse)
async def send_connection_request(
    request: ConnectionRequest,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Send a connection request from the authenticated user to a tenant-authorized cofounder."""
    try:
        recipient = db.get(User, request.recipient_id)
        if not recipient or not recipient.is_active:
            raise UserNotFoundError(user_id=request.recipient_id)
        # Enforce strict multi-tenant isolation (403 for an existing cross-tenant recipient)
        assert_tenant_access(principal, recipient.tenant_id, allow_admin_override=False)

        outcome = deliver_connection_request(
            db,
            tenant_id=principal.tenant_id,
            sender_id=principal.user_id,
            recipient_id=request.recipient_id,
            message=request.message,
            idea_context=request.idea_context,
        )
        messages = {
            "email": f"Connection request sent to {outcome.recipient_name} via email",
            "linkedin": f"Open LinkedIn to connect with {outcome.recipient_name}",
            "github": f"Visit GitHub to connect with {outcome.recipient_name}",
            "none": f"No contact information available for {outcome.recipient_name}",
        }
        return ConnectionResponse(
            success=outcome.method != "none",
            message=messages[outcome.method],
            connection_method=outcome.method,
            sender_id=principal.user_id,
            # Never expose the raw recipient email address
            contact_info=outcome.contact_info,
        )
    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.error(f"Connection request failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Connection request failed")


@router.get("/history/{user_id}")
async def get_connection_history(
    user_id: int,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_sync_db),
):
    """Get connection request history strictly for the authenticated user (or tenant admin)."""
    target = db.get(User, user_id)
    if not target:
        raise UserNotFoundError(user_id=user_id)

    assert_tenant_access(principal, target.tenant_id, allow_admin_override=False)
    if principal.user_id != user_id and not principal.is_admin:
        raise AuthorizationError(message="Cannot inspect another user's connection history")

    return {
        "user_id": user_id,
        "tenant_id": principal.tenant_id,
        "sent_requests": [],
        "received_requests": [],
        "message": "Connection history persistence scheduled for Sprint 3 PostgreSQL schema",
    }
