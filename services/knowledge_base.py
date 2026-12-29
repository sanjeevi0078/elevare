"""
Startup Knowledge Base — PostgreSQL Hybrid Semantic Memory (Zero ChromaDB / langchain-community)
================================================================================================
Tenant-scoped ingestion & retrieval engine backed by PostgreSQL:

- Ingestion: PDF / TXT / MD / raw text -> `RecursiveCharacterTextSplitter` chunks ->
  SHA-256 provenance (`content_sha256`, immutable `citation_id`) -> deterministic 0-GB dense
  embeddings (`EMBEDDING_MODE`) -> `knowledge_documents` + `knowledge_chunks`
  (`content_tsv` auto-generated via `GENERATED ALWAYS AS (to_tsvector('english', content)) STORED`,
  `embedding_vec` dual-written when pgvector is installed).
- Governance: indirect prompt-injection scanning with chunk quarantine, tenant-scoped deletion,
  quarantine toggles, TTL (`expires_at`) and purge of expired records.
- Retrieval: `HybridRetriever` (FTS + dense + RRF + rerank), always filtered by `tenant_id`.
- Safety: `clear_all(tenant_id)` FAILS CLOSED on missing/empty tenant (never an unscoped wipe).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import UploadFile
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from config import settings
from services.hybrid_retriever import (
    HybridRetriever,
    SearchMode,
    sha256_text,
    sync_pgvector_embeddings,
)
from services.prompt_injection import scan_for_prompt_injection
from services.retrieval_providers import get_embedding_provider

logger = logging.getLogger(__name__)


# ============================================================================
# CONFIGURATION
# ============================================================================

DOCS_PATH = "./startup_docs"
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200
DEFAULT_K = 3
SUPPORTED_EXTENSIONS = {".pdf", ".txt", ".md", ".markdown"}


# ============================================================================
# RESPONSE MODELS
# ============================================================================


class IngestionResult(BaseModel):
    """Result of a document ingestion operation."""

    success: bool
    filename: str
    file_type: str
    chunks_created: int
    document_id: str
    message: str
    metadata: Dict[str, Any] = Field(default_factory=dict)


class QueryResult(BaseModel):
    """Result of a knowledge base query."""

    query: str
    results: List[Dict[str, Any]]
    total_results: int


# ============================================================================
# PROVENANCE HELPERS
# ============================================================================


def make_document_id(tenant_id: str, content_sha256: str) -> str:
    """Deterministic per-tenant document id (identical content re-ingested -> same id)."""
    return "doc-" + hashlib.sha256(f"{tenant_id}:{content_sha256}".encode()).hexdigest()[:24]


def make_citation_id(document_id: str, chunk_index: int, chunk_sha256: str) -> str:
    """Immutable citation id bound to document, position, and exact chunk bytes."""
    return "cit-" + hashlib.sha256(f"{document_id}:{chunk_index}:{chunk_sha256}".encode()).hexdigest()[:20]


def _require_tenant(tenant_id: Optional[str]) -> str:
    tid = (tenant_id or "").strip()
    if not tid:
        raise ValueError("tenant_id is required for all knowledge base operations (fail-closed)")
    return tid


# ============================================================================
# KNOWLEDGE BASE SERVICE
# ============================================================================


class KnowledgeBaseService:
    """Tenant-scoped PostgreSQL knowledge base with hybrid retrieval & injection quarantine."""

    def __init__(
        self,
        db: Optional[Session] = None,
        *,
        chunk_size: int = CHUNK_SIZE,
        chunk_overlap: int = CHUNK_OVERLAP,
        quarantine_on_injection: bool = True,
        retriever: Optional[HybridRetriever] = None,
    ) -> None:
        self._db = db
        self._owns_session = False
        self.quarantine_on_injection = quarantine_on_injection
        self.embedder = get_embedding_provider()
        self.retriever = retriever or HybridRetriever(embedder=self.embedder)
        self._text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            length_function=len,
            is_separator_regex=False,
            separators=["\n\n", "\n", ". ", " ", ""],
        )

    @property
    def db(self) -> Session:
        if self._db is None:
            from db.database import SessionLocal

            self._db = SessionLocal()
            self._owns_session = True
        return self._db

    def close(self) -> None:
        if self._owns_session and self._db is not None:
            self._db.close()
            self._db = None

    # ------------------------------------------------------------------ extraction

    async def _extract_text_from_pdf(self, file_content: bytes) -> str:
        """Parse untrusted PDF bytes ONLY inside the isolated sandbox (never in the API process)."""
        from services.sandbox import get_sandbox_runner

        if not file_content.startswith(b"%PDF-"):
            raise ValueError("Failed to parse PDF: missing %PDF- header")
        result = await get_sandbox_runner().run_async(
            "pdf_extract",
            {"content_b64": base64.b64encode(file_content).decode("ascii"), "max_pages": 500, "max_chars": 1_500_000},
        )
        if not result.ok or result.result is None:
            raise ValueError(f"Failed to parse PDF in sandbox ({result.error_code}): {result.error_summary or ''}".strip())
        return str(result.result.get("text", ""))

    def _extract_text_from_txt(self, file_content: bytes) -> str:
        for encoding in ("utf-8", "latin-1", "cp1252"):
            try:
                return file_content.decode(encoding)
            except UnicodeDecodeError:
                continue
        return file_content.decode("utf-8", errors="replace")

    def _detect_file_type(self, filename: str) -> str:
        ext = Path(filename).suffix.lower()
        if ext == ".pdf":
            return "pdf"
        if ext in {".txt", ".md", ".markdown"}:
            return "text"
        raise ValueError(f"Unsupported file type: {ext}. Supported: {sorted(SUPPORTED_EXTENSIONS)}")

    # ------------------------------------------------------------------ ingestion

    async def ingest_document(
        self, file: UploadFile, tenant_id: str, *, ttl_seconds: Optional[int] = None
    ) -> IngestionResult:
        filename = file.filename or "unknown"
        try:
            file_type = self._detect_file_type(filename)
            max_bytes = int(settings.UPLOAD_MAX_SIZE_MB) * 1024 * 1024
            content = await file.read(max_bytes + 1)
            if len(content) > max_bytes:
                return IngestionResult(
                    success=False, filename=filename, file_type=file_type,
                    chunks_created=0, document_id="",
                    message=f"File exceeds the {settings.UPLOAD_MAX_SIZE_MB} MB upload limit",
                )
            if not content:
                return IngestionResult(
                    success=False, filename=filename, file_type=file_type,
                    chunks_created=0, document_id="", message="File is empty",
                )
            raw_text = (
                await self._extract_text_from_pdf(content)
                if file_type == "pdf"
                else self._extract_text_from_txt(content)
            )
            return self._persist(
                raw_text, source_name=filename, file_type=file_type, tenant_id=tenant_id, ttl_seconds=ttl_seconds
            )
        except ValueError as e:
            return IngestionResult(
                success=False, filename=filename, file_type="unknown",
                chunks_created=0, document_id="", message=str(e),
            )

    def ingest_text(
        self,
        text_content: str,
        source_name: str = "manual_input",
        tenant_id: Optional[str] = None,
        *,
        ttl_seconds: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> IngestionResult:
        return self._persist(
            text_content,
            source_name=source_name,
            file_type="text",
            tenant_id=_require_tenant(tenant_id),
            ttl_seconds=ttl_seconds,
            metadata=metadata,
        )

    def _persist(
        self,
        raw_text: str,
        *,
        source_name: str,
        file_type: str,
        tenant_id: str,
        ttl_seconds: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> IngestionResult:
        tid = _require_tenant(tenant_id)
        if not (raw_text or "").strip():
            return IngestionResult(
                success=False, filename=source_name, file_type=file_type,
                chunks_created=0, document_id="", message="No text content could be extracted",
            )

        db = self.db
        doc_sha = sha256_text(raw_text)
        doc_id = make_document_id(tid, doc_sha)

        existing = db.execute(
            text("SELECT chunk_count FROM knowledge_documents WHERE id = :id AND tenant_id = :tid"),
            {"id": doc_id, "tid": tid},
        ).fetchone()
        if existing is not None:
            return IngestionResult(
                success=True, filename=source_name, file_type=file_type,
                chunks_created=int(existing[0]), document_id=doc_id,
                message="Document already ingested (content-addressed dedup)",
                metadata={"deduplicated": True, "content_sha256": doc_sha},
            )

        chunks = [c for c in self._text_splitter.split_text(raw_text) if c.strip()]
        embeddings = self.embedder.embed_many(chunks)
        expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds)) if ttl_seconds else None
        )

        chunk_rows: List[Dict[str, Any]] = []
        doc_reasons: List[str] = []
        flagged_chunks = 0
        for idx, (chunk, emb) in enumerate(zip(chunks, embeddings)):
            scan = scan_for_prompt_injection(chunk)
            if scan.flagged:
                flagged_chunks += 1
                for r in scan.reasons:
                    if r not in doc_reasons:
                        doc_reasons.append(r)
            chunk_sha = sha256_text(chunk)
            chunk_rows.append(
                {
                    "id": f"{doc_id}:{idx}",
                    "document_id": doc_id,
                    "tenant_id": tid,
                    "chunk_index": idx,
                    "source_name": source_name[:255],
                    "content": chunk,
                    "content_sha256": chunk_sha,
                    "citation_id": make_citation_id(doc_id, idx, chunk_sha),
                    "embedding": emb,
                    "injection_flag": scan.flagged,
                    "quarantined": bool(scan.flagged and self.quarantine_on_injection),
                    "chunk_metadata": json.dumps(
                        {"injection_reasons": scan.reasons, "injection_score": scan.score}
                    ),
                    "expires_at": expires_at,
                }
            )

        doc_status = (
            "QUARANTINED"
            if chunks and flagged_chunks == len(chunks) and self.quarantine_on_injection
            else "ACTIVE"
        )
        db.execute(
            text(
                """
                INSERT INTO knowledge_documents (
                    id, tenant_id, source_name, file_type, content_sha256, chunk_count, status,
                    injection_flag, injection_reasons, doc_metadata, expires_at, created_at, updated_at
                ) VALUES (
                    :id, :tid, :source_name, :file_type, :sha, :chunk_count, :status,
                    :injection_flag, CAST(:reasons AS jsonb), CAST(:meta AS jsonb), :expires_at, NOW(), NOW()
                )
                """
            ),
            {
                "id": doc_id,
                "tid": tid,
                "source_name": source_name[:255],
                "file_type": file_type,
                "sha": doc_sha,
                "chunk_count": len(chunks),
                "status": doc_status,
                "injection_flag": flagged_chunks > 0,
                "reasons": json.dumps(doc_reasons),
                "meta": json.dumps({"total_characters": len(raw_text), **(metadata or {})}, default=str),
                "expires_at": expires_at,
            },
        )
        if chunk_rows:
            db.execute(
                text(
                    """
                    INSERT INTO knowledge_chunks (
                        id, document_id, tenant_id, chunk_index, source_name, content, content_sha256,
                        citation_id, embedding, injection_flag, quarantined, chunk_metadata, expires_at, created_at
                    ) VALUES (
                        :id, :document_id, :tenant_id, :chunk_index, :source_name, :content, :content_sha256,
                        :citation_id, CAST(:embedding AS double precision[]), :injection_flag, :quarantined,
                        CAST(:chunk_metadata AS jsonb), :expires_at, NOW()
                    )
                    """
                ),
                chunk_rows,
            )
            sync_pgvector_embeddings(db, "knowledge_chunks", [r["id"] for r in chunk_rows])
        db.commit()

        return IngestionResult(
            success=True,
            filename=source_name,
            file_type=file_type,
            chunks_created=len(chunks),
            document_id=doc_id,
            message=f"Successfully ingested {source_name}",
            metadata={
                "content_sha256": doc_sha,
                "status": doc_status,
                "injection_flag": flagged_chunks > 0,
                "flagged_chunks": flagged_chunks,
                "injection_reasons": doc_reasons,
                "total_characters": len(raw_text),
            },
        )

    # ------------------------------------------------------------------ querying

    def search(self, query_text: str, *, tenant_id: str, k: int = DEFAULT_K, mode: SearchMode = "hybrid"):
        return self.retriever.search_knowledge(
            self.db, tenant_id=_require_tenant(tenant_id), query=query_text, k=k, mode=mode
        )

    def query_knowledge(
        self,
        query_text: str,
        n_results: int = DEFAULT_K,
        filter_metadata: Optional[Dict[str, Any]] = None,
        *,
        tenant_id: Optional[str] = None,
    ) -> QueryResult:
        tid = tenant_id or (filter_metadata or {}).get("tenant_id")
        chunks = self.search(query_text, tenant_id=_require_tenant(tid), k=n_results)
        results = [
            {
                "content": c.content,
                "source": c.source,
                "document_id": c.document_id,
                "chunk_index": c.chunk_index,
                "citation_id": c.citation_id,
                "content_sha256": c.content_sha256,
                "score": c.score,
                "metadata": {"tenant_id": c.tenant_id, "injection_flag": c.injection_flag},
            }
            for c in chunks
        ]
        return QueryResult(query=query_text, results=results, total_results=len(results))

    # ------------------------------------------------------------------ governance

    def get_stats(self, tenant_id: str) -> Dict[str, Any]:
        tid = _require_tenant(tenant_id)
        row = self.db.execute(
            text(
                """
                SELECT
                    (SELECT COUNT(*) FROM knowledge_documents WHERE tenant_id = :tid) AS documents,
                    (SELECT COUNT(*) FROM knowledge_chunks WHERE tenant_id = :tid) AS total_chunks,
                    (SELECT COUNT(*) FROM knowledge_chunks WHERE tenant_id = :tid AND quarantined) AS quarantined_chunks,
                    (SELECT COUNT(*) FROM knowledge_chunks WHERE tenant_id = :tid AND injection_flag) AS flagged_chunks
                """
            ),
            {"tid": tid},
        ).mappings().one()
        return {
            **{k: int(v) for k, v in row.items()},
            "storage": "postgresql",
            "embedding_mode": settings.EMBEDDING_MODE,
            "reranker_mode": settings.RERANKER_MODE,
            "chunk_size": CHUNK_SIZE,
            "chunk_overlap": CHUNK_OVERLAP,
        }

    def delete_document(self, document_id: str, tenant_id: str) -> bool:
        """Tenant-scoped deletion (chunks cascade). Returns False if not owned by tenant."""
        tid = _require_tenant(tenant_id)
        row = self.db.execute(
            text("DELETE FROM knowledge_documents WHERE id = :id AND tenant_id = :tid RETURNING id"),
            {"id": document_id, "tid": tid},
        ).fetchone()
        self.db.commit()
        return row is not None

    def set_document_quarantine(self, document_id: str, tenant_id: str, quarantined: bool) -> bool:
        """Toggle quarantine for a document and all its chunks (tenant-scoped)."""
        tid = _require_tenant(tenant_id)
        row = self.db.execute(
            text(
                """
                UPDATE knowledge_documents
                SET status = :status, updated_at = NOW()
                WHERE id = :id AND tenant_id = :tid
                RETURNING id
                """
            ),
            {"status": "QUARANTINED" if quarantined else "ACTIVE", "id": document_id, "tid": tid},
        ).fetchone()
        if row is None:
            self.db.rollback()
            return False
        self.db.execute(
            text("UPDATE knowledge_chunks SET quarantined = :q WHERE document_id = :id AND tenant_id = :tid"),
            {"q": quarantined, "id": document_id, "tid": tid},
        )
        self.db.commit()
        return True

    def purge_expired(self, tenant_id: Optional[str] = None) -> Dict[str, int]:
        """Hard-delete expired documents & chunks (optionally scoped to one tenant)."""
        scope = "" if tenant_id is None else " AND tenant_id = :tid"
        params = {} if tenant_id is None else {"tid": _require_tenant(tenant_id)}
        docs = self.db.execute(
            text(f"DELETE FROM knowledge_documents WHERE expires_at IS NOT NULL AND expires_at <= NOW(){scope} RETURNING id"),
            params,
        ).fetchall()
        chunks = self.db.execute(
            text(f"DELETE FROM knowledge_chunks WHERE expires_at IS NOT NULL AND expires_at <= NOW(){scope} RETURNING id"),
            params,
        ).fetchall()
        self.db.commit()
        return {"documents_purged": len(docs), "chunks_purged": len(chunks)}

    def clear_all(self, tenant_id: str) -> int:
        """Delete ALL knowledge for ONE tenant. Raises ValueError on missing/empty tenant (fail-closed)."""
        if tenant_id is None or not str(tenant_id).strip():
            raise ValueError("clear_all requires a non-empty tenant_id; unscoped wipes are forbidden")
        rows = self.db.execute(
            text("DELETE FROM knowledge_documents WHERE tenant_id = :tid RETURNING id"),
            {"tid": str(tenant_id).strip()},
        ).fetchall()
        self.db.commit()
        return len(rows)

    def seed_starter_corpus(self, tenant_id: str) -> List[IngestionResult]:
        """Ingest bundled startup playbooks into a tenant workspace."""
        docs_path = ensure_docs_directory()
        results = []
        for path in sorted(Path(docs_path).glob("*.txt")):
            results.append(
                self.ingest_text(path.read_text(encoding="utf-8"), source_name=path.name, tenant_id=tenant_id)
            )
        return results


# ============================================================================
# BUNDLED STARTER CORPUS
# ============================================================================

def ensure_docs_directory():
    """Ensure the startup_docs directory exists with sample content."""
    docs_path = Path(DOCS_PATH)
    if not docs_path.exists():
        print(f"📁 Creating {DOCS_PATH} directory...")
        docs_path.mkdir(parents=True, exist_ok=True)
        
        # Create sample startup case studies
        sample_docs = {
            "product_market_fit.txt": """
