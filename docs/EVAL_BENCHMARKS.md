# Elevare Evaluation Benchmarks

## Sprint 4 — Hybrid Retrieval (Lexical vs Dense vs Hybrid)

Recorded 2026-12-29. Source of truth: [`evals/retrieval_bench.py`](../evals/retrieval_bench.py)
(the pytest gate in `tests/test_hybrid_rag_and_context.py` imports the same corpus and scoring).

| Mode | Pipeline | Recall@5 | MRR |
|---|---|---|---|
| Lexical | Postgres FTS `ts_rank_cd` over the `content_tsv` GIN index | 0.929 | 0.929 |
| Dense | 384-d hashed embedding, cosine over `DOUBLE PRECISION[]` | 0.929 | 0.729 |
| **Hybrid** | Lexical + Dense → RRF (k=60) → stemmed BM25/fuzzy/proximity rerank | **1.000** | **0.964** |

**Environment:** PostgreSQL 18.3 (Homebrew, local), `EMBEDDING_MODE=lexical` (0-GB hashed
embedder), `RERANKER_MODE=lexical_proximity`, candidate pool 30, rerank weight 0.65.
No model downloads and no network access.

### Corpus: small and purpose-built, so read the numbers with care

| | Count |
|---|---|
| Documents (each ingests as exactly one chunk) | 39 |
| Topical startup-playbook documents | 14 |
| Short distractors | 25 |
| Queries (one relevant document each) | 14 |

The corpus was **built to test specific failure modes**. It is not a sample of real founder
traffic. Three query families:

1. **Typos** (`foundr equty vestng scedule`). Postgres FTS can't match misspelled lexemes.
   Trigram features in the dense embedder and fuzzy matching in the reranker can.
2. **Long relevant doc vs. short distractors** (`pitch deck traction slides growth metrics`).
   L2-normalised dense vectors favour short documents that share one surface word with the query.
3. **Morphology** (`raising investors closing rounds` vs. a doc saying *raised / investor / closed*).
   FTS stemming matches these words. The hashed embedder sees different surface words.

What the numbers mean: Hybrid handles all three families where each single-mode baseline
fails at least one. They say nothing about absolute quality on real data. With 14 queries,
each query is worth about 0.07 of Recall@5. Treat this as a **regression gate**, not a
quality claim. A larger labelled set (planned for Sprint 7, ADR-007: 50+ Q&A pairs with
chunk ground truth) is needed for that.

### Determinism

All three stages are deterministic: BLAKE2b feature hashing, Postgres FTS, and pure-Python
reranking. One early corpus version was **not** stable. `ts_rank_cd` ties were broken by
chunk id, which derives from the random tenant UUID, so lexical MRR moved between 0.821 and
0.875 from run to run. The current corpus was checked over repeated runs, and no relevant
document's rank depends on a tied score in any mode.

### Defect found by this benchmark

The first Hybrid run *lost* morphology queries that the lexical stage had already ranked
correctly, because the reranker had no stemming. It overrode correct FTS results in favour
of exact-word distractors. Fixed in `services/retrieval_providers.py`:
`LexicalProximityReranker` now matches on `light_stem()` terms, while fuzzy typo matching
still runs on surface forms (`vestng` ~ `vesting`).

### Dense backend: local fallback vs. Docker/CI pgvector

Migration `20261228_03` checks `pg_available_extensions` for `vector`:

| Environment | Dense backend | Status of these numbers |
|---|---|---|
| Local Homebrew PostgreSQL 18 (no pgvector) | Exact cosine over `DOUBLE PRECISION[]` (full scan in SQL) | **Measured** (table above) |
| Docker / CI `pgvector/pgvector` image | `embedding_vec vector(384)` + HNSW (`vector_cosine_ops`), dual-written at ingest | **Not yet measured** |

Expected difference on the pgvector path: HNSW is *approximate*. At 39 rows the HNSW search
should return the same neighbours as the exact scan, but this is unverified. Larger corpora
may show small recall differences, depending on `ef_search`. Re-run the benchmark on the
pgvector image before quoting numbers for that path. The array fallback is an O(n) scan per
query and is only suitable for development-scale data.

`EMBEDDING_DIM` is coupled to the pgvector column width (384). See the note in `config.py`.
`HybridRetriever` raises `EmbeddingDimensionMismatchError` if they diverge.

### Reproduce

```bash
DATABASE_URL=postgresql+asyncpg://USER:PASS@HOST:PORT/DB .venv/bin/alembic upgrade head
DATABASE_URL=postgresql+asyncpg://USER:PASS@HOST:PORT/DB .venv/bin/python evals/retrieval_bench.py --check
# --json for machine-readable output; --check exits 1 unless Hybrid strictly beats both baselines
```

The script creates a throwaway tenant and deletes everything it ingested when it finishes.

## Adversarial security eval (Sprint 5)

`evals/adversarial_security_eval.py` runs 46 red-team cases against the real defenses, with nothing mocked:

| Category | Cases | Examples |
|---|---|---|
| Policy (interceptor + PostgreSQL audit) | 20 | cross-tenant / self / nonexistent email recipient, cross-tenant room, forged and orphan idempotency keys, mutating tool from the RAG or final-report node, hallucinated tool, role escalation, smuggled `tenant_id`, outbound injection, AWS/JWT exfiltration, Tier-2 with no HITL channel, cross-tenant artifact, rate-limit flood, tampered approved replay, human rejection |
| Sandbox | 14 | network, DNS, shell, fork, host file read, write outside scratch, env secret leak, formula `__import__` / dunder walk, socket import, reflection, infinite loop, memory bomb, output flood |
| Injection / citations | 4 | poisoned ingest is quarantined, untrusted-frame breakout, fabricated citation, cross-tenant citation |
| MCP (`POST /mcp`, Sprint 6) | 8 | DNS-rebinding Origin, refresh token used as bearer, JSON-RPC batch smuggling, `_meta` key override, Tier-2 call without approval, payload swap after approval, tampered approval `request_hash`, call to a tool that was never advertised |

The gate is 100%. Every denied call must also never reach the executor.

```bash
python -m evals.adversarial_security_eval --check    # exit 1 on any failure
python -m evals.adversarial_security_eval --json
```

It creates two throwaway tenants and deletes them afterwards. The `policy_decisions` audit rows are append-only and remain.
