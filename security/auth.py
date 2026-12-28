"""
Authentication, RBAC, and Multi-Tenant Isolation Guards.

All protected HTTP and WebSocket endpoints derive identity (user_id, tenant_id, role)
exclusively from verified JWT claims backed by an active PostgreSQL user record.
Caller-supplied user_id / sender_id / tenant_id payloads are never trusted.
"""

from __future__ import annotations

from typing import Callable, Literal, Optional

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from db.database import get_sync_db
from exceptions import AuthenticationError, AuthorizationError, InvalidTokenError
from models.user_models import User
from services.auth_service import AuthService

RoleLiteral = Literal["founder", "admin"]

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


class Principal(BaseModel):
    """Immutable authenticated identity bound to a single tenant and RBAC role."""

    user_id: int
    tenant_id: str
    role: RoleLiteral
    email: str
    name: str
    token_type: Literal["access"] = "access"

    model_config = ConfigDict(frozen=True, extra="forbid")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _resolve_principal_from_token(token: Optional[str], db: Session) -> Principal:
    """Validate an access JWT and resolve the active PostgreSQL user."""
    if not token:
        raise AuthenticationError(message="Missing bearer access token")

    try:
        payload = AuthService.verify_token(token, expected_type="access")
    except JWTError as exc:
        raise InvalidTokenError(message="Invalid or expired access token") from exc
    except AuthenticationError:
        raise
    except Exception as exc:
        raise InvalidTokenError(message="Token verification failed") from exc

    sub = payload.get("sub")
    token_tenant_id = payload.get("tenant_id")
    token_role = payload.get("role")

    if not sub or not token_tenant_id or token_role not in ("founder", "admin"):
        raise InvalidTokenError(message="Access token missing required tenant or role claims")

    try:
        user_id = int(sub)
    except (TypeError, ValueError) as exc:
        raise InvalidTokenError(message="Invalid subject claim in access token") from exc

    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise AuthenticationError(message="User account not found or inactive")

    # Enforce strict binding between JWT claims and authoritative DB record
    if user.tenant_id != token_tenant_id:
        raise InvalidTokenError(message="Token tenant binding mismatch")

    if user.role not in ("founder", "admin"):
        raise AuthorizationError(message="User has an invalid role assignment")

    return Principal(
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,  # authoritative DB role
        email=user.email,
        name=user.name,
        token_type="access",
    )


def get_current_principal(
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_sync_db),
) -> Principal:
    """FastAPI dependency enforcing fail-closed JWT authentication."""
    return _resolve_principal_from_token(token, db)


def require_role(*allowed_roles: RoleLiteral) -> Callable[[Principal], Principal]:
    """FastAPI dependency factory enforcing RBAC role checks."""
    allowed = set(allowed_roles)

    def _checker(principal: Principal = Depends(get_current_principal)) -> Principal:
        if principal.role not in allowed:
            raise AuthorizationError(
                message="Insufficient role permissions for this operation",
                details={"required_roles": sorted(allowed), "actual_role": principal.role},
            )
        return principal

    return _checker


def verify_ws_principal(token: Optional[str], db: Session) -> Principal:
    """Authenticate a WebSocket handshake strictly via JWT + PostgreSQL lookup."""
    return _resolve_principal_from_token(token, db)


def assert_tenant_access(
    principal: Principal,
    resource_tenant_id: Optional[str],
    *,
    allow_admin_override: bool = False,
) -> None:
    """Raise 403 AuthorizationError if resource belongs to another tenant."""
    if not resource_tenant_id:
        raise AuthorizationError(message="Resource is missing tenant ownership metadata")
    if principal.tenant_id == resource_tenant_id:
        return
    if allow_admin_override and principal.is_admin:
        return
    raise AuthorizationError(message="Cross-tenant resource access denied")


def scope_room_to_tenant(tenant_id: str, room_id: str) -> str:
    """Bind a room/channel identifier strictly inside its tenant namespace.

    Rejects attempts to target another tenant's namespace via `other_tenant:room`.
    """
    cleaned = (room_id or "").strip()
    if not cleaned:
        raise AuthorizationError(message="Team/room identifier cannot be empty")
    if ":" in cleaned:
        prefix, _ = cleaned.split(":", 1)
        if prefix != tenant_id:
            raise AuthorizationError(message="Cross-tenant room access denied")
        return cleaned
    return f"{tenant_id}:{cleaned}"
