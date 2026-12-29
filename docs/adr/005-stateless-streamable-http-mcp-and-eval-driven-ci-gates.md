# ADR 005: Stateless Streamable HTTP MCP and eval-driven CI gates

- **Status:** Accepted (Sprints 6 and 7)
- **Code:** `api/mcp.py`, `services/mcp/`, `services/tool_router_loop.py`, `evals/trajectory_eval.py`, `evals/slm_benchmark.py`, `evals/baselines/`, `.github/workflows/ci.yml` (`eval-gate`), `docs/MCP_SERVER.md`, `docs/EVAL_BENCHMARKS.md`

## Context

External agents should be able to call Elevare's tools. The original stdio MCP server ran with the operator's ambient credentials and bypassed tenancy. Separately, we were about to fine-tune a router SLM, and nothing in CI could tell whether a change broke the agent runtime, the graders, or the model.

## Decision

**MCP:**

- **Transport:** a remote, **stateless** Streamable HTTP endpoint (`POST /mcp`, JSON-RPC 2.0, spec versions 2025-03-26 through 2025-11-25). Every request carries an Elevare access token.
- **Request checks:** Origin allowlist (DNS-rebinding defence), content-type, Accept, body-size and protocol-version checks. Batches are rejected.
- **Tools:** advertised from the policy engine's node allowlist for `mcp_gateway`, and every call goes through the same interceptor (ADR 004).
- **Tier-2 calls** return `APPROVAL_REQUIRED` and create an `approval_requests` row with `source='mcp'` bound to a request hash. Once a human approves, the client simply re-calls the tool. No server-side session is needed.

**Eval gates.** Four deterministic CI gates:

1. adversarial security eval (46/46)
2. retrieval bench (hybrid must beat both single modes)
3. trajectory eval: 28 scenarios through the real tool router loop, policy, ledger, RAG and durable HITL gate, plus 6 negative controls that must be **caught**
4. SLM benchmark grader self-test: a mock oracle where gold must score 100% and every corruption class must be caught

Thresholds and the held-out dataset's SHA-256 are versioned in `evals/baselines/`.

## Rejected alternatives

- **Stateful MCP sessions / SSE transport.** Sticky sessions break horizontal scaling and add a session store. Approval state already lives in PostgreSQL.
- **Keep stdio as the production path.** It has no per-call identity and no tenancy. It survives only as a dev shim that refuses to run in production.
- **Gate CI on live model scores.** That is non-deterministic and needs a model server in CI. Worse, a mock's numbers would get quoted as model quality ("mock-number washing").
- **LLM-as-judge in CI.** The optional chat judge must pass a calibration set at ≥ 90% agreement or its score is dropped, and it never gates.

## Trade-offs and operational consequences

- **Re-call semantics push work to MCP clients.** A client must retry after approval. This is documented and enforced by `request_hash`.
- **CI proves the runtime and the graders, not the model.** Live numbers come from `slm_benchmark.py --provider openai_compatible` and `--compare`. The docs keep "Deterministic CI gates" and "Live SLM results (pending)" in separate sections, and `--compare` refuses mock runs.
- **Changing a baseline is a reviewed change.** Lowering a threshold to turn a red gate green is explicitly disallowed in `evals/baselines/README.md`.
