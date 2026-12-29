"""
Admin API - Knowledge Base Management (Admin RBAC + Tenant Scoped)

All endpoints strictly require `role == "admin"` via `require_role("admin")`.
Uploads enforce `settings.UPLOAD_MAX_SIZE_MB` and tag ingested chunks with
`principal.tenant_id`. Storage is PostgreSQL hybrid memory (tsvector + dense
embeddings); every read, delete, quarantine toggle and purge is tenant-scoped, and
`clear` can only ever wipe the caller's own tenant.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from config import settings
from db.database import get_sync_db
from security import Principal, require_role
from services.knowledge_base import IngestionResult, KnowledgeBaseService, QueryResult

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["Admin - Knowledge Base"])


# ============================================================================
# REQUEST/RESPONSE MODELS
# ============================================================================

class TextIngestionRequest(BaseModel):
    """Request body for text ingestion."""

    text: str = Field(..., min_length=10, max_length=200_000, description="Raw text content to ingest")
    source_name: str = Field(default="manual_input", max_length=200, description="Name for the source")
    model_config = ConfigDict(extra="forbid")


class DeleteDocumentRequest(BaseModel):
    """Request to delete a document by ID."""

    document_id: str = Field(..., min_length=1, max_length=128)
    model_config = ConfigDict(extra="forbid")


class KnowledgeQueryRequest(BaseModel):
    """Request body for knowledge base query."""

    query: str = Field(..., min_length=3, max_length=1000, description="Search query")
    n_results: int = Field(default=3, ge=1, le=10, description="Number of results")
    model_config = ConfigDict(extra="forbid")


class QuarantineRequest(BaseModel):
    """Toggle quarantine for a document and all of its chunks."""

    quarantined: bool = Field(..., description="True to quarantine, False to release")
    model_config = ConfigDict(extra="forbid")


# ============================================================================
# DEPENDENCIES
# ============================================================================

def get_knowledge_service(db: Session = Depends(get_sync_db)) -> KnowledgeBaseService:
    """Request-scoped knowledge base service bound to the request's PostgreSQL session."""
    return KnowledgeBaseService(db)


# ============================================================================
# ENDPOINTS (ALL ADMIN-ONLY)
# ============================================================================

@router.post("/ingest", response_model=IngestionResult)
async def ingest_document(
    file: UploadFile = File(..., description="PDF, TXT, or MD file to ingest"),
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
) -> IngestionResult:
    """Upload and ingest a document scoped to the admin's tenant workspace."""
    max_bytes = settings.UPLOAD_MAX_SIZE_MB * 1024 * 1024
    raw = await file.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum allowed size of {settings.UPLOAD_MAX_SIZE_MB} MB",
        )
    await file.seek(0)

    logger.info(
        f"📥 Admin {principal.user_id} (tenant={principal.tenant_id}) uploading: {file.filename}"
    )

    result = await service.ingest_document(file, tenant_id=principal.tenant_id)
    if not result.success:
        logger.warning(f"Ingestion failed: {result.message}")
        raise HTTPException(status_code=400, detail=result.message)

    logger.info(f"✅ Ingested {result.chunks_created} chunks from {file.filename}")
    return result


@router.post("/ingest/text", response_model=IngestionResult)
async def ingest_text(
    request: TextIngestionRequest,
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
) -> IngestionResult:
    """Ingest raw text directly into the tenant's knowledge base."""
    result = service.ingest_text(
        request.text, request.source_name, tenant_id=principal.tenant_id
    )
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return result


@router.post("/query", response_model=QueryResult)
async def query_knowledge(
    request: KnowledgeQueryRequest,
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
) -> QueryResult:
    """Query the admin's tenant-scoped knowledge base."""
    return service.query_knowledge(
        request.query, request.n_results, tenant_id=principal.tenant_id
    )


@router.get("/query", response_model=QueryResult)
async def query_knowledge_get(
    q: str = Query(..., min_length=3, max_length=1000, description="Search query"),
    n: int = Query(default=3, ge=1, le=10, description="Number of results"),
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
) -> QueryResult:
    """Query the admin's tenant-scoped knowledge base (GET)."""
    return service.query_knowledge(q, n, tenant_id=principal.tenant_id)


