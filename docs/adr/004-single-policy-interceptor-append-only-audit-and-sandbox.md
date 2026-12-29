# ADR 004: A single policy interceptor, append-only audit, and an isolated sandbox

- **Status:** Accepted (Sprint 5)
- **Code:** `services/tool_interceptor.py`, `services/policy_engine.py`, `policies/tool_policy.json`, `models/policy_models.py`, `services/sandbox/`, `migrations/versions/20261229_04_policy_decisions.py`, `evals/adversarial_security_eval.py`, `docs/SECURITY_POLICY.md`

## Context

Tools were reachable from several places: graph nodes, the stdio MCP shim, and later the remote MCP endpoint and the tool router loop. Each place had its own partial checks. Authorization decisions were scattered and unaudited, so a prompt-injected model could reach an external side effect through whichever path checked least. Two tools run user-supplied numbers and documents, which is arbitrary-input code.

## Decision

- **One choke point:** every tool call, from any caller, goes through `guarded_tool_call(ctx, tool, args)`. It runs in this order:
  1. contract validation (strict Pydantic, `extra=forbid`)
  2. policy evaluation
  3. one append-only `policy_decisions` audit row
  4. HITL (`interrupt_fn`) for Tier-2
  5. execution: through the idempotency ledger for Tier-2, with a timeout for the rest
  6. resolution of the audit row
- **Policy as code:** `policies/tool_policy.json` (versioned and hashed) defines:
  - roles per tool, and a node allowlist (`tool_router`, `mcp_gateway`, `dispatch_notifications`, and so on)
  - tenant rules (`recipient_in_tenant`, `team_in_tenant`, `artifact_in_tenant`)
  - rate limits, plus outbound-content and secret-exfiltration scans

  Unknown tools and nodes are denied (fail closed), and so is an unreachable audit store.
- **Sandbox:** `run_unit_economics_model` and `extract_document_text` execute in a sandbox. In production that is Docker with no network, a read-only root, PID, memory and CPU limits, and a scratch-only filesystem. In development and CI a resource-limited subprocess backend is used. Output and stderr are size-capped and sanitised.
- **The model never approves.** Tier-2 tools always pause for a human. An approval is bound to a `request_hash`, so a payload swapped after approval is rejected.

## Rejected alternatives

- **Per-caller checks.** That is exactly what we had: N implementations that drift apart.
- **OPA/Rego sidecar.** It is more expressive, but it adds a service and a language for about 11 tools. The JSON document plus typed engine is reviewable in a pull request and dry-runnable through `POST /api/v1/admin/policy/dry-run`.
- **Mutable audit log.** An audit row that can be edited is not evidence. The table is append-only. Only the `resolution` and `resolved_at` fields of a row change, and only through the interceptor.

## Trade-offs and operational consequences

- **Every tool call costs one INSERT plus one UPDATE.** That is negligible next to a model call, and it buys a complete record of who called what, from which node, under which policy version.
- **Policy changes are code changes:** bump `version`, run the 46-case adversarial eval (gated in CI), deploy.
- **The local sandbox backend is weaker than Docker** (no network namespace). It is selected only outside production; `build_sandbox_runner` raises if the local backend is configured in production.
