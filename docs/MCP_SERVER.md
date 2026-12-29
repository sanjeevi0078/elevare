# Elevare MCP Server: Remote Stateless Streamable HTTP (Sprint 6)

Elevare exposes its 11 contract-defined tools to MCP clients at **`POST /mcp`**. This uses the Streamable HTTP transport in **stateless JSON mode**: each POST carries one JSON-RPC message and gets one `application/json` reply. No `Mcp-Session-Id` is issued, so any replica can serve any request.

| Piece | Location |
|---|---|
| HTTP transport + request checks | `api/mcp.py` |
| JSON-RPC framing, version negotiation | `services/mcp/protocol.py` |
| `tools/list` generated from `TOOL_REGISTRY` | `services/mcp/tool_catalog.py` |
| Method dispatch: the only `tools/call` path | `services/mcp/dispatcher.py` → `services/tool_interceptor.guarded_tool_call` |
| Approval (HITL) over HTTP | `services/mcp/approval_bridge.py` |
| Dev-only stdio shim (deprecated) | `mcp_server.py` |
| Tests | `tests/test_mcp_streamable_http.py`, MCP cases in `evals/adversarial_security_eval.py` |

## 1. Connecting a client

```json
{
  "mcpServers": {
    "elevare": {
      "type": "http",
      "url": "https://your-elevare-host/mcp",
      "headers": { "Authorization": "Bearer <elevare access token>" }
    }
  }
}
```

Get an access token from `POST /api/v1/auth/login`. Refresh tokens are rejected with 401. Tenant and role always come from the verified token and the user's database record, never from the message.

```bash
curl -s https://host/mcp \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" -H "MCP-Protocol-Version: 2025-06-18" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## 2. Request pipeline

Checks run in this order, and the first failure wins:

| # | Check | Failure |
|---|---|---|
| 1 | `Origin` must be in `MCP_ALLOWED_ORIGINS` (falls back to `CORS_ORIGINS`) when the header is present. This is the DNS-rebinding defense. It runs before auth, so a hostile page learns nothing about tokens. A request without `Origin` (a non-browser client) is allowed. | 403 |
| 2 | Bearer **access** JWT via `get_current_principal` | 401 + `WWW-Authenticate: Bearer realm="elevare-mcp"` |
| 3 | `Content-Type: application/json` | 415 |
| 4 | `Accept` must allow `application/json` | 406 |
| 5 | Body ≤ `MCP_MAX_BODY_BYTES` (1 MiB) | 413 |
| 6 | A single JSON-RPC 2.0 object. Batches are rejected (removed in 2025-06-18). Request ids must be a string or integer. | 400 + `-32700` / `-32600` |
| 7 | `MCP-Protocol-Version` (every message except `initialize`) | 400 + `-32600` |

Notifications (such as `notifications/initialized`) and stray client responses get `202` with an empty body. `GET /mcp` (server-initiated SSE) and `DELETE /mcp` (session end) are not offered and return `405 Allow: POST`.

### Protocol versions
- Supported versions: `2025-11-25`, `2025-06-18`, `2025-03-26`.
- `initialize` echoes the client's version if it is supported, and otherwise offers `2025-11-25`.
- **Header modes:**
  - **Default (`MCP_STRICT_PROTOCOL_HEADER=false`, per the spec):** a missing header means `2025-03-26`.
  - **Strict (`true`):** the header is required after `initialize`.
- **An unsupported value gets 400 in both modes.**

### Methods
`initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`. Anything else gets `-32601`.

## 3. Discovery (`tools/list`)

Every field is generated from `contracts/tools.py`:
- `name`
- `title`
- `description`: includes `Use when:` and `Do not use when:`
- `inputSchema`: the Pydantic JSON Schema, Draft 2020-12, with `additionalProperties: false`
- `outputSchema`: the `structuredContent` envelope, with `data` typed by the tool's output model
- `annotations`: `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`
- `_meta`: `io.elevare/risk_tier`, `io.elevare/requires_hitl`, `io.elevare/version`, `io.elevare/timeout_seconds`

The list is **filtered by policy**: only tools that the caller's role may use from the `mcp_gateway` node are advertised. Hiding a tool is not authorization. A blind call to a hidden or unknown tool still goes through the interceptor, is denied, and is audited.

## 4. `tools/call` contract

```json
{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{
  "name":"send_connection_email",
  "arguments":{"recipient_user_id":42,"message":"Want to compare notes on the pilot?"},
  "_meta":{"run_id":"<uuid>","idempotency_key":"<uuid>:send_connection_email",
           "traceparent":"00-<32 hex>-<16 hex>-01"}}}
