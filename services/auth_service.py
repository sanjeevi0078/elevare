from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union

import bcrypt

# Compatibility shim for passlib + bcrypt 4.0+
if not hasattr(bcrypt, "__about__"):
    class _About:
        __version__ = bcrypt.__version__

    bcrypt.__about__ = _About()

_original_hashpw = bcrypt.hashpw


def _hashpw_patch(password, salt):
    if len(password) > 72:
        password = password[:72]
    return _original_hashpw(password, salt)


bcrypt.hashpw = _hashpw_patch

from jose import jwt
from passlib.context import CryptContext

from config import settings
from exceptions import InvalidTokenError

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


class AuthService:
    @staticmethod
    def verify_password(plain_password: str, hashed_password: str) -> bool:
        return pwd_context.verify(plain_password, hashed_password)

    @staticmethod
    def get_password_hash(password: str) -> str:
        return pwd_context.hash(password)

    @staticmethod
    def create_access_token(
        subject: Union[str, Any],
        tenant_id: str,
        role: str = "founder",
        expires_delta: Optional[timedelta] = None,
    ) -> str:
        now = datetime.now(timezone.utc)
        expire = now + (expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
        to_encode = {
            "sub": str(subject),
            "tenant_id": tenant_id,
            "role": role,
            "type": "access",
            "iss": settings.JWT_ISSUER,
            "aud": settings.JWT_AUDIENCE,
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": expire,
        }
        return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    @staticmethod
    def create_refresh_token(
        subject: Union[str, Any],
        tenant_id: str,
        role: str = "founder",
        expires_delta: Optional[timedelta] = None,
    ) -> str:
        now = datetime.now(timezone.utc)
        expire = now + (expires_delta or timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS))
        to_encode = {
            "sub": str(subject),
            "tenant_id": tenant_id,
            "role": role,
            "type": "refresh",
            "iss": settings.JWT_ISSUER,
            "aud": settings.JWT_AUDIENCE,
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": expire,
        }
        return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    @staticmethod
    def verify_token(token: str, expected_type: Optional[str] = "access") -> dict:
        """Verify JWT signature, issuer, audience, expiration, and token type."""
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            issuer=settings.JWT_ISSUER,
            audience=settings.JWT_AUDIENCE,
        )
        token_type = payload.get("type")
        if expected_type is not None and token_type != expected_type:
            raise InvalidTokenError(
                message=f"Invalid token type: expected '{expected_type}', got '{token_type}'"
            )
        return payload
