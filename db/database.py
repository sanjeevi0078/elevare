"""
Elevare Database Configuration (PostgreSQL Only)
================================================
Provides SQLAlchemy async (asyncpg) and sync (psycopg2) PostgreSQL engines.
SQLite is explicitly forbidden to guarantee production-grade concurrency,
transactional durability, and parity across dev, CI, and production.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Tuple

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import declarative_base, sessionmaker

logger = logging.getLogger(__name__)

DEFAULT_POSTGRES_URL = "postgresql+asyncpg://elevare:elevare_secret@localhost:5432/elevare_db"


def build_database_urls(raw_url: str) -> Tuple[str, str]:
    """Validate and normalize a PostgreSQL URL into (async_url, sync_url).

    Raises:
        ValueError: If raw_url uses SQLite or any non-PostgreSQL scheme.
    """
    url = (raw_url or "").strip()
    lowered = url.lower()

    if not url:
        raise ValueError("DATABASE_URL must be configured with a PostgreSQL connection string.")
    if "sqlite" in lowered:
        raise ValueError("SQLite is not supported. Configure a PostgreSQL DATABASE_URL.")

    if lowered.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
        lowered = url.lower()

    if not (lowered.startswith("postgresql://") or lowered.startswith("postgresql+")):
        raise ValueError(
            f"Unsupported database scheme in DATABASE_URL: {url.split(':', 1)[0]!r}. "
            "Elevare requires PostgreSQL."
        )

    if lowered.startswith("postgresql+asyncpg://"):
        async_url = url
        sync_url = "postgresql+psycopg2://" + url[len("postgresql+asyncpg://") :]
    elif lowered.startswith("postgresql+psycopg2://"):
        sync_url = url
        async_url = "postgresql+asyncpg://" + url[len("postgresql+psycopg2://") :]
    elif lowered.startswith("postgresql+psycopg://"):
        sync_url = "postgresql+psycopg2://" + url[len("postgresql+psycopg://") :]
        async_url = "postgresql+asyncpg://" + url[len("postgresql+psycopg://") :]
    else:
        # Plain postgresql://
        remainder = url[len("postgresql://") :]
        async_url = "postgresql+asyncpg://" + remainder
        sync_url = "postgresql+psycopg2://" + remainder

    return async_url, sync_url


def build_psycopg_conninfo(raw_url: str) -> str:
    """Normalize a PostgreSQL URL into a plain `postgresql://...` conninfo for psycopg v3."""
    _, sync_url = build_database_urls(raw_url)
    return sync_url.replace("postgresql+psycopg2://", "postgresql://", 1)


# =============================================================================
# DATABASE URL CONFIGURATION
# =============================================================================

_raw_database_url = os.getenv("DATABASE_URL", DEFAULT_POSTGRES_URL)
DATABASE_URL, SYNC_DATABASE_URL = build_database_urls(_raw_database_url)
PSYCOPG_DATABASE_URL = build_psycopg_conninfo(_raw_database_url)

_redacted_target = DATABASE_URL.split("@")[-1] if "@" in DATABASE_URL else "configured"
logger.info(f"🐘 Using PostgreSQL: {_redacted_target}")


# =============================================================================
# ASYNC ENGINE (PostgreSQL + asyncpg)
# =============================================================================

def get_async_engine(url: str = DATABASE_URL) -> AsyncEngine:
    """Create PostgreSQL AsyncEngine with connection pooling."""
    async_url, _ = build_database_urls(url)
    return create_async_engine(
        async_url,
        echo=os.getenv("SQL_ECHO", "false").lower() == "true",
        future=True,
        pool_size=int(os.getenv("DATABASE_POOL_SIZE", "10")),
        max_overflow=int(os.getenv("DATABASE_MAX_OVERFLOW", "20")),
        pool_pre_ping=True,
        pool_recycle=int(os.getenv("DATABASE_POOL_RECYCLE", "3600")),
    )


async_engine = get_async_engine()

AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


# =============================================================================
# SYNC ENGINE (PostgreSQL + psycopg2 for Alembic & sync FastAPI routes)
# =============================================================================

def get_sync_engine(url: str = SYNC_DATABASE_URL):
    """Create PostgreSQL sync engine for Alembic migrations and sync routes."""
    _, sync_url = build_database_urls(url)
    return create_engine(
        sync_url,
        echo=os.getenv("SQL_ECHO", "false").lower() == "true",
        # Default matches config.DATABASE_POOL_SIZE / .env.example (10). With 5 + 10, 20 concurrent clients exhausted
        # the pool in 2 of 7 load_chaos_bench runs and async endpoints stalled for the 30 s pool timeout.
        pool_size=int(os.getenv("DATABASE_POOL_SIZE", "10")),
        max_overflow=int(os.getenv("DATABASE_MAX_OVERFLOW", "10")),
        pool_pre_ping=True,
        pool_recycle=int(os.getenv("DATABASE_POOL_RECYCLE", "3600")),
    )


engine = get_sync_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


# =============================================================================
# DECLARATIVE BASE
# =============================================================================

Base = declarative_base()


# =============================================================================
# DEPENDENCY INJECTION
# =============================================================================

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Async PostgreSQL session dependency for FastAPI routes."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


def get_sync_db():
    """Sync PostgreSQL session dependency for FastAPI routes."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# =============================================================================
# DATABASE LIFECYCLE
# =============================================================================

async def init_db():
    """Initialize database tables (dev/test bootstrap only; production uses Alembic)."""
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("✅ PostgreSQL database tables initialized")


async def close_db():
    """Dispose async and sync PostgreSQL engine pools."""
    await async_engine.dispose()
    engine.dispose()
    logger.info("✅ PostgreSQL database connections closed")


@asynccontextmanager
async def get_db_context():
    """Async context manager for PostgreSQL sessions in workers/scripts."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
