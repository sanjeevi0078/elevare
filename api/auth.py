from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Any, List, Optional

from fastapi import APIRouter, Depends
from fastapi.security import OAuth2PasswordRequestForm
from jose import JWTError
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from config import settings
from db.database import get_sync_db
from exceptions import AuthenticationError, ConflictError, InvalidTokenError
from models.user_models import Skill, Tenant, User
from security import Principal, get_current_principal
from services.auth_service import AuthService

router = APIRouter(prefix="/auth", tags=["authentication"])


class Token(BaseModel):
    access_token: str
    token_type: str
    refresh_token: str
    user_id: int
    tenant_id: str
    role: str


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(..., min_length=10)
    model_config = ConfigDict(extra="forbid")


class UserRegister(BaseModel):
    """Strict self-registration schema.

    `extra="forbid"` prevents privilege-escalation attempts (e.g., passing `role="admin"`
    or forging `tenant_id`). Public registration always creates an isolated founder workspace.
    """

    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    name: str = Field(..., min_length=1, max_length=100)
    workspace_name: Optional[str] = Field(default=None, max_length=120)
    role_title: Optional[str] = Field(default=None, alias="role", max_length=50)
    goals: Optional[str] = Field(default=None, max_length=120)
    industries: Optional[List[str]] = None
    skills: Optional[List[str]] = None

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class AuthenticatedProfile(BaseModel):
    user_id: int
    tenant_id: str
    role: str
    email: str
    name: str


def _make_tenant_slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "workspace").lower()).strip("-")[:48] or "workspace"
    return f"{base}-{uuid.uuid4().hex[:8]}"


@router.post("/register", response_model=Token)
def register(user_in: UserRegister, db: Session = Depends(get_sync_db)) -> Any:
    """Register a new founder in an isolated tenant workspace."""
    normalized_email = user_in.email.lower().strip()
    existing = db.query(User).filter(func.lower(User.email) == normalized_email).first()
    if existing:
        raise ConflictError(message="User with this email already exists")

    workspace_name = (user_in.workspace_name or f"{user_in.name}'s Workspace").strip()
    tenant = Tenant(
        id=str(uuid.uuid4()),
        name=workspace_name[:120],
        slug=_make_tenant_slug(workspace_name),
    )
    db.add(tenant)
    db.flush()

    hashed_password = AuthService.get_password_hash(user_in.password)

    interest = user_in.goals
    if user_in.industries:
        suffix = f"Industries: {', '.join(user_in.industries)}"
        interest = f"{interest} | {suffix}" if interest else suffix
    if interest:
        interest = interest[:120]

    # Public registration ALWAYS assigns least-privilege RBAC role 'founder'
    new_user = User(
        tenant_id=tenant.id,
        role="founder",
        is_active=True,
        email=normalized_email,
        hashed_password=hashed_password,
        name=user_in.name,
        personality=user_in.role_title,
        interest=interest,
    )

    if user_in.skills:
        for skill_name in set(s.strip() for s in user_in.skills if s.strip()):
            skill = db.query(Skill).filter(Skill.name == skill_name).first()
            if not skill:
                skill = Skill(name=skill_name)
                db.add(skill)
                db.flush()
            new_user.skills.append(skill)

    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    access_token = AuthService.create_access_token(
        subject=new_user.id, tenant_id=new_user.tenant_id, role=new_user.role
    )
    refresh_token = AuthService.create_refresh_token(
        subject=new_user.id, tenant_id=new_user.tenant_id, role=new_user.role
    )

    return Token(
        access_token=access_token,
        token_type="bearer",
        refresh_token=refresh_token,
        user_id=new_user.id,
        tenant_id=new_user.tenant_id,
        role=new_user.role,
    )


@router.post("/login", response_model=Token)
def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_sync_db),
) -> Any:
    """OAuth2 password login returning tenant- and role-scoped JWTs."""
    normalized_email = form_data.username.lower().strip()
    user = db.query(User).filter(func.lower(User.email) == normalized_email).first()
    if not user or not user.is_active:
        raise AuthenticationError(message="Incorrect email or password")

    if not AuthService.verify_password(form_data.password, user.hashed_password):
        raise AuthenticationError(message="Incorrect email or password")

    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = AuthService.create_access_token(
        subject=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
        expires_delta=access_token_expires,
    )
    refresh_token = AuthService.create_refresh_token(
        subject=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
    )

    return Token(
        access_token=access_token,
        token_type="bearer",
        refresh_token=refresh_token,
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
    )


@router.post("/refresh", response_model=Token)
def refresh_tokens(
    payload: RefreshTokenRequest,
    db: Session = Depends(get_sync_db),
) -> Any:
    """Exchange a valid refresh token for a fresh access/refresh token pair."""
    try:
        claims = AuthService.verify_token(payload.refresh_token, expected_type="refresh")
    except JWTError as exc:
        raise InvalidTokenError(message="Invalid or expired refresh token") from exc

    sub = claims.get("sub")
    tenant_id = claims.get("tenant_id")
    if not sub or not tenant_id:
        raise InvalidTokenError(message="Malformed refresh token claims")

    user = db.get(User, int(sub))
    if not user or not user.is_active or user.tenant_id != tenant_id:
        raise AuthenticationError(message="Account not found, inactive, or tenant mismatch")

    access_token = AuthService.create_access_token(
        subject=user.id, tenant_id=user.tenant_id, role=user.role
    )
    refresh_token = AuthService.create_refresh_token(
        subject=user.id, tenant_id=user.tenant_id, role=user.role
    )
    return Token(
        access_token=access_token,
        token_type="bearer",
        refresh_token=refresh_token,
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
    )


@router.get("/me", response_model=AuthenticatedProfile)
def get_me(principal: Principal = Depends(get_current_principal)) -> AuthenticatedProfile:
    """Return verified identity, tenant boundary, and RBAC role for the caller."""
    return AuthenticatedProfile(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        role=principal.role,
        email=principal.email,
        name=principal.name,
    )
