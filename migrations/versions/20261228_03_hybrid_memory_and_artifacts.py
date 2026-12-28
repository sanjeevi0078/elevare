"""Add PostgreSQL hybrid memory, knowledge chunks, episodic memory, and artifacts tables.

Revision ID: 20261228_03
Revises: 20261228_02
Create Date: 2026-12-29 00:25:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261228_03"
down_revision: Union[str, Sequence[str], None] = "20261228_02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(length=36),
            sa.ForeignKey("tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("source_name", sa.String(length=255), nullable=False),
        sa.Column("file_type", sa.String(length=32), nullable=False, server_default="text"),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="ACTIVE"),
        sa.Column("injection_flag", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "injection_reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "doc_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'QUARANTINED')",
            name="ck_knowledge_documents_status_valid",
        ),
    )
    op.create_index("ix_knowledge_documents_tenant_id", "knowledge_documents", ["tenant_id"])
    op.create_index(
        "ix_knowledge_documents_tenant_status", "knowledge_documents", ["tenant_id", "status"]
    )
    op.create_index(
        "ix_knowledge_documents_tenant_sha256",
        "knowledge_documents",
        ["tenant_id", "content_sha256"],
    )
    op.create_index("ix_knowledge_documents_expires_at", "knowledge_documents", ["expires_at"])

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.String(length=80), primary_key=True),
        sa.Column(
            "document_id",
            sa.String(length=64),
            sa.ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id",
            sa.String(length=36),
            sa.ForeignKey("tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("source_name", sa.String(length=255), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("citation_id", sa.String(length=128), nullable=False),
        sa.Column(
            "embedding",
            postgresql.ARRAY(postgresql.DOUBLE_PRECISION()),
            nullable=False,
        ),
        sa.Column(
            "content_tsv",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('english', coalesce(content, ''))", persisted=True),
            nullable=True,
        ),
        sa.Column("injection_flag", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("quarantined", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "chunk_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.UniqueConstraint(
            "tenant_id", "citation_id", name="uq_knowledge_chunks_tenant_citation"
        ),
    )
    op.create_index("ix_knowledge_chunks_document_id", "knowledge_chunks", ["document_id"])
    op.create_index("ix_knowledge_chunks_tenant_id", "knowledge_chunks", ["tenant_id"])
    op.create_index("ix_knowledge_chunks_citation_id", "knowledge_chunks", ["citation_id"])
    op.create_index(
        "ix_knowledge_chunks_tenant_doc", "knowledge_chunks", ["tenant_id", "document_id"]
    )
    op.create_index(
        "ix_knowledge_chunks_tenant_active", "knowledge_chunks", ["tenant_id", "quarantined"]
    )
    op.create_index("ix_knowledge_chunks_expires_at", "knowledge_chunks", ["expires_at"])
    op.create_index(
        "ix_knowledge_chunks_content_tsv",
        "knowledge_chunks",
        ["content_tsv"],
        postgresql_using="gin",
    )

    op.create_table(
        "episodic_memories",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(length=36),
            sa.ForeignKey("tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("run_id", sa.String(length=36), nullable=True),
        sa.Column("memory_type", sa.String(length=32), nullable=False, server_default="task_outcome"),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "embedding",
            postgresql.ARRAY(postgresql.DOUBLE_PRECISION()),
            nullable=False,
        ),
        sa.Column(
            "content_tsv",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('english', coalesce(summary, ''))", persisted=True),
            nullable=True,
        ),
        sa.Column("injection_flag", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("quarantined", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "memory_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "memory_type IN ('task_outcome', 'founder_preference', 'feedback')",
            name="ck_episodic_memories_type_valid",
        ),
    )
    op.create_index("ix_episodic_memories_tenant_id", "episodic_memories", ["tenant_id"])
    op.create_index("ix_episodic_memories_user_id", "episodic_memories", ["user_id"])
    op.create_index("ix_episodic_memories_run_id", "episodic_memories", ["run_id"])
    op.create_index(
        "ix_episodic_memories_tenant_active", "episodic_memories", ["tenant_id", "quarantined"]
    )
    op.create_index("ix_episodic_memories_expires_at", "episodic_memories", ["expires_at"])
    op.create_index(
        "ix_episodic_memories_content_tsv",
        "episodic_memories",
        ["content_tsv"],
        postgresql_using="gin",
    )

    op.create_table(
        "artifacts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(length=36),
            sa.ForeignKey("tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("run_id", sa.String(length=36), nullable=True),
        sa.Column(
            "artifact_type", sa.String(length=32), nullable=False, server_default="tool_output"
        ),
        sa.Column(
            "content_type",
            sa.String(length=64),
            nullable=False,
            server_default="application/json",
        ),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("preview", sa.Text(), nullable=False),
        sa.Column("payload_text", sa.Text(), nullable=False),
        sa.Column(
            "artifact_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "artifact_type IN ('tool_output', 'report', 'document', 'context_blob')",
            name="ck_artifacts_type_valid",
        ),
    )
    op.create_index("ix_artifacts_tenant_id", "artifacts", ["tenant_id"])
    op.create_index("ix_artifacts_tenant_sha256", "artifacts", ["tenant_id", "content_sha256"])
    op.create_index("ix_artifacts_tenant_run", "artifacts", ["tenant_id", "run_id"])
    op.create_index("ix_artifacts_expires_at", "artifacts", ["expires_at"])

    # Enable native pgvector HNSW columns when the extension is installed (Docker/CI pgvector image);
    # gracefully keep DOUBLE PRECISION[] cosine fallback on bare local PostgreSQL without pgvector.
    # The width 384 is frozen here on purpose (== config.PGVECTOR_SCHEMA_DIM). Changing
    # EMBEDDING_DIM later needs a NEW migration, never an edit to this one.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
                CREATE EXTENSION IF NOT EXISTS vector;
                ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS embedding_vec vector(384);
                CREATE INDEX IF NOT EXISTS ix_knowledge_chunks_embedding_hnsw
                    ON knowledge_chunks USING hnsw (embedding_vec vector_cosine_ops);
                ALTER TABLE episodic_memories ADD COLUMN IF NOT EXISTS embedding_vec vector(384);
                CREATE INDEX IF NOT EXISTS ix_episodic_memories_embedding_hnsw
                    ON episodic_memories USING hnsw (embedding_vec vector_cosine_ops);
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_table("artifacts")
    op.drop_table("episodic_memories")
    op.drop_table("knowledge_chunks")
    op.drop_table("knowledge_documents")
