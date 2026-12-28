"""
Tier-2 Episodic Memory Store (PostgreSQL, Strictly Tenant-Scoped)
=================================================================
Stores verified task outcomes, founder preferences, and feedback corrections in
`episodic_memories`, and recalls them through the same hybrid pipeline as semantic
knowledge (FTS + dense + RRF + rerank).

Governance:
- Every read/write/delete is filtered by `tenant_id` (fail-closed on empty tenant).
- Writes are scanned for indirect prompt injection; flagged memories are quarantined
  and never recalled.
- Identical summaries within a tenant are deduplicated by SHA-256.
- `ttl_seconds` sets `expires_at`; expired rows are excluded from recall and removed
  by `purge_expired()`. `delete()` is a hard user-correction purge.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from services.hybrid_retriever import (
    HybridRetriever,
    RetrievedChunk,
    SearchMode,
    sha256_text,
    sync_pgvector_embeddings,
)
from services.prompt_injection import scan_for_prompt_injection
from services.retrieval_providers import EmbeddingProvider, get_embedding_provider

MemoryType = Literal["task_outcome", "founder_preference", "feedback"]

MAX_SUMMARY_CHARS = 4000


def _require_tenant(tenant_id: Optional[str]) -> str:
    tid = (tenant_id or "").strip()
    if not tid:
        raise ValueError("tenant_id is required for episodic memory operations (fail-closed)")
    return tid


class EpisodicMemoryRecord(BaseModel):
    id: str
    tenant_id: str
    user_id: Optional[int] = None
    run_id: Optional[str] = None
    memory_type: str
    summary: str
    content_sha256: str
    injection_flag: bool = False
    quarantined: bool = False
    deduplicated: bool = False
    expires_at: Optional[datetime] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    model_config = ConfigDict(extra="forbid")


class EpisodicMemoryStore:
    """Tenant-scoped episodic memory with hybrid recall, quarantine, TTL and purge."""

    def __init__(
        self,
        *,
        embedder: Optional[EmbeddingProvider] = None,
        retriever: Optional[HybridRetriever] = None,
    ) -> None:
        self.embedder = embedder or get_embedding_provider()
        self.retriever = retriever or HybridRetriever(embedder=self.embedder)

    # ------------------------------------------------------------------ write

    def remember(
        self,
        db: Session,
        *,
        tenant_id: str,
        summary: str,
        memory_type: MemoryType = "task_outcome",
        user_id: Optional[int] = None,
        run_id: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> EpisodicMemoryRecord:
        tid = _require_tenant(tenant_id)
        body = (summary or "").strip()[:MAX_SUMMARY_CHARS]
        if not body:
            raise ValueError("summary must be non-empty")
        sha = sha256_text(body)

        existing = db.execute(
            text(
                "SELECT id, tenant_id, user_id, run_id, memory_type, summary, content_sha256, "
                "injection_flag, quarantined, expires_at, memory_metadata FROM episodic_memories "
                "WHERE tenant_id = :tid AND content_sha256 = :sha "
                "AND (expires_at IS NULL OR expires_at > NOW()) LIMIT 1"
            ),
            {"tid": tid, "sha": sha},
        ).mappings().fetchone()
        if existing is not None:
            return self._to_record(existing, deduplicated=True)

        scan = scan_for_prompt_injection(body)
        expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds)) if ttl_seconds else None
        )
        mem_id = str(uuid.uuid4())
        meta = {
            **(metadata or {}),
            "injection_reasons": scan.reasons,
            "injection_score": scan.score,
        }
        row = db.execute(
            text(
                """
                INSERT INTO episodic_memories (
                    id, tenant_id, user_id, run_id, memory_type, summary, content_sha256, embedding,
                    injection_flag, quarantined, memory_metadata, expires_at, created_at
                ) VALUES (
                    :id, :tid, :user_id, :run_id, :memory_type, :summary, :sha,
                    CAST(:embedding AS double precision[]), :flag, :flag,
                    CAST(:meta AS jsonb), :expires_at, NOW()
                )
                RETURNING id, tenant_id, user_id, run_id, memory_type, summary, content_sha256,
                          injection_flag, quarantined, expires_at, memory_metadata
                """
            ),
            {
                "id": mem_id,
                "tid": tid,
                "user_id": user_id,
                "run_id": run_id,
                "memory_type": memory_type,
                "summary": body,
                "sha": sha,
                "embedding": self.embedder.embed(body),
                "flag": scan.flagged,
                "meta": json.dumps(meta, default=str),
                "expires_at": expires_at,
            },
        ).mappings().one()
        sync_pgvector_embeddings(db, "episodic_memories", [mem_id])
        db.commit()
        return self._to_record(row)

    # ------------------------------------------------------------------ read

    def recall(
        self,
        db: Session,
        *,
        tenant_id: str,
        query: str,
        k: int = 5,
        mode: SearchMode = "hybrid",
    ) -> List[RetrievedChunk]:
        return self.retriever.search_episodic(
            db, tenant_id=_require_tenant(tenant_id), query=query, k=k, mode=mode
        )

    def list(
        self,
        db: Session,
        *,
        tenant_id: str,
        user_id: Optional[int] = None,
        include_quarantined: bool = False,
        limit: int = 50,
    ) -> List[EpisodicMemoryRecord]:
        tid = _require_tenant(tenant_id)
        clauses = ["tenant_id = :tid", "(expires_at IS NULL OR expires_at > NOW())"]
        params: Dict[str, Any] = {"tid": tid, "limit": max(1, min(int(limit), 500))}
        if user_id is not None:
            clauses.append("user_id = :uid")
            params["uid"] = user_id
        if not include_quarantined:
            clauses.append("quarantined = FALSE")
        rows = db.execute(
            text(
                "SELECT id, tenant_id, user_id, run_id, memory_type, summary, content_sha256, "
                "injection_flag, quarantined, expires_at, memory_metadata FROM episodic_memories "
                f"WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, id ASC LIMIT :limit"
            ),
            params,
        ).mappings().fetchall()
        return [self._to_record(r) for r in rows]

    def get(self, db: Session, *, tenant_id: str, memory_id: str) -> Optional[EpisodicMemoryRecord]:
        row = db.execute(
            text(
                "SELECT id, tenant_id, user_id, run_id, memory_type, summary, content_sha256, "
                "injection_flag, quarantined, expires_at, memory_metadata FROM episodic_memories "
                "WHERE id = :id AND tenant_id = :tid"
            ),
            {"id": memory_id, "tid": _require_tenant(tenant_id)},
        ).mappings().fetchone()
        return self._to_record(row) if row is not None else None

    # ------------------------------------------------------------------ governance

    def delete(
        self,
        db: Session,
        *,
        tenant_id: str,
        memory_id: str,
        user_id: Optional[int] = None,
    ) -> bool:
        """Hard-delete one memory. When `user_id` is given, only that user's memories match."""
        params: Dict[str, Any] = {"id": memory_id, "tid": _require_tenant(tenant_id)}
        owner_clause = ""
        if user_id is not None:
            owner_clause = " AND user_id = :uid"
            params["uid"] = user_id
        row = db.execute(
            text(
                f"DELETE FROM episodic_memories WHERE id = :id AND tenant_id = :tid{owner_clause} RETURNING id"
            ),
            params,
        ).fetchone()
        db.commit()
        return row is not None

    def purge_expired(self, db: Session, *, tenant_id: Optional[str] = None) -> int:
        scope = ""
        params: Dict[str, Any] = {}
        if tenant_id is not None:
            scope = " AND tenant_id = :tid"
            params["tid"] = _require_tenant(tenant_id)
        rows = db.execute(
            text(
                "DELETE FROM episodic_memories WHERE expires_at IS NOT NULL AND expires_at <= NOW()"
                f"{scope} RETURNING id"
            ),
            params,
        ).fetchall()
        db.commit()
        return len(rows)

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _to_record(row: Any, *, deduplicated: bool = False) -> EpisodicMemoryRecord:
        meta = row["memory_metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        return EpisodicMemoryRecord(
            id=row["id"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            run_id=row["run_id"],
            memory_type=row["memory_type"],
            summary=row["summary"],
            content_sha256=row["content_sha256"],
            injection_flag=bool(row["injection_flag"]),
            quarantined=bool(row["quarantined"]),
            deduplicated=deduplicated,
            expires_at=row["expires_at"],
            metadata=meta or {},
        )
