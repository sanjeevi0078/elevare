"""
Cofounder connection delivery (shared by `POST /api/connect/send` and the
`send_connection_email` Tier-2 tool executor, Sprint 6)
================================================================================
Tenant isolation is enforced here as well as in the policy engine: a recipient outside the
sender's workspace is reported as NOT FOUND (no cross-tenant existence oracle).
"""

from __future__ import annotations

import smtplib
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Literal, Optional

from sqlalchemy.orm import Session

from config import settings
from exceptions import UserNotFoundError
from logger import logger
from models.user_models import User

ConnectionMethod = Literal["email", "linkedin", "github", "none"]


@dataclass(frozen=True)
class ConnectionOutcome:
    method: ConnectionMethod
    dispatched: bool
    recipient_id: int
    recipient_name: str
    contact_info: Optional[str] = None


def send_email(to_email: str, subject: str, body: str, from_name: str = "Elevare") -> None:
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


def deliver_connection_request(
    db: Session,
    *,
    tenant_id: str,
    sender_id: int,
    recipient_id: int,
    message: str,
    idea_context: Optional[str] = None,
) -> ConnectionOutcome:
    sender = db.get(User, sender_id)
    recipient = db.get(User, recipient_id)
    if not sender or not sender.is_active or sender.tenant_id != tenant_id:
        raise UserNotFoundError(user_id=sender_id)
    if not recipient or not recipient.is_active or recipient.tenant_id != tenant_id:
        raise UserNotFoundError(user_id=recipient_id)

    subject = f"Cofounder Opportunity from {sender.name} via Elevare"
    context = f"Context: {idea_context}" if idea_context else ""
    body = (
        f"\nHi {recipient.name},\n\n{message}\n\n{context}\n\nBest regards,\n{sender.name}\n\n"
        "---\nThis message was sent via Elevare - AI-Powered Cofounder Matching\n"
    )

    if recipient.email and recipient.email != "not_set":
        try:
            send_email(to_email=recipient.email, subject=subject, body=body, from_name=sender.name)
            logger.info(f"✅ Connection request sent via email from user={sender.id} to user={recipient.id}")
            return ConnectionOutcome("email", True, recipient.id, recipient.name)
        except Exception as exc:  # fall through to profile links
            logger.error(f"Email sending failed: {exc}")

    if getattr(recipient, "linkedin_url", None):
        return ConnectionOutcome("linkedin", False, recipient.id, recipient.name, recipient.linkedin_url)
    if getattr(recipient, "github_username", None):
        return ConnectionOutcome(
            "github", False, recipient.id, recipient.name, f"https://github.com/{recipient.github_username}"
        )
    return ConnectionOutcome("none", False, recipient.id, recipient.name)
