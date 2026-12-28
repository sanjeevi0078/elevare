from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db.database import Base

# Association table for many-to-many between users and skills
user_skills = Table(
    "user_skills",
    Base.metadata,
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("skill_id", ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True),
)


class Tenant(Base):
    """Multi-tenant workspace boundary.

    Every user, idea, roadmap, conversation, and knowledge document belongs to a tenant.
    """

    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), unique=True, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )

    users: Mapped[List["User"]] = relationship("User", back_populates="tenant")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('founder', 'admin')", name="ck_users_role_valid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False, default="not_set")
    role: Mapped[str] = mapped_column(
        String(32), nullable=False, default="founder", server_default="founder"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    location: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    interest: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    personality: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    commitment_level: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # 0.0 - 1.0

    tenant: Mapped["Tenant"] = relationship("Tenant", back_populates="users")
    skills: Mapped[List["Skill"]] = relationship(
        "Skill", secondary=user_skills, back_populates="users", lazy="selectin"
    )


class Skill(Base):
    __tablename__ = "skills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)

    users: Mapped[List[User]] = relationship(
        "User", secondary=user_skills, back_populates="skills", lazy="selectin"
    )
