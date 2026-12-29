"""
Artifact Externalization Store (PostgreSQL, Content-Addressed, Tenant-Scoped)
=============================================================================
Large tool outputs, reports, and context blobs are stored out-of-band in the
`artifacts` table; the LLM working context only carries a compact pointer:

    [artifact:<id> sha256=<12 hex> bytes=<n> type=<content_type>] <bounded preview>

- Content-addressed per tenant: identical payloads reuse the same artifact row.
- Every read/delete is filtered by `tenant_id` (fail-closed on empty tenant), so a
  pointer leaked into another tenant's context can never be dereferenced there.
- `ttl_seconds` sets `expires_at`; `purge_expired()` removes stale artifacts.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.orm import Session

from config import settings
from services.hybrid_retriever import sha256_text

ArtifactType = Literal["tool_output", "report", "document", "context_blob"]

ARTIFACT_URI_PREFIX = "artifact://"
PDF_DATA_URI_PREFIX = "data:application/pdf;base64,"
DEFAULT_PREVIEW_CHARS = 280


def _require_tenant(tenant_id: Optional[str]) -> str:
    tid = (tenant_id or "").strip()
    if not tid:
        raise ValueError("tenant_id is required for artifact operations (fail-closed)")
    return tid


def serialize_payload(payload: Union[str, bytes, Dict[str, Any], list, BaseModel]) -> tuple[str, str]:
    """Canonical serialization -> (text, content_type). JSON is key-sorted for stable hashing."""
    if isinstance(payload, BaseModel):
        return json.dumps(payload.model_dump(mode="json"), sort_keys=True, ensure_ascii=False), "application/json"
    if isinstance(payload, (dict, list)):
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str), "application/json"
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace"), "text/plain"
    return str(payload), "text/plain"


def make_preview(payload_text: str, max_chars: int = DEFAULT_PREVIEW_CHARS) -> str:
    flat = " ".join((payload_text or "").split())
    return flat if len(flat) <= max_chars else flat[: max_chars - 1] + "…"


class ArtifactRef(BaseModel):
    """Compact pointer carried in working memory instead of the full payload."""

    artifact_id: str
    uri: str
    tenant_id: str
    content_sha256: str
    size_bytes: int
    content_type: str
    artifact_type: str
    preview: str
    deduplicated: bool = False
    model_config = ConfigDict(extra="forbid")

    def to_context_marker(self) -> str:
        return (
            f"[artifact:{self.artifact_id} sha256={self.content_sha256[:12]} "
            f"bytes={self.size_bytes} type={self.content_type}] {self.preview}"
        )


class StoredArtifact(ArtifactRef):
    payload_text: str
    run_id: Optional[str] = None
    expires_at: Optional[datetime] = None


class ArtifactStore:
    """Tenant-scoped content-addressed artifact store."""

    def __init__(self, *, preview_chars: int = DEFAULT_PREVIEW_CHARS) -> None:
        self.preview_chars = preview_chars

    def put(
        self,
        db: Session,
        *,
        tenant_id: str,
        payload: Union[str, bytes, Dict[str, Any], list, BaseModel],
        artifact_type: ArtifactType = "tool_output",
        run_id: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        commit: bool = True,
    ) -> ArtifactRef:
        tid = _require_tenant(tenant_id)
        payload_text, content_type = serialize_payload(payload)
        sha = sha256_text(payload_text)
        size = len(payload_text.encode("utf-8"))

        existing = db.execute(
            text(
                "SELECT id, content_type, artifact_type, size_bytes, preview FROM artifacts "
                "WHERE tenant_id = :tid AND content_sha256 = :sha "
                "AND (expires_at IS NULL OR expires_at > NOW()) ORDER BY created_at ASC LIMIT 1"
            ),
            {"tid": tid, "sha": sha},
        ).mappings().fetchone()
        if existing is not None:
            return ArtifactRef(
                artifact_id=existing["id"],
                uri=f"{ARTIFACT_URI_PREFIX}{existing['id']}",
                tenant_id=tid,
                content_sha256=sha,
                size_bytes=int(existing["size_bytes"]),
                content_type=existing["content_type"],
                artifact_type=existing["artifact_type"],
                preview=existing["preview"],
                deduplicated=True,
            )

        art_id = str(uuid.uuid4())
        preview = make_preview(payload_text, self.preview_chars)
        expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds)) if ttl_seconds else None
        )
        db.execute(
            text(
                """
                INSERT INTO artifacts (
                    id, tenant_id, run_id, artifact_type, content_type, content_sha256, size_bytes,
                    preview, payload_text, artifact_metadata, expires_at, created_at
                ) VALUES (
                    :id, :tid, :run_id, :artifact_type, :content_type, :sha, :size,
                    :preview, :payload_text, CAST(:meta AS jsonb), :expires_at, NOW()
                )
                """
            ),
            {
                "id": art_id,
                "tid": tid,
                "run_id": run_id,
                "artifact_type": artifact_type,
                "content_type": content_type,
                "sha": sha,
                "size": size,
                "preview": preview,
                "payload_text": payload_text,
                "meta": json.dumps(metadata or {}, default=str),
                "expires_at": expires_at,
            },
        )
        if commit:
            db.commit()
        return ArtifactRef(
            artifact_id=art_id,
            uri=f"{ARTIFACT_URI_PREFIX}{art_id}",
            tenant_id=tid,
            content_sha256=sha,
            size_bytes=size,
            content_type=content_type,
            artifact_type=artifact_type,
            preview=preview,
        )

    def get(self, db: Session, *, tenant_id: str, artifact_id: str) -> Optional[StoredArtifact]:
        aid = artifact_id[len(ARTIFACT_URI_PREFIX):] if artifact_id.startswith(ARTIFACT_URI_PREFIX) else artifact_id
        row = db.execute(
            text(
                "SELECT id, tenant_id, run_id, artifact_type, content_type, content_sha256, size_bytes, "
                "preview, payload_text, expires_at FROM artifacts "
                "WHERE id = :id AND tenant_id = :tid AND (expires_at IS NULL OR expires_at > NOW())"
            ),
            {"id": aid, "tid": _require_tenant(tenant_id)},
        ).mappings().fetchone()
        if row is None:
            return None
        return StoredArtifact(
            artifact_id=row["id"],
            uri=f"{ARTIFACT_URI_PREFIX}{row['id']}",
            tenant_id=row["tenant_id"],
            content_sha256=row["content_sha256"],
            size_bytes=int(row["size_bytes"]),
            content_type=row["content_type"],
            artifact_type=row["artifact_type"],
            preview=row["preview"],
            payload_text=row["payload_text"],
            run_id=row["run_id"],
            expires_at=row["expires_at"],
        )

    # ------------------------------------------------------------------ binary documents

    def put_pdf(
        self,
        db: Session,
        *,
        tenant_id: str,
        data: bytes,
        filename: str,
        run_id: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
    ) -> ArtifactRef:
        """Store an uploaded PDF (base64 data URI) as a tenant-scoped `document` artifact.

        Bytes are never parsed here: text extraction runs only inside the sandbox.
        """
        if not data.startswith(b"%PDF-"):
            raise ValueError("Uploaded file is not a PDF (missing %PDF- header)")
        return self.put(
            db,
            tenant_id=tenant_id,
            payload=PDF_DATA_URI_PREFIX + base64.b64encode(data).decode("ascii"),
            artifact_type="document",
            run_id=run_id,
            ttl_seconds=ttl_seconds,
            metadata={"filename": filename[:255], "media_type": "application/pdf", "bytes": len(data)},
        )

    def get_pdf_bytes(self, db: Session, *, tenant_id: str, artifact_id: str) -> Optional[bytes]:
        """Return the PDF bytes of a tenant-owned document artifact, or None (missing / other tenant / not a PDF)."""
        art = self.get(db, tenant_id=tenant_id, artifact_id=artifact_id)
        if art is None or not art.payload_text.startswith(PDF_DATA_URI_PREFIX):
            return None
        return base64.b64decode(art.payload_text[len(PDF_DATA_URI_PREFIX):], validate=True)

    def delete(self, db: Session, *, tenant_id: str, artifact_id: str) -> bool:
        row = db.execute(
            text("DELETE FROM artifacts WHERE id = :id AND tenant_id = :tid RETURNING id"),
            {"id": artifact_id, "tid": _require_tenant(tenant_id)},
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
                f"DELETE FROM artifacts WHERE expires_at IS NOT NULL AND expires_at <= NOW(){scope} RETURNING id"
            ),
            params,
        ).fetchall()
        db.commit()
        return len(rows)

    def externalize_if_large(
        self,
        db: Session,
        *,
        tenant_id: str,
        payload: Union[str, bytes, Dict[str, Any], list, BaseModel],
        threshold_bytes: Optional[int] = None,
        artifact_type: ArtifactType = "tool_output",
        run_id: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
    ) -> tuple[str, Optional[ArtifactRef]]:
        """Return `(context_text, ref)`: inline text when small, a pointer marker when large."""
        payload_text, _ = serialize_payload(payload)
        limit = int(threshold_bytes or settings.ARTIFACT_EXTERNALIZE_THRESHOLD_BYTES)
        if len(payload_text.encode("utf-8")) <= limit:
            return payload_text, None
        ref = self.put(
            db,
            tenant_id=tenant_id,
            payload=payload,
            artifact_type=artifact_type,
            run_id=run_id,
            ttl_seconds=ttl_seconds,
        )
        return ref.to_context_marker(), ref
