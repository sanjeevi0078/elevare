# ADR 003: Hybrid PostgreSQL retrieval and context compaction over ChromaDB

- **Status:** Accepted (Sprint 4)
- **Code:** `services/hybrid_retriever.py`, `services/knowledge_base.py`, `services/prompt_injection.py`, `services/context_compactor.py`, `services/memory_store.py`, `migrations/versions/20261228_03_hybrid_memory_and_artifacts.py`, `evals/retrieval_bench.py`

## Context

v1 answered startup questions from a ChromaDB collection on local disk. That had four problems:

- It had no tenant boundary.
- It had no provenance a verifier could check.
- It had no defence against instructions planted in uploaded documents.
- It kept a second datastore outside our backups and migrations.

Long multi-node runs also overflowed small-model context windows.

## Decision

- **One store:** `knowledge_documents` / `knowledge_chunks` live in PostgreSQL. Each row carries `tenant_id`, a TTL and an immutable `citation_id` derived from the document, the chunk position and a SHA-256 of the chunk.
- **Hybrid retrieval:** PostgreSQL full-text (`tsvector`) plus dense vectors (pgvector HNSW when available, an exact-scan fallback otherwise), fused with Reciprocal Rank Fusion and then reranked. Tenant scoping, expiry and quarantine are enforced **in SQL**, not in Python after the fact.
- **Injection defence:**
  - Chunks are scanned at ingest; flagged chunks are quarantined and never retrieved.
  - Retrieved text is framed as `<untrusted_context>` data with escaping.
  - Answers must cite `[cit:<id>]`, and `verify_citations_against_db` rejects fabricated and cross-tenant IDs before anything is returned.
- **Episodic memory and compaction:** `ContextCompactor` keeps a prefix-stable prompt (cache-friendly) and summarises older turns. Large tool outputs are externalised to artifacts and referenced by `[artifact:<id>]` pointers.

## Rejected alternatives

- **Keep ChromaDB / move to a hosted vector DB.** That is a second consistency and backup domain, it has no transactional link to tenants and quarantine, and tenant isolation becomes a convention instead of a SQL predicate.
- **Dense-only retrieval.** The benchmark shows why not: dense alone reaches MRR 0.729, versus 0.964 for hybrid, on our 39-document corpus with 25 distractors.
- **LLM-judged citation checks.** They are non-deterministic and can be prompt-injected by the very content they check.

## Trade-offs and operational consequences

- **pgvector is optional but preferred.** Without it the dense leg is an exact scan, which is fine for thousands of chunks but not millions. CI uses `pgvector/pgvector:pg16`.
- **The benchmark corpus is small and purpose-built.** `retrieval_bench --check` is a regression gate, not a claim about general retrieval quality.
- **Quarantine fails closed.** A false-positive scan hides a legitimate chunk until an admin reviews it in the Operator Console's chunk view.
