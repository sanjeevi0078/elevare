# Architecture Decision Records

| ADR | Decision | Status |
|---|---|---|
| [001](001-postgres-durable-execution-over-sqlite-and-temporal.md) | PostgreSQL durable execution (checkpoints, idempotency ledger, HITL) over SQLite and Temporal | Accepted |
| [002](002-airgapped-local-slm-gateway-over-paid-cloud-apis.md) | Air-gapped, OpenAI-compatible local SLM gateway over paid cloud APIs | Accepted |
| [003](003-hybrid-postgres-retrieval-and-context-compaction-over-chromadb.md) | Hybrid PostgreSQL retrieval, verified citations and context compaction over ChromaDB | Accepted |
| [004](004-single-policy-interceptor-append-only-audit-and-sandbox.md) | One policy interceptor, append-only audit and an isolated sandbox for every tool call | Accepted |
| [005](005-stateless-streamable-http-mcp-and-eval-driven-ci-gates.md) | Stateless Streamable HTTP MCP and deterministic eval gates in CI | Accepted |

Format: Context → Decision → Rejected alternatives → Trade-offs and operational consequences. Supersede an ADR with a new one instead of editing a past decision.
