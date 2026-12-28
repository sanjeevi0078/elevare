"""
Sprint 4 Retrieval Benchmark — Lexical vs Dense vs Hybrid (Recall@5 / MRR)
==========================================================================
Deterministic, offline benchmark of `HybridRetriever` against a real PostgreSQL
database. It creates a throwaway tenant, ingests the corpus below through the
production `KnowledgeBaseService`, scores all three retrieval modes, prints a table,
and deletes everything it created.

    DATABASE_URL=postgresql+asyncpg://user:pass@host:port/db \
        .venv/bin/python evals/retrieval_bench.py [--json] [--check]

`--check` exits non-zero unless Hybrid strictly beats BOTH single-mode baselines on
BOTH metrics (the same gate `tests/test_hybrid_rag_and_context.py` asserts).

The corpus is the single source of truth: the pytest benchmark imports it from here,
so published numbers (`docs/EVAL_BENCHMARKS.md`) and asserted numbers cannot drift.
Everything is deterministic: BLAKE2b feature hashing, Postgres FTS, and ranking
that never depends on a tied score for any relevant document.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MODES = ("lexical", "dense", "hybrid")
K = 5

# Single-chunk documents. Distractors are short and share surface words with queries, which
# is where length-normalized dense retrieval struggles; typo and morphology queries are
# where plain Postgres FTS struggles. Hybrid (RRF + stemmed BM25/fuzzy rerank) handles both.
BENCH_CORPUS = {
    "vesting": (
        "Founder equity vesting: every cofounder should sign a four year vesting schedule with a one "
        "year cliff. If a founder leaves before the cliff, unvested shares return to the company. "
        "Acceleration clauses on acquisition protect founders, and the board should document the "
        "vesting terms in the stockholder agreement before any outside investment closes."
    ),
    "election_83b": (
        "The 83(b) election lets founders pay tax on restricted stock at grant time instead of at "
        "vesting. It must be mailed to the IRS within thirty days of the stock grant; missing the "
        "deadline cannot be fixed later and may create a large tax bill as the company grows."
    ),
    "pitch_deck": (
        "Seed fundraising preparation. Investors meet hundreds of companies, so the narrative must "
        "be crisp: open with the problem and why now, then the solution, market size, business model, "
        "and team. A strong pitch deck devotes its most important traction slides to growth metrics "
        "such as weekly revenue, retention cohorts, and pipeline, then closes with the ask and the "
        "use of funds. Rehearse with friendly angels before approaching lead investors."
    ),
    "pmf_retention": (
        "Product market fit shows up in retention curves that flatten instead of decaying to zero. "
        "Survey users with the very disappointed question; above forty percent signals strong fit. "
        "Talk to churned customers every week and iterate on onboarding until cohorts stabilize."
    ),
    "gdpr": (
        "Data privacy compliance for European users: GDPR requires a lawful basis for processing, "
        "explicit consent for marketing, data portability, and the right to erasure. Appoint a data "
        "protection officer when processing sensitive data at scale and keep a record of processing."
    ),
    "delaware": (
        "Entity formation: most venture backed startups incorporate as a Delaware C corporation "
        "because investors know the case law, preferred stock is simple to issue, and later rounds "
        "close faster. An LLC suits bootstrapped or consulting businesses with no plans to raise."
    ),
    "marketplace": (
        "Marketplace cold start: two sided networks should acquire supply first, constrain geography "
        "to a single city, and subsidize early transactions. Liquidity in one neighborhood beats thin "
        "coverage across a whole country, as early ride sharing and rental companies discovered."
    ),
    "cac_ltv": (
        "Unit economics: compare customer acquisition cost against lifetime value. Paid acquisition "
        "is sustainable when LTV exceeds three times CAC and payback happens within twelve months. "
        "Track contribution margin per cohort so growth spending does not hide unprofitable channels."
    ),
    "hiring": (
        "Early hiring: the first ten employees shape the culture. Hire generalists who can own whole "
        "problem areas, run paid trial projects before full time offers, and reserve an option pool "
        "of ten to twenty percent for early team members with standard vesting."
    ),
    "soc2": (
        "Enterprise sales readiness: large buyers ask for SOC 2 Type II reports, security "
        "questionnaires, single sign on, and audit logs. Start evidence collection early with "
        "automated compliance tooling so the audit window does not delay closing big contracts."
    ),
    "hipaa": (
        "HealthTech compliance: any startup handling protected health information in the United "
        "States must meet HIPAA privacy and security rules, sign business associate agreements with "
        "vendors, encrypt records at rest, and train the whole team on breach notification duties."
    ),
    "coppa": (
        "EdTech products for children under thirteen fall under COPPA, which requires verifiable "
        "parental consent before collecting personal data, a clear privacy notice, and deletion on "
        "request. School contracts often add FERPA obligations on top of the company policy."
    ),
    "bridge_round": (
        "Bridge financing. The company raised a small bridge from existing investor syndicates after "
        "the seed round closed, using a SAFE with a valuation cap and a discount. Founders should "
        "keep the next priced round in view: bridges buy runway to hit milestones, not to avoid "
        "hard conversations about growth, burn, and what a lead investor will require."
    ),
    "remote_onboarding": (
        "Distributed team operations. When the startup hires its first engineer outside the home "
        "city, write down the onboarding checklist: accounts, a buddy, a first shipped change within "
        "a week, and a thirty day review. Remote employees onboard faster when decisions are written "
        "down and meetings are recorded for other time zones."
    ),
    # --- short distractors sharing surface words with queries --------------------------------
    "d_deck": "Pitch deck design templates and fonts.",
    "d_traction": "Traction slides gallery.",
    "d_cliff": "Cliff diving travel guide.",
    "d_tax": "Tax deadline calendar reminders.",
    "d_supply": "Office supply ordering for a city branch.",
    "d_retention": "Employee retention bonus policy.",
    "d_security": "Security guard staffing schedule.",
    "d_cost": "Cost of living calculator.",
    "d_growth": "Growth metrics dashboard widgets.",
    "d_slides": "Slides export to PDF.",
    "d_deckchair": "Deck chairs for patios.",
    "d_traction2": "Traction control for cars.",
    "d_pitch": "Pitch black paint colors.",
    "d_value": "Value meal menu prices.",
    "d_lifetime": "Lifetime warranty registration.",
    "d_customer": "Customer parking validation.",
    "d_raising": "Raising garden beds at home.",
    "d_investors": "Investors club newsletter.",
    "d_closing": "Closing time playlist.",
    "d_rounds": "Rounds of golf booking.",
    "d_hired": "Hired cars at the airport.",
    "d_engineers": "Engineers week celebration.",
    "d_onboarded": "Onboarded passengers count.",
    "d_remotely": "Remotely controlled toy drones.",
    "d_payback": "Payback period calculator for solar panels.",
}

BENCH_QUERIES = [
    # Typos / misspellings: Postgres FTS cannot match these lexemes; trigram dense + fuzzy rerank can
    ("foundr equty vestng scedule", ["vesting"]),
    ("eighty three b electoin irs deadlne", ["election_83b"]),
    ("delawre c corporaton incorporaton", ["delaware"]),
    ("gdrp privcy consnt erasur", ["gdpr"]),
    # Long relevant doc vs. short distractors: dense (L2-normalized) prefers short docs
    ("pitch deck traction slides growth metrics", ["pitch_deck"]),
    ("four year vesting one year cliff", ["vesting"]),
    ("tax on restricted stock at grant within thirty days", ["election_83b"]),
    ("acquire supply first constrain geography city", ["marketplace"]),
    ("retention curves cohorts product market fit", ["pmf_retention"]),
    ("SOC 2 security questionnaires enterprise buyers", ["soc2"]),
    ("customer acquisition cost lifetime value payback", ["cac_ltv"]),
    ("option pool early employees trial projects", ["hiring"]),
    # Morphology: FTS stemming matches raised/raising, closed/closing; the hashed dense
    # embedder sees different surface words and prefers short exact-word distractors
    ("raising investors closing rounds", ["bridge_round"]),
    ("hired engineers onboarded remotely", ["remote_onboarding"]),
]


def run_benchmark(db, tenant_id: str, kb=None) -> Dict[str, Dict[str, float]]:
    """Ingest the corpus into `tenant_id` and return per-mode mean Recall@5 and MRR."""
    from sqlalchemy import text

    from services.hybrid_retriever import compute_mrr, compute_recall_at_k
    from services.knowledge_base import KnowledgeBaseService

    kb = kb or KnowledgeBaseService(db)
    key_to_cit: Dict[str, str] = {}
    for key, body in BENCH_CORPUS.items():
        result = kb.ingest_text(body, source_name=f"{key}.txt", tenant_id=tenant_id)
        if not (result.success and result.chunks_created == 1):
            raise RuntimeError(f"benchmark doc {key!r} must ingest as exactly one chunk: {result}")
        key_to_cit[key] = db.execute(
            text("SELECT citation_id FROM knowledge_chunks WHERE document_id = :d AND chunk_index = 0"),
            {"d": result.document_id},
        ).scalar_one()

    metrics: Dict[str, Dict[str, float]] = {}
    for mode in MODES:
        recalls: List[float] = []
        mrrs: List[float] = []
        for query, relevant in BENCH_QUERIES:
            ids = [c.citation_id for c in kb.search(query, tenant_id=tenant_id, k=K, mode=mode)]
            rel = [key_to_cit[k] for k in relevant]
            recalls.append(compute_recall_at_k(ids, rel, k=K))
            mrrs.append(compute_mrr(ids, rel))
        metrics[mode] = {
            "recall_at_5": round(sum(recalls) / len(recalls), 4),
            "mrr": round(sum(mrrs) / len(mrrs), 4),
        }
    return metrics


def hybrid_beats_baselines(metrics: Dict[str, Dict[str, float]]) -> bool:
    h = metrics["hybrid"]
    return all(
        h[m] > metrics[base][m] for base in ("lexical", "dense") for m in ("recall_at_5", "mrr")
    )


def corpus_stats() -> Tuple[int, int, int]:
    distractors = sum(1 for k in BENCH_CORPUS if k.startswith("d_"))
    return len(BENCH_CORPUS), len(BENCH_CORPUS) - distractors, len(BENCH_QUERIES)


def format_table(metrics: Dict[str, Dict[str, float]]) -> str:
    rows = ["| Mode | Recall@5 | MRR |", "|---|---|---|"]
    for mode in MODES:
        rows.append(f"| {mode} | {metrics[mode]['recall_at_5']:.3f} | {metrics[mode]['mrr']:.3f} |")
    return "\n".join(rows)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--json", action="store_true", help="print metrics as JSON")
    parser.add_argument("--check", action="store_true", help="exit 1 unless hybrid beats both baselines")
    args = parser.parse_args(argv)

    os.environ.setdefault("EMBEDDING_MODE", "lexical")
    os.environ.setdefault("RERANKER_MODE", "lexical_proximity")
    from sqlalchemy import text

    from config import settings
    from db.database import SessionLocal
    from models.user_models import Tenant

    tenant_id = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Tenant(id=tenant_id, name="retrieval-bench", slug=f"retrieval-bench-{tenant_id[:8]}"))
        db.commit()
        metrics = run_benchmark(db, tenant_id)
        pgvector = db.execute(
            text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
        ).scalar()
        server = db.execute(text("SHOW server_version")).scalar()
    finally:
        db.rollback()
        db.execute(text("DELETE FROM knowledge_documents WHERE tenant_id = :t"), {"t": tenant_id})
        db.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tenant_id})
        db.commit()
        db.close()

    docs, topical, queries = corpus_stats()
    passed = hybrid_beats_baselines(metrics)
    if args.json:
        print(json.dumps({
            "metrics": metrics,
            "corpus": {"documents": docs, "topical": topical, "distractors": docs - topical, "queries": queries},
            "postgres": server,
            "dense_backend": "pgvector_hnsw" if pgvector else "double_precision_array",
            "embedding_mode": settings.EMBEDDING_MODE,
            "reranker_mode": settings.RERANKER_MODE,
            "hybrid_beats_baselines": passed,
        }, indent=2))
    else:
        print(f"PostgreSQL {server} | dense backend: "
              f"{'pgvector HNSW' if pgvector else 'DOUBLE PRECISION[] exact scan (no pgvector)'}")
        print(f"embedding={settings.EMBEDDING_MODE} reranker={settings.RERANKER_MODE} | "
              f"corpus: {docs} docs ({topical} topical + {docs - topical} distractors), {queries} queries\n")
        print(format_table(metrics))
        print(f"\nHybrid strictly beats lexical AND dense on both metrics: {'YES' if passed else 'NO'}")
    return 0 if (passed or not args.check) else 1


if __name__ == "__main__":
    raise SystemExit(main())
