"""
Real PostgreSQL AsyncPostgresSaver Checkpointer Lifecycle & Tenant Thread Scoping
=================================================================================
- Normalizes `DATABASE_URL` (`postgresql+asyncpg://` -> `postgresql://`) for
  `psycopg_pool.AsyncConnectionPool` with `autocommit=True`, `prepare_threshold=0`,
  and `row_factory=dict_row`.
- Serializes `await saver.setup()` across concurrent API + worker startups using a
  PostgreSQL session advisory lock (`pg_advisory_lock`) so DDL never races.
- Enforces delimiter-safe tenant thread namespacing (`{tenant_id}:{conversation_id}`),
  rejecting `:` characters in caller-supplied `conversation_id` so cross-tenant
  thread forging is structurally impossible.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from db.database import PSYCOPG_DATABASE_URL, build_psycopg_conninfo
from exceptions import AuthorizationError, ValidationError

logger = logging.getLogger(__name__)

# Deterministic 64-bit PostgreSQL advisory lock key for AsyncPostgresSaver DDL setup
CHECKPOINT_SETUP_ADVISORY_LOCK_ID = 7482910461


def scope_thread_id(tenant_id: str, conversation_id: str) -> str:
    """Strictly namespace a LangGraph `thread_id` as `{tenant_id}:{conversation_id}`.

    Rejects `:` inside `conversation_id` (fail-closed) so a caller in Tenant B can
    never craft a `conversation_id` targeting Tenant A's checkpoint namespace.
    """
    tid = (tenant_id or "").strip()
    cid = (conversation_id or "").strip()
    if not tid or ":" in tid:
        raise AuthorizationError(message="Invalid tenant_id for checkpoint thread scoping")
    if not cid:
        raise ValidationError(message="conversation_id cannot be empty")
    if ":" in cid:
        raise AuthorizationError(
            message="conversation_id must not contain ':' delimiter characters",
            details={"reason": "delimiter_forbidden"},
        )
    if len(cid) > 128:
        raise ValidationError(message="conversation_id exceeds maximum length of 128 characters")
    return f"{tid}:{cid}"


def assert_thread_belongs_to_tenant(tenant_id: str, thread_id: str) -> None:
    """Verify an internal `thread_id` belongs strictly to `tenant_id`."""
    expected_prefix = f"{tenant_id}:"
    if not thread_id or not thread_id.startswith(expected_prefix):
        raise AuthorizationError(message="Cross-tenant checkpoint thread access denied")


class CheckpointerManager:
    """Manages an AsyncConnectionPool + AsyncPostgresSaver with advisory-locked DDL setup."""

    def __init__(self, conninfo: Optional[str] = None, *, min_size: int = 2, max_size: int = 10) -> None:
        raw = conninfo or os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or PSYCOPG_DATABASE_URL
        self.conninfo = build_psycopg_conninfo(raw)
        self.min_size = max(2, min_size)
        self.max_size = max(self.min_size, max_size)
        self._pool: Optional[AsyncConnectionPool] = None
        self._saver: Optional[AsyncPostgresSaver] = None

    @property
    def is_ready(self) -> bool:
        return self._pool is not None and self._saver is not None

    @property
    def saver(self) -> AsyncPostgresSaver:
        if self._saver is None:
            raise RuntimeError("CheckpointerManager has not been opened. Call `await open()` first.")
        return self._saver

    async def open(self) -> AsyncPostgresSaver:
        if self._saver is not None:
            return self._saver

        pool = AsyncConnectionPool(
            conninfo=self.conninfo,
            min_size=self.min_size,
            max_size=self.max_size,
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
            },
        )
        await pool.open(wait=True)
        saver = AsyncPostgresSaver(pool)

        # Acquire session advisory lock on one connection while setup() runs on another pooled connection
        async with pool.connection() as lock_conn:
            await lock_conn.execute(
                "SELECT pg_advisory_lock(%s)", (CHECKPOINT_SETUP_ADVISORY_LOCK_ID,)
            )
            try:
                await saver.setup()
            finally:
                await lock_conn.execute(
                    "SELECT pg_advisory_unlock(%s)", (CHECKPOINT_SETUP_ADVISORY_LOCK_ID,)
                )

        self._pool = pool
        self._saver = saver
        logger.info("✅ AsyncPostgresSaver initialized with advisory-locked DDL setup")
        return saver

    async def close(self) -> None:
        if self._pool is not None:
            try:
                await self._pool.close()
            finally:
                self._pool = None
                self._saver = None
                logger.info("✅ AsyncPostgresSaver pool closed")


_global_checkpointer: Optional[CheckpointerManager] = None


def get_checkpointer_manager() -> CheckpointerManager:
    global _global_checkpointer
    if _global_checkpointer is None:
        _global_checkpointer = CheckpointerManager()
    return _global_checkpointer


def reset_checkpointer_manager(conninfo: Optional[str] = None) -> CheckpointerManager:
    global _global_checkpointer
    _global_checkpointer = CheckpointerManager(conninfo=conninfo)
    return _global_checkpointer


@asynccontextmanager
async def postgres_checkpointer(
    conninfo: Optional[str] = None,
) -> AsyncGenerator[AsyncPostgresSaver, None]:
    """Isolated async context manager yielding an initialized AsyncPostgresSaver."""
    mgr = CheckpointerManager(conninfo=conninfo)
    saver = await mgr.open()
    try:
        yield saver
    finally:
        await mgr.close()
