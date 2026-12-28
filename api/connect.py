"""
Connection Management API (JWT-Authenticated & Tenant-Scoped)
Handles cofounder connection requests, tracking, and communication.
"""

from __future__ import annotations

import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from config import settings
from db.database import get_sync_db
from exceptions import AuthorizationError, ElevareException, UserNotFoundError
from logger import logger
from models.user_models import User
from security import Principal, assert_tenant_access, get_current_principal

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
        sender = db.get(User, principal.user_id)
        recipient = db.get(User, request.recipient_id)

        if not sender or not sender.is_active:
            raise UserNotFoundError(user_id=principal.user_id)
        if not recipient or not recipient.is_active:
            raise UserNotFoundError(user_id=request.recipient_id)

        # Enforce strict multi-tenant isolation
        assert_tenant_access(principal, recipient.tenant_id, allow_admin_override=False)

        subject = f"Cofounder Opportunity from {sender.name} via Elevare"
        body = f"""
Hi {recipient.name},

{request.message}

{f"Context: {request.idea_context}" if request.idea_context else ""}

Best regards,
{sender.name}

---
This message was sent via Elevare - AI-Powered Cofounder Matching
"""

        if recipient.email and recipient.email != "not_set":
            try:
                send_email(
                    to_email=recipient.email,
                    subject=subject,
                    body=body,
                    from_name=sender.name,
                )
                logger.info(
                    f"✅ Connection request sent via email from user={sender.id} to user={recipient.id}"
                )
                return ConnectionResponse(
                    success=True,
                    message=f"Connection request sent to {recipient.name} via email",
                    connection_method="email",
                    sender_id=sender.id,
                    # Do not expose raw recipient email address in API response
                    contact_info=None,
                )
            except Exception as e:
                logger.error(f"Email sending failed: {e}")

        if getattr(recipient, "linkedin_url", None):
            return ConnectionResponse(
                success=True,
                message=f"Open LinkedIn to connect with {recipient.name}",
                connection_method="linkedin",
                sender_id=sender.id,
                contact_info=recipient.linkedin_url,
            )

        if getattr(recipient, "github_username", None):
            github_url = f"https://github.com/{recipient.github_username}"
            return ConnectionResponse(
                success=True,
                message=f"Visit GitHub to connect with {recipient.name}",
                connection_method="github",
                sender_id=sender.id,
                contact_info=github_url,
            )

        return ConnectionResponse(
            success=False,
            message=f"No contact information available for {recipient.name}",
            connection_method="none",
            sender_id=sender.id,
            contact_info=None,
        )

    except (ElevareException, HTTPException):
        raise
    except Exception as e:
        logger.error(f"Connection request failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Connection request failed")


def send_email(to_email: str, subject: str, body: str, from_name: str = "Elevare"):
    """Send email using SMTP settings from config.py (`SMTP_HOST` / `SMTP_USER`)."""
    if settings.is_development or settings.is_testing or not settings.EMAIL_ENABLED:
        logger.info(f"📧 [NON-PROD/DISABLED] Email suppressed to recipient (subject={subject!r})")
        return

    if not settings.SMTP_HOST or not settings.SMTP_USER or not settings.SMTP_PASSWORD:
        logger.warning("SMTP_HOST / SMTP_USER / SMTP_PASSWORD not configured - email not sent")
        return

    msg = MIMEMultipart()
    msg["From"] = f"{from_name} <{settings.EMAIL_FROM}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10) as server:
        server.starttls()
        server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        server.send_message(msg)

    logger.info("✅ Connection email dispatched via SMTP")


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
