"""
Admin API - Knowledge Base Management (Admin RBAC + Tenant Scoped)

All endpoints strictly require `role == "admin"` via `require_role("admin")`.
Uploads enforce `settings.UPLOAD_MAX_SIZE_MB` and tag ingested chunks with
`principal.tenant_id`.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from config import settings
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


# ============================================================================
# DEPENDENCIES
# ============================================================================

def get_knowledge_service() -> KnowledgeBaseService:
    """Dependency to get the knowledge base service singleton."""
    return KnowledgeBaseService()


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
        request.query,
        request.n_results,
        filter_metadata={"tenant_id": principal.tenant_id},
    )


@router.get("/query", response_model=QueryResult)
async def query_knowledge_get(
    q: str = Query(..., min_length=3, max_length=1000, description="Search query"),
    n: int = Query(default=3, ge=1, le=10, description="Number of results"),
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
) -> QueryResult:
    """Query the admin's tenant-scoped knowledge base (GET)."""
    return service.query_knowledge(
        q, n, filter_metadata={"tenant_id": principal.tenant_id}
    )


@router.get("/stats")
async def get_knowledge_stats(
    _principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Get statistics about the knowledge base (admin only)."""
    stats = service.get_stats()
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
        raise HTTPException(status_code=500, detail="Failed to delete document")
    return {"success": True, "message": f"Document {document_id} deleted"}


@router.delete("/clear")
async def clear_knowledge_base(
    confirm: bool = Query(False, description="Set to true to confirm deletion"),
    principal: Principal = Depends(require_role("admin")),
    service: KnowledgeBaseService = Depends(get_knowledge_service),
):
    """Clear all documents from the knowledge base (admin only, destructive)."""
    if not confirm:
        raise HTTPException(
            status_code=400,
            detail="Add ?confirm=true to confirm deletion of all documents",
        )

    logger.warning(f"⚠️ Admin {principal.user_id} clearing knowledge base (tenant={principal.tenant_id})")
    success = service.clear_all()
    if not success:
        raise HTTPException(status_code=500, detail="Failed to clear knowledge base")

    return {"success": True, "message": "Knowledge base cleared"}


@router.get("/health")
async def admin_health(
    _principal: Principal = Depends(require_role("admin")),
):
    """Health check for admin endpoints (admin only)."""
    return {
        "status": "healthy",
        "service": "knowledge_base",
        "pdf_support": True,
    }