# Finding Product-Market Fit: A Case Study

## Overview
Product-market fit (PMF) is the critical milestone where a startup's product satisfies a strong market demand.

## Case Study: Airbnb
Airbnb struggled for years before finding PMF. Key insights:

1. **Talk to Users**: The founders physically visited hosts and guests to understand their needs
2. **Iterate Rapidly**: They redesigned the product 7 times based on feedback
3. **Focus on Love**: They prioritized getting 100 users who loved the product over 1000 who liked it
4. **Measure Retention**: PMF was confirmed when 40% of users returned weekly

## Lessons Learned
- PMF is not a one-time event but a continuous process
- Quantitative metrics (retention, NPS) must validate qualitative feedback
- Be willing to pivot based on what users actually want, not what you think they need

## Recommended Metrics
- Weekly Active Users (WAU) / Monthly Active Users (MAU) ratio > 0.6
- Net Promoter Score (NPS) > 50
- Organic growth rate > 20% month-over-month
""",
            "fundraising_strategies.txt": """
# Startup Fundraising Strategies

## Pre-Seed Stage ($100K - $500K)
### Best Sources
- Friends and Family
- Angel Investors
- Accelerators (Y Combinator, Techstars)
- Pre-seed VCs

### What Investors Look For
1. Strong founding team with complementary skills
2. Large addressable market (TAM > $1B)
3. Unique insight or unfair advantage
4. Early traction or prototype

