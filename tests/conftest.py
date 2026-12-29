"""
PostgreSQL-Only Pytest Fixtures for Elevare
===========================================
Zero SQLite anywhere. All database tests run against a real PostgreSQL database
(`TEST_DATABASE_URL` or `DATABASE_URL`) with clean per-test table truncation and
real JWT-authenticated multi-tenant principals (`founder`, `other_tenant`, `admin`).
"""

from __future__ import annotations

import os
import time
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# Configure testing environment BEFORE importing application modules
os.environ["ENVIRONMENT"] = "testing"
os.environ["TESTING"] = "True"
os.environ.setdefault(
    "JWT_SECRET_KEY", "test-jwt-secret-key-at-least-32-characters-long"
)
os.environ.setdefault(
    "SECRET_KEY", "test-app-secret-key-at-least-32-characters-long"
)
os.environ.setdefault(
    "DATABASE_URL",
    os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql+asyncpg://elevare:elevare_test_password@localhost:5432/elevare_test",
    ),
)
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ["LLM_PROVIDER"] = "mock"
os.environ["ALLOW_REMOTE_PUBLIC_LLM"] = "false"
os.environ["EMBEDDING_MODE"] = "lexical"
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = ""
os.environ["USE_SIMPLE_PARSE_FIRST"] = "false"
# Explicitly verify tests run with ZERO paid cloud API keys
os.environ.pop("GROQ_API_KEY", None)
os.environ.pop("OPENAI_API_KEY", None)

from db.database import Base, build_database_urls, get_db, get_sync_db  # noqa: E402
from models.durable_models import (  # noqa: E402, F401
    AgentRun,
    AgentRunEvent,
    ApprovalRequest,
    IdempotencyRecord,
)
from models.memory_models import (  # noqa: E402, F401
    ArtifactRecord,
    EpisodicMemory,
    KnowledgeChunk,
    KnowledgeDocument,
)
from models.policy_models import PolicyDecisionRecord  # noqa: E402, F401
from models.user_models import Skill, Tenant, User  # noqa: E402
from services.auth_service import AuthService  # noqa: E402

_, TEST_SYNC_DATABASE_URL = build_database_urls(
    os.environ.get("TEST_DATABASE_URL", os.environ["DATABASE_URL"])
)

test_engine = create_engine(TEST_SYNC_DATABASE_URL, pool_pre_ping=True)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


