"""
Tiered Memory Substrates, Hybrid Retrieval & Artifact Externalization Models
============================================================================
Strictly tenant-scoped PostgreSQL tables replacing ChromaDB completely:
- `knowledge_documents`: Document provenance, SHA-256 hash, injection quarantine, TTL
- `knowledge_chunks`: Semantic memory chunks with immutable `citation_id`,
  auto-generated `content_tsv` (`GENERATED ALWAYS AS (to_tsvector('english', ...)) STORED`)
  + GIN index, and `embedding` (`DOUBLE PRECISION[]`, mirrored to `pgvector` HNSW when installed)
- `episodic_memories`: Tenant-scoped task outcomes / preferences / feedback with hybrid search & TTL
- `artifacts`: Content-addressed SHA-256 externalized blobs with bounded previews for context engineering
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, DOUBLE_PRECISION, JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from db.database import Base


class KnowledgeDocument(Base):
    """Tenant-scoped ingested document metadata with prompt-injection governance & TTL."""

    __tablename__ = "knowledge_documents"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ACTIVE', 'QUARANTINED')",
            name="ck_knowledge_documents_status_valid",
        ),
        Index("ix_knowledge_documents_tenant_status", "tenant_id", "status"),
        Index("ix_knowledge_documents_tenant_sha256", "tenant_id", "content_sha256"),
        Index("ix_knowledge_documents_expires_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    source_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_type: Mapped[str] = mapped_column(String(32), nullable=False, default="text")
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ACTIVE", server_default="ACTIVE"
    )
    injection_flag: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    injection_reasons: Mapped[List[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    doc_metadata: Mapped[Dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )


class KnowledgeChunk(Base):
    """Semantic knowledge chunk supporting PostgreSQL GIN FTS + dense cosine / pgvector HNSW."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("tenant_id", "citation_id", name="uq_knowledge_chunks_tenant_citation"),
        Index("ix_knowledge_chunks_tenant_doc", "tenant_id", "document_id"),
        Index("ix_knowledge_chunks_tenant_active", "tenant_id", "quarantined"),
        Index("ix_knowledge_chunks_expires_at", "expires_at"),
        Index("ix_knowledge_chunks_content_tsv", "content_tsv", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(
        String(80), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    document_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    source_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    citation_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    embedding: Mapped[List[float]] = mapped_column(
        ARRAY(DOUBLE_PRECISION), nullable=False
    )
    content_tsv: Mapped[Optional[str]] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('english', coalesce(content, ''))", persisted=True),
        nullable=True,
    )
    injection_flag: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    quarantined: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    chunk_metadata: Mapped[Dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )


class EpisodicMemory(Base):
    """Tier-2 Episodic Memory storing tenant-scoped past task outcomes, preferences & feedback."""

    __tablename__ = "episodic_memories"
    __table_args__ = (
        CheckConstraint(
            "memory_type IN ('task_outcome', 'founder_preference', 'feedback')",
            name="ck_episodic_memories_type_valid",
        ),
        Index("ix_episodic_memories_tenant_active", "tenant_id", "quarantined"),
        Index("ix_episodic_memories_expires_at", "expires_at"),
        Index("ix_episodic_memories_content_tsv", "content_tsv", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    user_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    run_id: Mapped[Optional[str]] = mapped_column(String(36), index=True, nullable=True)
    memory_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="task_outcome", server_default="task_outcome"
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[List[float]] = mapped_column(
        ARRAY(DOUBLE_PRECISION), nullable=False
    )
    content_tsv: Mapped[Optional[str]] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('english', coalesce(summary, ''))", persisted=True),
        nullable=True,
    )
    injection_flag: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    quarantined: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    memory_metadata: Mapped[Dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ArtifactRecord(Base):
    """Content-addressed out-of-band artifact store keeping LLM working context slim."""

    __tablename__ = "artifacts"
    __table_args__ = (
        CheckConstraint(
            "artifact_type IN ('tool_output', 'report', 'document', 'context_blob')",
            name="ck_artifacts_type_valid",
        ),
        Index("ix_artifacts_tenant_sha256", "tenant_id", "content_sha256"),
        Index("ix_artifacts_tenant_run", "tenant_id", "run_id"),
        Index("ix_artifacts_expires_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    run_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    artifact_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="tool_output", server_default="tool_output"
    )
    content_type: Mapped[str] = mapped_column(
        String(64), nullable=False, default="application/json", server_default="application/json"
    )
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    preview: Mapped[str] = mapped_column(Text, nullable=False)
    payload_text: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_metadata: Mapped[Dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("CURRENT_TIMESTAMP"),
    )
