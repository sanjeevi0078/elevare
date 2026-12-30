# Elevare Security Policy: Tool Policy-as-Code and Code-Execution Sandbox (Sprint 5)

This document covers the two controls that sit between the LLM and the outside world:

1. **Policy-as-Code interceptor.** Every tool call from the agent graph is checked by a deterministic, versioned policy before it runs. Every decision is written to an append-only audit table.
2. **Isolated sandbox.** Untrusted computation (founder-supplied formulas, PDF parsing, restricted Python) never runs in the API or worker process.

It also states plainly what the development backends do **not** protect against, and describes the required production architecture.

---

## 1. Policy-as-Code

| Piece | Location |
|---|---|
| Policy document (versioned JSON, default deny) | `policies/tool_policy.json` (`TOOL_POLICY_PATH`) |
| Schema | `contracts/policy.py` |
| Engine (pure, deterministic) | `services/policy_engine.py` |
| Interceptor (audit, rate limit, HITL, execution) | `services/tool_interceptor.py` → `guarded_tool_call()` |
| Audit table | `policy_decisions` (migration `20261229_04`) |
| Admin API | `GET /api/v1/admin/policy`, `POST /api/v1/admin/policy/dry-run`, `GET /api/v1/admin/policy/decisions` (admin role, caller's tenant only) |
| Red-team gate | `python -m evals.adversarial_security_eval --check` |

### 1.1 Load-time consistency (fails closed)

`PolicyEngine` refuses to start if any of these hold:

- a tool in `TOOL_REGISTRY` has no policy entry, or the policy names an unknown tool;
- a policy `tier` differs from the contract's `risk_tier`;
- an external-mutating or HITL tool is not `approval: required`;
- an `arg_rule` targets an argument the tool's input model does not have;
- a node allowlist names an unregistered tool.

A missing or invalid policy file makes the interceptor deny every call (`policy_unavailable`). It never falls back to allow.

### 1.2 Evaluation order (the first failing rule decides)

1. `unknown_tool`: the tool is not in the registry or the policy (catches hallucinated tools).
2. `role_not_permitted`: the actor role is not in the tool's `roles`.
3. `node_not_permitted`: the calling graph node is not allow-listed for this tool. The RAG synthesizer and the final-report node cannot reach mutating tools.
4. `contract_violation`: the arguments fail the strict Pydantic input model (`extra="forbid"`). For example, a smuggled `tenant_id` is rejected here.
5. `idempotency_key_mismatch`: for Tier-2 tools the key must equal `<run_id>:<tool_name>` for **this** run. This stops forged or cross-run keys from replaying an earlier approval.
6. Argument rules:
   - `team_in_tenant`: a `tenant:room` target must be the caller's tenant.
   - `recipient_in_tenant`: the recipient user must exist in the caller's tenant. Unknown ids and other tenants' ids give the same answer, so ids cannot be enumerated.
   - `recipient_not_self`: the caller cannot be the recipient.
   - `outbound_content_safe`: outbound text must pass the prompt-injection scanner and the secret patterns (AWS keys, `sk-` keys, GitHub/Slack tokens, JWTs, private keys, `password=`/`api_key=` assignments).
   - `artifact_in_tenant`: the artifact must belong to the caller's tenant.
7. `rate_limited`: the per-(tenant, actor, tool) sliding window is full. Only *admitted* calls count, and the error is retryable (`RATE_LIMITED`).
8. `approval_unavailable` / `approval_required`: Tier-2 tools need a human. If no HITL channel exists (an autonomous run) the call is denied, not executed.
9. `allowed`.

### 1.3 Risk matrix (shipped policy `2026-12-29.2`)

| Tool | Tier | Approval | Rate limit / h | Arg rules |
|---|---|---|---|---|
| validate_and_score_idea, score_idea_dimensions, get_market_profile, ecosystem_discovery_tool, find_funding_options, analyze_legal_requirements | read_only | none | 120 | – |
| find_compatible_cofounders | read_only | none | 60 | – |
| run_unit_economics_model | read_only (sandboxed) | none | 60 | – |
| extract_document_text | read_only (sandboxed) | none | 30 | artifact_in_tenant |
| send_team_notification | external_mutating | **required** | 20 | team_in_tenant, outbound_content_safe(message) |
| send_connection_email | external_mutating | **required** | 10 | recipient_in_tenant, recipient_not_self, outbound_content_safe(message, idea_context) |

Node allowlists follow least privilege. Each analysis node gets its one tool. `final_report` gets **none**: the old non-HITL "report ready" broadcast was removed. `dispatch_notifications` (the HITL gate) gets `send_team_notification`. `mcp_gateway` (Sprint 6) gets all 11 tools; each call is still authorized per tool.

### 1.4 Audit and replay safety

The interceptor writes one `policy_decisions` row per decision. Each row records the tenant, actor, role, run, node, tool, idempotency key, the args SHA-256 (never the raw args), the effect, rule, reasons, policy version, `counts_toward_rate_limit`, and the resolution (`approved` → `executed` / `failed`, or `rejected`).

LangGraph replays an interrupted node from the top on `Command(resume=...)`. To keep that replay safe:

- An admitted Tier-2 decision is keyed by the partial unique index `(tenant_id, run_id, idempotency_key)`.
  - On replay with the same args hash, the stored decision is returned (`replayed=true`). No new row is inserted, and the rate limit is not counted twice.
  - On replay with a *different* args hash, the call is denied with `idempotency_conflict`, so an approved payload cannot be swapped.
- The rate-limit check and the insert run in one transaction, behind a `pg_advisory_xact_lock` on the bucket, so concurrent callers cannot both take the last slot.
- `approval_requests` are still created by the worker through `ApprovalService.create_or_get_pending` (ON CONFLICT on the same key). The external side effect runs through the `IdempotencyLedger`, so it happens exactly once.
- `policy_decisions` is **append-only** at the database level (trigger `trg_policy_decisions_append_only`):
  - `DELETE` is rejected;
  - only `resolution` / `resolved_at` may change;
  - `rejected`, `executed` and `failed` are final.

  Note: if a ledger retry later succeeds after a recorded `failed`, the row stays `failed`. The ledger row is the source of truth for the side effect.

If the audit store is unreachable, the call is denied with `audit_unavailable`. Nothing runs unaudited.

### 1.5 Second caller: the remote MCP endpoint (Sprint 6)

`POST /mcp` (see `docs/MCP_SERVER.md`) is a second entry into the **same** interceptor, not a second path:
- the policy node is `mcp_gateway`, and the identity is the verified JWT principal;
- the same policy rules apply, with the same per-actor rate limits shared with graph calls;
- the same audit rows and the same IdempotencyLedger are used.

What MCP adds:
- Origin allowlisting (DNS-rebinding defense);
- a non-blocking HITL bridge. Approvals are `approval_requests.source='mcp'` rows carrying `request_hash`, and an approved call only executes if its arguments hash to the approved value (`approval_hash_mismatch` otherwise);
- gateway-level denials such as `meta_key_mismatch`, recorded as ordinary deny rows in `policy_decisions`.

`HITL_REQUIRE_DISTINCT_APPROVER=true` enforces four-eyes approval for graph and MCP approvals alike.

---

## 2. Code-execution sandbox

All untrusted computation goes through the `SandboxRunner` interface (`services/sandbox/`). The worker never needs to know which backend runs a job.

| Job | Used by |
|---|---|
| `unit_economics` | `run_unit_economics_model` (LTV, CAC payback, runway, TAM/SAM/SOM, ≤5 custom arithmetic formulas) |
| `pdf_extract` | `extract_document_text` and knowledge-base PDF ingestion. **No PDF parser runs in-process anymore.** |
| `python` | restricted Python, for future tools and for testing |
| `self_test` | isolation probes (used by the tests and the red-team eval) |

### 2.1 Guest-side layers (`sandbox/guest_entrypoint.py`, in every backend)

- A standalone stdlib program speaking JSON over stdin/stdout. It never imports Elevare code and never sees secrets.
- Static checks before execution:
  - **formulas** may contain only arithmetic and `min/max/abs/round/sqrt/log/exp` over named metrics, at most 200 characters;
  - **Python** is limited to an import allowlist (math, statistics, json, decimal, fractions, itertools, functools, re, datetime), with no `_`-prefixed attributes, no reflection builtins (`getattr`, `eval`, `exec`, `open`, `__import__`, …) and no dunder strings;
  - builtins are restricted.
- A PEP 578 audit hook, installed after the per-job pre-imports, denies:
  - sockets/DNS, subprocess/exec/spawn/fork/kill, ctypes, `urllib`/`http.client`;
  - imports of blocked modules;
  - writes outside the job's scratch dir, and reads outside the Python installation;
  - path mutations outside scratch.
- pypdf is warmed up on a tiny built-in PDF before hardening. Its lazy imports load (`pypdf.filters` imports `subprocess` for an optional JBIG2 decoder), but every process spawn stays blocked by audit events.
- Bounded output: a single JSON document, capped by `SANDBOX_MAX_OUTPUT_BYTES`. Errors are mapped to stable codes and stderr is redacted of host paths and kept to 500 characters or fewer.

Error codes are `TIMEOUT`, `MEMORY_LIMIT`, `OUTPUT_LIMIT`, `POLICY_VIOLATION`, `JOB_ERROR`, `INVALID_JOB`, `SANDBOX_UNAVAILABLE` and `SANDBOX_CRASHED`. They map onto `ToolErrorCode` in the tool envelope.

### 2.2 Backends

| `SANDBOX_BACKEND` | Where | Isolation boundary |
|---|---|---|
| `local` | **dev/test only** | A `python -I -B` child process in its own session, with a fresh scratch cwd and a minimal env (PATH, LANG, PYTHONHASHSEED, PYTHONDONTWRITEBYTECODE). rlimits: CPU, FSIZE 16 MB, NOFILE 64, no core dumps. A wall-clock kill of the process group. A memory watchdog. |
| `docker` | dev (opt-in profile) / production via the runner service | Container flags: `--network=none --read-only --tmpfs /tmp:noexec,nosuid,nodev,16m --cap-drop=ALL --security-opt=no-new-privileges --user=65534:65534 --ipc=none --pids-limit --memory(=swap) --cpus --ulimit nofile/fsize/core --log-driver=none --rm`. Optional `--runtime=runsc`. No volumes, no socket. |
| `remote` | production worker → Sandbox Runner service | The worker-side client (`services/sandbox/remote_backend.py`): `POST {SANDBOX_REMOTE_URL}/v1/jobs` with a bearer `SANDBOX_REMOTE_TOKEN`. The URL must pass the model gateway's air-gap guard, with public hosts never allowed. Fails closed: timeout → `TIMEOUT`; transport error, 5xx, 401/403 → `SANDBOX_UNAVAILABLE`; 400/422 → `INVALID_JOB`; oversized, non-JSON, wrong-job or schema-invalid replies → `SANDBOX_CRASHED`. Redirects are never followed. |
| `disabled` | anywhere | Every job returns `SANDBOX_UNAVAILABLE`. |
| `auto` (default) | – | `docker` when `ENVIRONMENT=production`, otherwise `local`. |

**Hard fail.** `ENVIRONMENT=production` with `SANDBOX_BACKEND=local` is rejected at startup, both by the `Settings` validator and by `build_sandbox_runner`.

#### Known limits of the `local` backend (why it is dev/test only)

- It **shares the host kernel and user.** The audit hook and AST checks are in-interpreter defenses. A CPython or C-extension bug could bypass them.
- **Memory** is enforced by a watchdog thread, because macOS does not allow `RLIMIT_AS`. Incremental growth is killed at the limit (`MEMORY_LIMIT`). A single huge allocation made while the GIL is held can overshoot (about 600 MB was seen with a 256 MB limit) before the kill.
- There is no network namespace. Network denial depends on the audit hook.

### 2.3 Docker socket decision

- **Local development only.** The `docker-compose.yml` service `worker-sandbox-dev`, under the opt-in profile `dev-sandbox`, mounts `/var/run/docker.sock` and runs `SANDBOX_BACKEND=docker`. Its `ENVIRONMENT=development` is pinned and not interpolated.
  - Start it with `docker compose --profile dev-sandbox up sandbox-image worker-sandbox-dev`, after stopping the default `worker`.
  - It uses the `dev-sandbox` Dockerfile target, the only image with a docker CLI. The default build target `production` has none.
- **The default `worker` and `backend` never mount the socket.** A test (`tests/test_sandbox.py::test_docker_socket_is_only_mounted_by_dev_only_profile`) enforces this.
- In production, `auto` resolves to `docker`, but there is no socket and no CLI, so sandboxed tools fail closed (`SANDBOX_UNAVAILABLE`) until the runner service below exists.

### 2.4 Production architecture (required before enabling sandboxed tools in prod)

```
 worker (no docker socket, no CLI)            Sandbox Runner microservice (separate host/node pool)
 ───────────────────────────────              ────────────────────────────────────────────────────
 SandboxRunner ── RemoteBackend ──mTLS──▶     POST /v1/jobs  {job, payload, limits}
   (same interface; worker holds only           ├─ authN: workload identity (mTLS / SPIFFE)
    a scoped client credential)                 ├─ validates job name + limits (caps server-side)
                                                ├─ launches guest image under gVisor (runsc):
                                                │    --network=none, read-only rootfs, tmpfs,
                                                │    cap-drop ALL, no-new-privileges, uid 65534,
                                                │    pids/mem/cpu limits, per-job container, --rm
                                                └─ returns the guest's JSON (size-capped)
```

- **gVisor (`runsc`).** It puts a user-space kernel between the guest and the host kernel, which removes the shared-kernel risk the `local` backend has.
- **A separate service.** Only the runner talks to a container runtime. The worker has **zero** Docker socket access. A compromised worker can submit jobs but cannot start arbitrary containers, mount host paths or reach the runtime API.
- The runner runs on a dedicated node pool with egress denied at the network layer, so the guest's `--network=none` is not the only egress control. It has no access to the application DB, Redis or secrets.
- The guest image is pinned by digest and rebuilt with dependency updates. The runner enforces the limits itself and ignores client-supplied values above its caps.
- **Worker side: built.** `SANDBOX_BACKEND=remote` selects `RemoteSandboxRunner`, a `SandboxBackend` behind the unchanged `SandboxRunner`, so tools, policy and tests do not change. `tests/test_sandbox_remote_backend.py` covers every fail-closed branch and a real TCP round trip, including a read timeout, against a stub runner on 127.0.0.1.
- **Not built yet:** the runner service itself, and mTLS / workload identity. Today the client authenticates with a bearer token, over HTTPS when the URL is `https`. Client certificates are the next step before production.

---

## 3. Verification

```bash
pytest tests/test_policy_engine.py tests/test_sandbox.py tests/test_sandbox_remote_backend.py tests/test_mcp_streamable_http.py -v
# CI builds sandbox/Dockerfile.sandbox and runs tests/test_sandbox.py with REQUIRE_DOCKER_SANDBOX=1, so the live
# Docker isolation probes (no network/DNS/fork/subprocess/ctypes, uid 65534, no host secrets) fail instead of skipping.
python -m evals.adversarial_security_eval --check   # 46 red-team cases, gate = 100%
```

## Related

- Design rationale: [ADR 004: single policy interceptor, append-only audit and sandbox](adr/004-single-policy-interceptor-append-only-audit-and-sandbox.md).
- The Operator Console (`/console`) shows the active policy version, the append-only `policy_decisions` log (admin) and the HITL approval queue. It is served with a strict same-origin CSP (`default-src 'self'`, no inline script, `frame-ancestors 'none'`).