class InMemoryFakeRedis:
    """Minimal Redis double supporting strings, lists, hashes, SCAN, and Redis Streams."""

    def __init__(self):
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.counters: dict[str, int] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.stream_seq: dict[str, int] = {}
        self.stream_groups: dict[str, dict[str, dict]] = {}

    def ping(self) -> bool:
        return True

    def close(self) -> None:
        return None

    def get(self, key: str):
        return self.kv.get(key)

    def set(self, key: str, value: str, ex: int | None = None):
        self.kv[key] = str(value)
        return True

    def setex(self, key: str, time_s: int, value: str):
        self.kv[key] = str(value)
        return True

    def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    def lpush(self, key: str, value) -> int:
        lst = self.lists.setdefault(key, [])
        lst.insert(0, str(value))
        return len(lst)

    def lrange(self, key: str, start: int, end: int):
        lst = self.lists.get(key, [])
        if end < 0:
            end = len(lst) + end
        return lst[start : end + 1]

    def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    def hset(self, name: str, key: str, value) -> int:
        self.hashes.setdefault(name, {})[str(key)] = str(value)
        return 1

    def hget(self, name: str, key: str):
        return self.hashes.get(name, {}).get(str(key))

    def hincrby(self, name: str, key: str, amount: int = 1) -> int:
        h = self.hashes.setdefault(name, {})
        val = int(h.get(str(key), "0")) + int(amount)
        h[str(key)] = str(val)
        return val

    def scan(self, cursor: int = 0, match: str = "*", count: int = 200):
        import fnmatch

        keys = [k for k in self.kv.keys() if fnmatch.fnmatch(k, match)]
        return 0, keys

    # --- Redis Streams primitives (XGROUP, XADD, XREADGROUP, XACK, XAUTOCLAIM, XRANGE, XLEN) ---

    def xgroup_create(self, name: str, groupname: str, id: str = "0", mkstream: bool = False):
        if mkstream and name not in self.streams:
            self.streams[name] = []
        if name not in self.streams:
            raise RuntimeError(f"ERR The XGROUP subcommand requires the key to exist: {name}")
        groups = self.stream_groups.setdefault(name, {})
        if groupname in groups:
            raise RuntimeError("BUSYGROUP Consumer Group name already exists")
        start_idx = 0 if id == "0" else len(self.streams[name])
        groups[groupname] = {"last_idx": start_idx, "pending": {}}
        return True

    def xadd(self, name: str, fields: dict, id: str = "*") -> str:
        seq = self.stream_seq.get(name, 0) + 1
        self.stream_seq[name] = seq
        msg_id = f"{seq}-0" if id == "*" else str(id)
        normalized = {str(k): str(v) for k, v in fields.items()}
        self.streams.setdefault(name, []).append((msg_id, normalized))
        return msg_id

    def xreadgroup(
        self,
        groupname: str,
        consumername: str,
        streams: dict[str, str],
        count: int | None = None,
        block: int | None = None,
    ):
        now_ms = int(time.time() * 1000)
        result = []
        for stream_name, read_id in streams.items():
            group = self.stream_groups.get(stream_name, {}).get(groupname)
            if group is None:
                raise RuntimeError(f"NOGROUP No such consumer group '{groupname}'")
            entries = self.streams.get(stream_name, [])
            if read_id == ">":
                idx = group["last_idx"]
                slice_end = len(entries) if count is None else min(len(entries), idx + count)
                delivered = entries[idx:slice_end]
                group["last_idx"] = slice_end
                for mid, fields in delivered:
                    group["pending"][mid] = {
                        "consumer": consumername,
                        "delivered_ms": now_ms,
                        "fields": dict(fields),
                    }
                if delivered:
                    result.append((stream_name, delivered))
        return result

    def xack(self, name: str, groupname: str, *ids: str) -> int:
        group = self.stream_groups.get(name, {}).get(groupname)
        if not group:
            return 0
        acked = 0
        for mid in ids:
            if mid in group["pending"]:
                del group["pending"][mid]
                acked += 1
        return acked

    def xautoclaim(
        self,
        name: str,
        groupname: str,
        consumername: str,
        min_idle_time: int = 0,
        start_id: str = "0-0",
        count: int = 10,
    ):
        group = self.stream_groups.get(name, {}).get(groupname)
        if not group:
            return ("0-0", [], [])
        now_ms = int(time.time() * 1000)
        claimed = []
        for mid, meta in list(group["pending"].items()):
            if len(claimed) >= count:
                break
            if (now_ms - meta["delivered_ms"]) >= min_idle_time:
                meta["consumer"] = consumername
                meta["delivered_ms"] = now_ms
                claimed.append((mid, dict(meta["fields"])))
        return ("0-0", claimed, [])

    def xrange(self, name: str, min: str = "-", max: str = "+", count: int | None = None):
        entries = list(self.streams.get(name, []))
        if count is not None:
            entries = entries[:count]
        return entries

    def xlen(self, name: str) -> int:
        return len(self.streams.get(name, []))

    def xpending(self, name: str, groupname: str) -> dict:
        group = self.stream_groups.get(name, {}).get(groupname)
        return {"pending": len(group["pending"]) if group else 0}

    @property
    def connection_pool(self):
        return MagicMock(connection_kwargs={"db": 0})


def _truncate_all_tables():
    with test_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE knowledge_chunks, knowledge_documents, episodic_memories, artifacts, "
                "agent_run_events, approval_requests, idempotency_keys, policy_decisions, "
                "agent_runs, user_skills, skills, users, tenants RESTART IDENTITY CASCADE"
            )
        )
        # Clean LangGraph checkpoint state between tests while preserving checkpoint_migrations
        existing_cp_tables = [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' "
                    "AND tablename IN ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes')"
                )
            ).fetchall()
        ]
        if existing_cp_tables:
            conn.execute(
                text(
                    f"TRUNCATE TABLE {', '.join(existing_cp_tables)} RESTART IDENTITY CASCADE"
                )
            )
    try:
        from api.agent import CONVERSATIONS

        CONVERSATIONS.clear()
    except Exception:
        pass


@pytest.fixture(scope="session", autouse=True)
def verify_postgres_schema():
    """Verify PostgreSQL connectivity and ensure tables exist (Alembic-compatible)."""
    with test_engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    # create_all never ALTERs an existing table: if a reused test DB predates a model change
    # (e.g. Sprint 6 approval_requests.source), rebuild the ORM-owned tables from the models.
    from sqlalchemy import inspect as sa_inspect

    inspector = sa_inspect(test_engine)
    existing = set(inspector.get_table_names())
    drifted = [
        t.name for t in Base.metadata.sorted_tables
        if t.name in existing and {c["name"] for c in inspector.get_columns(t.name)} != set(t.columns.keys())
    ]
    if drifted:
        Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    from services.hybrid_retriever import reset_pgvector_cache

    reset_pgvector_cache()
    yield