## Seed Stage ($500K - $2M)
### Preparation
- Have a working MVP with early users
- Show 20%+ month-over-month growth
- Clear unit economics model
- Defined go-to-market strategy

### Pitch Deck Must-Haves
1. Problem (Why now?)
2. Solution (What's unique?)
3. Market Size (TAM, SAM, SOM)
4. Business Model (How you make money)
5. Traction (Proof of concept)
6. Team (Why you?)
7. The Ask (How much, what for)

## Common Mistakes
- Raising too much too early (dilution)
- Not having a lead investor
- Ignoring due diligence preparation
- Underestimating time to close (3-6 months average)

## Alternative Funding
- Revenue-based financing
- Grants (SBIR, state programs)
- Crowdfunding (Kickstarter, Republic)
""",
            "team_building.txt": """
# Building Your Startup Team

## Cofounder Selection
### Critical Factors
1. **Complementary Skills**: Technical + Business/Marketing
2. **Shared Vision**: Aligned on company mission and values
3. **Work Ethic Compatibility**: Similar commitment levels
4. **Conflict Resolution**: Ability to disagree productively

### Red Flags
- Met less than 6 months ago
- No prior working relationship
- Unequal commitment levels
- Vague equity split discussions

## Early Hires (Employees 1-10)
### Prioritize
1. **Technical Lead**: If cofounders aren't technical
2. **Sales/BD**: For B2B startups
3. **Product Designer**: For consumer products
4. **Customer Success**: Once you have paying customers

### Hiring Best Practices
- Hire slow, fire fast
- Look for "athletes" who can wear multiple hats
- Use trial projects before full-time offers
- Offer equity to align incentives (0.5% - 5% for early employees)

## Equity Distribution
### Standard Framework
- Founders: 60-80% (split among cofounders)
- Early employees: 10-20% pool
- Advisors: 0.5-2% each
- Investors: Remaining (dilutes over rounds)

### Vesting Schedule
- 4-year vesting with 1-year cliff (standard)
- Apply to ALL team members, including founders
- Ensures commitment and protects company
""",
            "legal_compliance.txt": """
# Legal & Compliance for Startups

## Entity Formation
### Recommended Structure: Delaware C-Corp
Why Delaware?
- Business-friendly laws
- Established case law
- Investor preference
- Easy to scale

### Alternative: LLC
Good for:
- Solo founders
- Consulting businesses
- Not planning to raise VC funding

## Intellectual Property
### Must-Do Actions
1. **Trademark**: Register company name and logo
2. **Patents**: File provisional if novel technology
3. **Copyrights**: Automatic, but register for enforcement
4. **Trade Secrets**: Document and protect proprietary processes

### Employee IP Assignment
- Use CIIAA (Confidential Information and Invention Assignment Agreement)
- Have ALL team members sign before starting work
- Covers inventions created during employment

## Data Privacy & Security
### GDPR Compliance (EU users)
- Obtain explicit consent
- Provide data portability
- Implement right to deletion
- Appoint DPO if processing large-scale data

### CCPA Compliance (California users)
- Disclosure of data collection
- Opt-out mechanisms
- Data deletion requests

## Contracts & Agreements
### Essential Documents
1. Founders Agreement (equity, roles, vesting)
2. Stockholder Agreement
3. Employee Offer Letters
4. Consultant Agreements
5. Terms of Service
6. Privacy Policy

## Common Legal Mistakes
- Not filing 83(b) election within 30 days of stock grant
- Verbal agreements with cofounders
- No IP assignment from contractors
- Missing regulatory compliance (finance, healthcare, etc.)
""",
            "go_to_market_strategies.txt": """
# Go-to-Market Strategies for Startups

## B2B SaaS
### Recommended Approach: Product-Led Growth
1. **Freemium Model**: Free tier to drive adoption
2. **Self-Service Onboarding**: No sales team required initially
3. **Usage-Based Pricing**: Align cost with value
4. **Viral Loops**: Built-in referral mechanisms

### Sales Channels
- **SMB**: Inbound marketing, content, SEO
- **Mid-Market**: Inside sales team, demos
- **Enterprise**: Field sales, account-based marketing

## B2C Mobile Apps
### Launch Strategy
1. **App Store Optimization (ASO)**
   - Keyword-rich title and description
   - High-quality screenshots and video
   - Encourage early reviews (target 4.5+ stars)

2. **Viral Acquisition**
   - Referral program (incentivize sharing)
   - Social proof (show user count, ratings)
   - Network effects (value increases with users)

3. **Paid Acquisition** (when CAC < 1/3 LTV)
   - Facebook/Instagram ads
   - Google App Campaigns
   - Influencer partnerships

## Marketplace (Two-Sided)
### Cold Start Problem Solution
1. **Focus on Supply First** (easier to get than demand)
2. **Geo-Constrain** (dominate one city before expanding)
3. **Subsidize Early Transactions** (reduce friction)

### Example: Uber
- Started with black car service in San Francisco
- Recruited drivers directly, guaranteed income
- Gave free rides to early users to drive demand

## Content/Community
### Growth Flywheel
1. Create exceptional content
2. Build SEO authority
3. Attract organic traffic
4. Convert to email list
5. Monetize through products/services

### Metrics to Track
- **CAC**: Customer Acquisition Cost
- **LTV**: Lifetime Value
- **CAC Payback Period**: Months to recover acquisition cost
- **Rule of 40**: Growth rate + Profit margin ≥ 40%
"""
        }
        
        for filename, content in sample_docs.items():
            file_path = docs_path / filename
            with open(file_path, 'w') as f:
                f.write(content.strip())
            print(f"  ✅ Created {filename}")
        
        print(f"✅ Sample documents created in {DOCS_PATH}/")
    
    return docs_path