@router.get("/chunks")
async def list_chunks(
    flagged: Optional[bool] = Query(default=None, description="filter on the ingest-time injection flag"),
    quarantined: Optional[bool] = Query(default=None, description="filter on quarantine status"),
    limit: int = Query(default=50, ge=1, le=100),
    principal: Principal = Depends(require_role("admin")),
    db: Session = Depends(get_sync_db),
) -> dict:
    """Provenance view for the operator console: citation ids, sources, injection flags and
    quarantine status of the admin's OWN tenant chunks (quarantined content is never returned)."""
    from sqlalchemy import select

    from models.memory_models import KnowledgeChunk

    stmt = (
        select(KnowledgeChunk)
        .where(KnowledgeChunk.tenant_id == principal.tenant_id)
        .order_by(KnowledgeChunk.created_at.desc(), KnowledgeChunk.chunk_index)
        .limit(limit)
    )
    if flagged is not None:
        stmt = stmt.where(KnowledgeChunk.injection_flag.is_(flagged))
    if quarantined is not None:
        stmt = stmt.where(KnowledgeChunk.quarantined.is_(quarantined))
    rows = db.scalars(stmt).all()
    return {
        "chunks": [
            {
                "citation_id": c.citation_id,
                "document_id": c.document_id,
                "source": c.source_name,
                "chunk_index": c.chunk_index,
                "injection_flag": bool(c.injection_flag),
                "quarantined": bool(c.quarantined),
                "expires_at": c.expires_at.isoformat() if c.expires_at else None,
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "excerpt": None if c.quarantined else c.content[:200],
            }
            for c in rows
        ],
        "limit": limit,
    }


@router.get("/stats")
async def get_knowledge_stats(
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Get statistics about the admin's tenant knowledge base (admin only)."""
    stats = service.get_stats(principal.tenant_id)
    return {
        "status": "healthy",
        "knowledge_base": stats,
    }


@router.delete("/document/{document_id}")
async def delete_document(
    document_id: str,
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Delete a document and all its chunks within the admin's tenant."""
    success = service.delete_document(document_id, tenant_id=principal.tenant_id)
    if not success:
        # Same response for "missing" and "owned by another tenant" (no existence oracle)
        raise HTTPException(status_code=404, detail="Document not found")
    return {"success": True, "message": f"Document {document_id} deleted"}


@router.post("/document/{document_id}/quarantine")
async def set_document_quarantine(
    document_id: str,
    request: QuarantineRequest,
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Quarantine (exclude from retrieval) or release a document within the admin's tenant."""
    ok = service.set_document_quarantine(
        document_id, tenant_id=principal.tenant_id, quarantined=request.quarantined
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Document not found")
    return {"success": True, "document_id": document_id, "quarantined": request.quarantined}


@router.post("/seed", response_model=list[IngestionResult])
async def seed_starter_corpus(
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Ingest the bundled startup playbooks into the admin's tenant (idempotent, content-addressed)."""
    return service.seed_starter_corpus(principal.tenant_id)


@router.post("/purge-expired")
async def purge_expired_knowledge(
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Hard-delete TTL-expired documents, chunks, episodic memories and artifacts for this tenant."""
    from services.artifact_store import ArtifactStore
    from services.memory_store import EpisodicMemoryStore

    result = service.purge_expired(principal.tenant_id)
    result["memories_purged"] = EpisodicMemoryStore(embedder=service.embedder).purge_expired(
        service.db, tenant_id=principal.tenant_id
    )
    result["artifacts_purged"] = ArtifactStore().purge_expired(
        service.db, tenant_id=principal.tenant_id
    )
    return result


@router.delete("/clear")
async def clear_knowledge_base(
    confirm: bool = Query(False, description="Set to true to confirm deletion"),
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Clear all documents from the admin's OWN tenant knowledge base (admin only, destructive)."""
    if not confirm:
        raise HTTPException(
            status_code=400,
            detail="Add ?confirm=true to confirm deletion of all documents",
        )

    logger.warning(f"⚠️ Admin {principal.user_id} clearing knowledge base (tenant={principal.tenant_id})")
    try:
        deleted = service.clear_all(principal.tenant_id)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    return {
        "success": True,
        "message": "Knowledge base cleared for tenant",
        "documents_deleted": deleted,
    }


@router.get("/health")
async def admin_health(
    _principal: Principal = Depends(require_role("admin")),
):
    """Health check for admin endpoints (admin only)."""
    return {
        "status": "healthy",
        "service": "knowledge_base",
        "storage": "postgresql_hybrid",
        "embedding_mode": settings.EMBEDDING_MODE,
        "reranker_mode": settings.RERANKER_MODE,
        "pdf_support": True,
    }