@pytest.fixture(scope="function")
def db_session():
    """Provide a clean PostgreSQL session per test."""
    _truncate_all_tables()
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
        _truncate_all_tables()


@pytest.fixture(scope="function")
def mock_redis(mocker):
    """Provide an in-memory Redis double wired across all Redis factories."""
    fake = InMemoryFakeRedis()
    mocker.patch("redis.from_url", return_value=fake)
    mocker.patch("services.market_profiling_service.get_redis_client", return_value=fake)
    mocker.patch("api.ideas.get_redis", return_value=fake)
    mocker.patch("api.roadmap.get_redis", return_value=fake)
    mocker.patch("api.market_profile.get_redis", return_value=fake)
    mocker.patch("api.agent.get_redis", return_value=fake)
    try:
        import api.validation as val_mod

        val_mod.MCP_SERVICE.redis = fake
    except Exception:
        pass
    return fake


@pytest.fixture(scope="function")
def mock_external_apis(mocker):
    """Ensure zero external network calls (air-gapped MOCK ModelGateway, Trends, GitHub)."""
    from config import settings
    from services.model_gateway import reset_model_gateway

    settings.LLM_PROVIDER = "mock"
    settings.ALLOW_REMOTE_PUBLIC_LLM = False
    settings.EMBEDDING_MODE = "lexical"
    gw = reset_model_gateway(settings)

    # Prevent real Google Trends network calls
    mock_trends = MagicMock()
    mock_trends.interest_over_time.return_value = MagicMock(empty=True, columns=[])
    mocker.patch("services.market_profiling_service.get_trends_client", return_value=mock_trends)

    # Mock GitHub HTTP requests
    mocker.patch("httpx.AsyncClient.get", return_value=MagicMock(status_code=200, json=lambda: {}))
    return gw


@pytest.fixture(scope="function")
def client(db_session, mock_redis, mock_external_apis):
    """FastAPI TestClient wired to the PostgreSQL test session."""
    from main import create_application

    app = create_application()

    def override_get_sync_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_sync_db] = override_get_sync_db
    app.dependency_overrides[get_db] = override_get_sync_db

    with TestClient(app) as c:
        yield c


def _seed_user(
    db_session,
    *,
    email: str,
    name: str,
    role: str = "founder",
    tenant: Tenant | None = None,
    password: str = "StrongPass123!",
) -> tuple[User, str, str]:
    if tenant is None:
        tenant = Tenant(
            id=str(uuid.uuid4()),
            name=f"{name}'s Workspace",
            slug=f"ws-{uuid.uuid4().hex[:10]}",
        )
        db_session.add(tenant)
        db_session.flush()

    user = User(
        tenant_id=tenant.id,
        role=role,
        is_active=True,
        name=name,
        email=email,
        hashed_password=AuthService.get_password_hash(password),
        location="San Francisco",
        interest="Fintech",
        personality="Technical Founder",
        commitment_level=0.9,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    access = AuthService.create_access_token(
        subject=user.id, tenant_id=user.tenant_id, role=user.role
    )
    refresh = AuthService.create_refresh_token(
        subject=user.id, tenant_id=user.tenant_id, role=user.role
    )
    return user, access, refresh


@pytest.fixture(scope="function")
def founder_auth(db_session):
    """Seed Tenant A founder and return dict with user, tenant_id, token, headers."""
    user, access, refresh = _seed_user(
        db_session, email="founder.a@example.com", name="Founder A", role="founder"
    )
    return {
        "user": user,
        "tenant_id": user.tenant_id,
        "access_token": access,
        "refresh_token": refresh,
        "headers": {"Authorization": f"Bearer {access}"},
    }


@pytest.fixture(scope="function")
def other_tenant_auth(db_session):
    """Seed Tenant B founder in a completely separate workspace."""
    user, access, refresh = _seed_user(
        db_session, email="founder.b@example.com", name="Founder B", role="founder"
    )
    return {
        "user": user,
        "tenant_id": user.tenant_id,
        "access_token": access,
        "refresh_token": refresh,
        "headers": {"Authorization": f"Bearer {access}"},
    }


@pytest.fixture(scope="function")
def admin_auth(db_session, founder_auth):
    """Seed an admin user inside Tenant A."""
    tenant = db_session.get(Tenant, founder_auth["tenant_id"])
    user, access, refresh = _seed_user(
        db_session,
        email="admin.a@example.com",
        name="Admin A",
        role="admin",
        tenant=tenant,
    )
    return {
        "user": user,
        "tenant_id": user.tenant_id,
        "access_token": access,
        "refresh_token": refresh,
        "headers": {"Authorization": f"Bearer {access}"},
    }