```

| `_meta` field | Rule |
|---|---|
| `run_id` | A UUID. **Required for Tier-2 tools.** Optional for read-only tools; the server generates one if it is missing. |
| `idempotency_key` | Tier-2 only. Added to `arguments` if absent. If `arguments.idempotency_key` differs, the call is **denied and audited** (`meta_key_mismatch`). It must equal `<run_id>:<tool_name>`. |
| `traceparent` | W3C trace context. The server's `mcp.tools/call` span becomes its child, and tool spans nest beneath it. A malformed value starts a new trace. The HTTP `traceparent` header is used as a fallback. |

**Single execution path.** The dispatcher builds `CallerContext(tenant, role, actor from the JWT, node="mcp_gateway")` and calls `guarded_tool_call`. That is the same PolicyEngine, the same append-only `policy_decisions` audit, and the same IdempotencyLedger used by the agent graph. Nothing in `services/mcp/` imports or calls a tool function directly.

**Results.** Every tool outcome is a `CallToolResult`:
- `content`: a text block holding the JSON
- `structuredContent`: the envelope `{ok, tool_name, code, message, retryable, data, idempotency_key, replayed, latency_ms, policy{decision_id, rule_id, effect, version, replayed}, approval}`
- `isError`

| `code` | Meaning |
|---|---|
| `null` | success |
| `POLICY_DENIED` | the policy refused the call (cross-tenant, role, node, outbound content, rejected approval, …) |
| `VALIDATION_ERROR` | the arguments failed the strict contract (for example, a smuggled `tenant_id`) |
| `RATE_LIMITED` | per-actor window full (retryable) |
| `APPROVAL_REQUIRED` | Tier-2 call is waiting on a human; see §5 |
| `IDEMPOTENCY_CONFLICT` | the same key was used with different arguments, or the arguments differ from those approved |
| `NOT_FOUND`, `TIMEOUT`, `INTERNAL_ERROR`, … | tool-level outcomes |

JSON-RPC errors are used only for protocol faults (`-32600`, `-32601`, `-32602`, `-32603`).

## 5. Approvals (HITL) over HTTP

The server never holds a request open waiting for a human.

1. **First call:** the interceptor writes the decision (`require_approval`), keyed on `(tenant_id, run_id, idempotency_key)`. The bridge creates a tenant-scoped `PENDING` row in `approval_requests` with `source='mcp'`, `mcp_run_id`, and `request_hash = sha256(canonical arguments)`. The client gets `isError: true`, `code: "APPROVAL_REQUIRED"`, plus `approval.approval_id`, `decision_endpoint` and `resume`. **Nothing executes.**
2. **A repeat call before the decision** returns the same `approval_id`. It adds no new decision row, no new approval row, and no second rate-limit count.
3. **A person approves or rejects** with `POST /api/v1/agent/approvals/{approval_id}/decision`. For MCP rows the response is `resume_mode: "mcp_recall"`; there is no graph to resume. With `HITL_REQUIRE_DISTINCT_APPROVER=true`, the requester cannot decide their own call (403).
4. **The identical call again:**
   - The bridge checks `request_hash == sha256(current arguments)`, for every status and before any executor. This applies even on the first call after approval, when the IdempotencyLedger has no row yet.
   - If the hashes match, the call runs through `execute_idempotent_tool`. It executes **exactly once**; later identical calls return the stored result (`replayed: true`).
   - A changed payload gets `IDEMPOTENCY_CONFLICT`. The keyed decision catches it first (`idempotency_conflict`), and the approval hash check is a second layer (`approval_hash_mismatch`). Either way it is denied and audited, and nothing executes.
   - A rejected approval returns `POLICY_DENIED` with the reviewer's reason, on every call.

Migration `20261230_05` adds `source`, `mcp_run_id` and `request_hash` to `approval_requests` and makes `run_id` and `thread_id` nullable. The constraint `ck_approval_source_shape` enforces the two valid shapes:
- graph approvals have `run_id` and `thread_id`, and no `mcp_run_id`;
- MCP approvals have `mcp_run_id` and `request_hash`, and no `run_id`.

A partial unique index on `(tenant_id, mcp_run_id, idempotency_key) WHERE source='mcp'` makes creation idempotent.

## 6. Configuration

| Setting | Default | Notes |
|---|---|---|
| `MCP_ENABLED` | `true` | `false` makes `/mcp` return 404 |
| `MCP_ALLOWED_ORIGINS` | `[]` → `CORS_ORIGINS` | comma-separated; `*` is refused in production |
| `MCP_MAX_BODY_BYTES` | `1048576` | |
| `MCP_STRICT_PROTOCOL_HEADER` | `false` | see §2 |
| `HITL_REQUIRE_DISTINCT_APPROVER` | `false` | four-eyes approval for every Tier-2 call (graph and MCP) |

## 7. Not in scope: enterprise SSO via OAuth discovery

Sprint 6 authenticates MCP clients with Elevare-issued bearer JWTs set as client headers. The extension point for enterprise SSO is the MCP authorization spec:
- Serve **RFC 9728 Protected Resource Metadata** at `/.well-known/oauth-protected-resource`, listing the organization's OAuth 2.1 / OIDC authorization server(s).
- Add `resource_metadata="…"` to the 401 `WWW-Authenticate` challenge.
- Validate audience-bound tokens (RFC 8707 resource indicators).
- Map IdP claims to an Elevare `Principal` (tenant, role) inside `mcp_principal`. The dispatcher and interceptor would not need to change.

## 8. Stdio shim (dev only, deprecated)

`ELEVARE_MCP_TOKEN=<access jwt> python mcp_server.py` serves newline-delimited JSON-RPC on stdio. It:
- resolves the token exactly like the HTTP endpoint;
- forwards every message to the same `McpDispatcher`;
- **refuses to start with `ENVIRONMENT=production`.**
