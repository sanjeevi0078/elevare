# ADR 001: PostgreSQL durable execution over SQLite and Temporal

- **Status:** Accepted (Sprint 3, 2026-12-28)
- **Code:** `services/checkpointer.py`, `services/idempotency.py`, `workers/agent_worker.py`, `models/durable_models.py`, `migrations/versions/20261228_02_durable_execution_and_hitl.py`

## Context

The six-node idea workflow makes slow, failure-prone model and tool calls, and two of its tools act on the outside world (team notifications, connection emails). v1 ran the graph in-process with SQLite memory:

- A crashed worker lost the run.
- A retry could send the same email twice.
- No human could pause a run before an external side effect.

We already run PostgreSQL for tenants and RBAC (Sprint 1).

## Decision

- **Runs:** each run is a PostgreSQL `AgentRun` row executed by a Redis Streams worker (`XREADGROUP`, `XAUTOCLAIM` for orphaned messages, a dead-letter stream for poison jobs).
- **State:** graph state is checkpointed per node through LangGraph's Postgres saver. `scope_thread_id` binds every checkpoint thread to a tenant.
- **Side effects:** external calls go through a transactional `IdempotencyLedger` keyed on `(tenant_id, idempotency_key)`, with the canonical key `<run_id>:<tool_name>`, a request hash, and stale-lease reclamation.
- **HITL:** human approval uses native LangGraph `interrupt()` and `Command(resume=…)`, persisted as `approval_requests`.
- **SSE:** clients replay progress from `agent_run_events` with `Last-Event-ID`.

## Rejected alternatives

- **Keep SQLite.** It has a single writer and no row-level locking for the ledger lease, and it cannot share state between an API process and workers. It was removed in Sprint 1.
- **Temporal.** It offers the strongest workflow guarantees, but it is a second stateful cluster to run (server, history store, workers, SDK versioning) for a six-node graph. Its replay model would also have to coexist with LangGraph's own state. That cost isn't justified at this scale.
- **Celery or RQ with our own state tables.** These give us retries but not checkpoints. We would have rebuilt node-level resume by hand.

## Trade-offs and operational consequences

- **Exactly-once means at-least-once plus a ledger.** Nodes can re-run after a crash (the crash-recovery test proves completed nodes are skipped and the interrupted node retries). Only ledger-guarded tools are protected from duplication, so every new external tool must go through `execute_idempotent_tool`.
- **Checkpoint tables grow.** They need a retention job; it is not yet automated.
- **Redis is in the critical path for dispatch, not for state.** If Redis is lost, runs stop being picked up but none are lost. They can be re-enqueued from `AgentRun` rows.
- **One database means one blast radius.** PostgreSQL holds tenants, checkpoints, the ledger, audit rows and the knowledge base. Backups and connection pooling (the checkpointer uses its own pool behind an advisory lock) matter more than with split stores.
