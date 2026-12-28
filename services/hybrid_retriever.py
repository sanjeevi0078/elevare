"""
PostgreSQL Hybrid Retrieval Engine (FTS + Dense + RRF + Rerank), Strictly Tenant-Scoped
=======================================================================================
Pipeline (`mode="hybrid"`):
  1. Lexical: `content_tsv @@ to_tsquery('english', 't1 | t2 | ...')` ranked by `ts_rank_cd` (GIN index)
  2. Dense: pgvector HNSW cosine (`embedding_vec <=> query`) when installed, else exact
     `DOUBLE PRECISION[]` dot-product over L2-normalized vectors computed in SQL
  3. Reciprocal Rank Fusion: `score = 1/(k + rank_lex) + 1/(k + rank_dense)`
  4. Rerank stage (`RerankerProvider`) blended with normalized RRF

Every query filters `tenant_id = :tenant_id AND quarantined = FALSE AND (expires_at IS NULL OR expires_at > NOW())`.
`mode="lexical"` / `mode="dense"` expose the naive single-mode baselines for benchmarking.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from config import settings
from services.prompt_injection import CitationVerificationResult, verify_citations
from services.retrieval_providers import (
    EmbeddingProvider,
    RerankerProvider,
    get_embedding_provider,
    get_reranker,
    tokenize,
)

SearchMode = Literal["hybrid", "lexical", "dense"]

_PGVECTOR_CACHE: Dict[str, bool] = {}


def sha256_text(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _bind_key(db: Session) -> str:
    bind = db.get_bind()
    return str(getattr(bind, "url", bind))


def pgvector_columns_available(db: Session, table: str = "knowledge_chunks") -> bool:
    """Detect (and cache per engine + table) whether pgvector `embedding_vec` is usable."""
    key = f"{_bind_key(db)}::{table}"
    if key in _PGVECTOR_CACHE:
        return _PGVECTOR_CACHE[key]
    row = db.execute(
        text(
            """
            SELECT
                EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') AS has_ext,
                EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = :table AND column_name = 'embedding_vec'
                ) AS has_col
            """
        ),
        {"table": table},
    ).mappings().one()
    available = bool(row["has_ext"] and row["has_col"])
    if available:
        _assert_pgvector_dimension(db, table)
    _PGVECTOR_CACHE[key] = available
    return available


class EmbeddingDimensionMismatchError(RuntimeError):
    """EMBEDDING_DIM differs from the pgvector column width; a schema migration is required."""


def _assert_pgvector_dimension(db: Session, table: str) -> None:
    """Fail closed when `settings.EMBEDDING_DIM` != the `vector(n)` width of `embedding_vec`."""
    column_dim = db.execute(
        text(
            """
            SELECT a.atttypmod FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND c.relname = :table
              AND a.attname = 'embedding_vec' AND NOT a.attisdropped
            """
        ),
        {"table": table},
    ).scalar()
    # pgvector stores the declared dimension directly in atttypmod (-1 == unconstrained)
    if column_dim is not None and int(column_dim) > 0 and int(column_dim) != settings.EMBEDDING_DIM:
        raise EmbeddingDimensionMismatchError(
            f"{table}.embedding_vec is vector({column_dim}) but EMBEDDING_DIM={settings.EMBEDDING_DIM}. "
            "Add an Alembic migration altering the column width, rebuild its HNSW index, and re-embed "
            "existing rows (see the EMBEDDING_DIM note in config.py)."
        )


def reset_pgvector_cache() -> None:
    _PGVECTOR_CACHE.clear()


def sync_pgvector_embeddings(db: Session, table: str, ids: Sequence[str]) -> None:
    """Dual-write: mirror `embedding` (DOUBLE PRECISION[]) into pgvector `embedding_vec` when available."""
    if not ids or not pgvector_columns_available(db, table):
        return
    db.execute(
        text(
            f"UPDATE {table} SET embedding_vec = CAST(embedding AS vector) "
            f"WHERE id = ANY(:ids) AND embedding_vec IS NULL"
        ),
        {"ids": list(ids)},
    )


def build_or_tsquery(query: str) -> str:
    """Build a safe OR-joined tsquery string (only `[a-z0-9]` lexemes, no operators injected)."""
    terms = [re.sub(r"[^a-z0-9]", "", t) for t in tokenize(query)]
    terms = [t for t in dict.fromkeys(terms) if t]
    return " | ".join(terms[:32])


class RetrievedChunk(BaseModel):
    """Retrieved record with immutable citation provenance."""

    citation_id: str
    document_id: str
    chunk_index: int
    content_sha256: str
    source: str
    content: str
    tenant_id: str
    injection_flag: bool = False
    quarantined: bool = False
    score: float = 0.0
    lexical_rank: Optional[int] = None
    dense_rank: Optional[int] = None
    rrf_score: float = 0.0
    rerank_score: float = 0.0
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class _TableSpec:
    table: str
    content_col: str
    select_sql: str


_KNOWLEDGE = _TableSpec(
    table="knowledge_chunks",
    content_col="content",
    select_sql=(
        "SELECT id, citation_id, document_id, chunk_index, content_sha256, source_name AS source, "
        "content, tenant_id, injection_flag, quarantined FROM knowledge_chunks"
    ),
)

_EPISODIC = _TableSpec(
    table="episodic_memories",
    content_col="summary",
    select_sql=(
        "SELECT id, id AS citation_id, COALESCE(run_id, id) AS document_id, 0 AS chunk_index, "
        "content_sha256, memory_type AS source, summary AS content, tenant_id, injection_flag, quarantined "
        "FROM episodic_memories"
    ),
)

_ACTIVE_FILTER = (
    "tenant_id = :tenant_id AND quarantined = FALSE "
    "AND (expires_at IS NULL OR expires_at > NOW())"
)


class HybridRetriever:
    """Tenant-scoped hybrid retriever over knowledge chunks and episodic memories."""

    def __init__(
        self,
        *,
        embedder: Optional[EmbeddingProvider] = None,
        reranker: Optional[RerankerProvider] = None,
        rrf_k: Optional[int] = None,
        candidate_pool: int = 30,
        rerank_weight: float = 0.65,
    ) -> None:
        self.embedder = embedder or get_embedding_provider()
        self.reranker = reranker or get_reranker()
        self.rrf_k = int(rrf_k or settings.HYBRID_RRF_K)
        self.candidate_pool = candidate_pool
        self.rerank_weight = rerank_weight

    # ---------------------------------------------------------------- stages

    def _lexical_ranked(self, db: Session, spec: _TableSpec, tenant_id: str, query: str, limit: int) -> List[str]:
        tsq = build_or_tsquery(query)
        if not tsq:
            return []
        rows = db.execute(
            text(
                f"""
                SELECT id, ts_rank_cd(content_tsv, to_tsquery('english', :tsq)) AS score
                FROM {spec.table}
                WHERE {_ACTIVE_FILTER}
                  AND content_tsv @@ to_tsquery('english', :tsq)
                ORDER BY score DESC, id ASC
                LIMIT :limit
                """
            ),
            {"tenant_id": tenant_id, "tsq": tsq, "limit": limit},
        ).fetchall()
        return [r[0] for r in rows]

    def _dense_ranked(self, db: Session, spec: _TableSpec, tenant_id: str, query: str, limit: int) -> List[str]:
        qvec = self.embedder.embed(query)
        if not any(qvec):
            return []
        if pgvector_columns_available(db, spec.table):
            rows = db.execute(
                text(
                    f"""
                    SELECT id, 1 - (embedding_vec <=> CAST(:qvec AS vector)) AS score
                    FROM {spec.table}
                    WHERE {_ACTIVE_FILTER} AND embedding_vec IS NOT NULL
                    ORDER BY embedding_vec <=> CAST(:qvec AS vector) ASC, id ASC
                    LIMIT :limit
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "qvec": "[" + ",".join(f"{v:.8f}" for v in qvec) + "]",
                    "limit": limit,
                },
            ).fetchall()
        else:
            rows = db.execute(
                text(
                    f"""
                    SELECT id, (
                        SELECT COALESCE(SUM(a * b), 0)
                        FROM unnest(embedding, CAST(:qvec AS double precision[])) AS t(a, b)
                    ) AS score
                    FROM {spec.table}
                    WHERE {_ACTIVE_FILTER}
                    ORDER BY score DESC, id ASC
                    LIMIT :limit
                    """
                ),
                {"tenant_id": tenant_id, "qvec": qvec, "limit": limit},
            ).fetchall()
        return [r[0] for r in rows if r[1] is not None and float(r[1]) > 0.0]

    def _hydrate(self, db: Session, spec: _TableSpec, tenant_id: str, ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        if not ids:
            return {}
        rows = db.execute(
            text(f"{spec.select_sql} WHERE tenant_id = :tenant_id AND id = ANY(:ids)"),
            {"tenant_id": tenant_id, "ids": list(ids)},
        ).mappings().fetchall()
        return {r["id"]: dict(r) for r in rows}

    # ---------------------------------------------------------------- search

    def _search(
        self,
        db: Session,
        spec: _TableSpec,
        *,
        tenant_id: str,
        query: str,
        k: int,
        mode: SearchMode,
    ) -> List[RetrievedChunk]:
        if not tenant_id or not (query or "").strip():
            return []
        pool = max(self.candidate_pool, k)

        lex_ids = self._lexical_ranked(db, spec, tenant_id, query, pool) if mode in ("hybrid", "lexical") else []
        dense_ids = self._dense_ranked(db, spec, tenant_id, query, pool) if mode in ("hybrid", "dense") else []
        lex_rank = {cid: i + 1 for i, cid in enumerate(lex_ids)}
        dense_rank = {cid: i + 1 for i, cid in enumerate(dense_ids)}

        if mode == "lexical":
            ordered = lex_ids[:k]
            scores = {cid: 1.0 / (self.rrf_k + lex_rank[cid]) for cid in ordered}
        elif mode == "dense":
            ordered = dense_ids[:k]
            scores = {cid: 1.0 / (self.rrf_k + dense_rank[cid]) for cid in ordered}
        else:
            union = list(dict.fromkeys(lex_ids + dense_ids))
            rrf = {
                cid: (1.0 / (self.rrf_k + lex_rank[cid]) if cid in lex_rank else 0.0)
                + (1.0 / (self.rrf_k + dense_rank[cid]) if cid in dense_rank else 0.0)
                for cid in union
            }
            rows = self._hydrate(db, spec, tenant_id, union)
            union = [cid for cid in union if cid in rows]
            rerank_raw = self.reranker.rerank(query, [rows[cid]["content"] for cid in union]) if union else []
            max_rr = max(rerank_raw) if rerank_raw and max(rerank_raw) > 0 else 1.0
            max_rrf = max(rrf.values()) if rrf else 1.0
            rerank_map = {cid: rerank_raw[i] for i, cid in enumerate(union)}
            scores = {
                cid: self.rerank_weight * (rerank_map[cid] / max_rr)
                + (1.0 - self.rerank_weight) * (rrf[cid] / max_rrf)
                for cid in union
            }
            ordered = sorted(union, key=lambda c: (-scores[c], c))[:k]
            return [
                RetrievedChunk(
                    **{kk: vv for kk, vv in rows[cid].items() if kk != "id"},
                    score=round(scores[cid], 6),
                    lexical_rank=lex_rank.get(cid),
                    dense_rank=dense_rank.get(cid),
                    rrf_score=round(rrf[cid], 6),
                    rerank_score=round(rerank_map[cid], 6),
                )
                for cid in ordered
            ]

        rows = self._hydrate(db, spec, tenant_id, ordered)
        return [
            RetrievedChunk(
                **{kk: vv for kk, vv in rows[cid].items() if kk != "id"},
                score=round(scores[cid], 6),
                lexical_rank=lex_rank.get(cid),
                dense_rank=dense_rank.get(cid),
                rrf_score=round(scores[cid], 6),
            )
            for cid in ordered
            if cid in rows
        ]

    def search_knowledge(
        self, db: Session, *, tenant_id: str, query: str, k: int = 5, mode: SearchMode = "hybrid"
    ) -> List[RetrievedChunk]:
        return self._search(db, _KNOWLEDGE, tenant_id=tenant_id, query=query, k=k, mode=mode)

    def search_episodic(
        self, db: Session, *, tenant_id: str, query: str, k: int = 5, mode: SearchMode = "hybrid"
    ) -> List[RetrievedChunk]:
        return self._search(db, _EPISODIC, tenant_id=tenant_id, query=query, k=k, mode=mode)


# =============================================================================
# CITATION VERIFICATION AGAINST POSTGRES (cross-tenant detection)
# =============================================================================


def verify_citations_against_db(
    db: Session,
    *,
    tenant_id: str,
    answer: str,
    allowed_citation_ids: Sequence[str],
    require_citation: bool = False,
) -> CitationVerificationResult:
    """Verify citations, attributing unknown ids to their owning tenant (never leaking content)."""
    from services.prompt_injection import extract_citation_ids

    cited = extract_citation_ids(answer)
    unknown = [c for c in cited if c not in set(allowed_citation_ids)]
    owners: Dict[str, str] = {}
    if unknown:
        rows = db.execute(
            text("SELECT citation_id, tenant_id FROM knowledge_chunks WHERE citation_id = ANY(:ids)"),
            {"ids": unknown},
        ).fetchall()
        owners = {r[0]: r[1] for r in rows}
    return verify_citations(
        answer,
        allowed_citation_ids,
        tenant_id=tenant_id,
        known_citation_tenants=owners,
        require_citation=require_citation,
    )


# =============================================================================
# RETRIEVAL METRICS
# =============================================================================


def compute_recall_at_k(retrieved_ids: Sequence[str], relevant_ids: Sequence[str], k: int = 5) -> float:
    relevant = set(relevant_ids)
    if not relevant:
        return 0.0
    return len(set(list(retrieved_ids)[:k]) & relevant) / len(relevant)


def compute_mrr(retrieved_ids: Sequence[str], relevant_ids: Sequence[str]) -> float:
    relevant = set(relevant_ids)
    for idx, cid in enumerate(retrieved_ids, start=1):
        if cid in relevant:
            return 1.0 / idx
    return 0.0


class RetrievalBenchmarkResult(BaseModel):
    mode: str
    recall_at_k: float = Field(..., ge=0.0, le=1.0)
    mrr: float = Field(..., ge=0.0, le=1.0)
    queries: int
    model_config = ConfigDict(extra="forbid")
