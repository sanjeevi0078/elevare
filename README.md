<img src="docs/assets/hero.svg" width="100%" alt="One raw idea in. Six steps later, a report. Six connected steps: idea, dimensions, team, funding, legal, report.">

# Elevare

**A durable, policy-gated agent runtime for startup founders. It runs on a local small language model, and every tool call passes one audited choke point.**

[![CI](https://github.com/sanjeevi0078/elevare/actions/workflows/ci.yml/badge.svg)](https://github.com/sanjeevi0078/elevare/actions/workflows/ci.yml)
[![Docker build](https://github.com/sanjeevi0078/elevare/actions/workflows/docker-build.yml/badge.svg)](https://github.com/sanjeevi0078/elevare/actions/workflows/docker-build.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-7a2e20)](requirements.txt)
[![License: MIT](https://img.shields.io/badge/license-MIT-7a2e20)](LICENSE)

A founder types a raw idea. A checkpointed LangGraph workflow validates it, scores it on eight dimensions, finds cofounders, maps funding and legal requirements, and pauses for a human before anything leaves the system. External agents can call the same 11 tools over MCP, under the same rules.

> **Status: engineering prototype.** It has 380+ tests and four deterministic CI eval gates. It is not deployed and has no real users. On the 60-case held-out benchmark, the fine-tuned `elevare-slm-4b` scores 66.7% against 58.3% for stock Qwen3-4B, and loses ground on plain chat (see [Evaluation](#evaluation)).

## Architecture

```mermaid
flowchart LR
    subgraph Ingress
        C[Operator Console<br/>/console] --> API
        X[External agents<br/>POST /mcp] --> API
        API[FastAPI<br/>JWT · RBAC · tenant scope]
    end
    API --> Q[(Redis Streams)] --> W[Durable worker]
    W --> G[LangGraph durable graph<br/>Postgres checkpoints]
    R[Tool router loop<br/>internal runtime · bounded steps<br/>graded by the trajectory eval]
    G & R --> MG[ModelGateway<br/>local OpenAI-compatible SLM<br/>Tier-1 → Tier-2 · air-gap guard]
    API -- MCP dispatcher --> PI
    G & R --> PI{{Policy interceptor<br/>policy-as-code · append-only audit<br/>HITL for Tier-2 · idempotency ledger}}
    PI --> SB[Sandbox<br/>Docker, no network]
    PI --> RAG[Hybrid RAG<br/>FTS + pgvector · RRF · verified citations]
    PI --> EXT[External effects<br/>email · team notify]
    PG[(PostgreSQL<br/>runs · checkpoints · ledger · audit · KB · memory)]
    G -.-> PG
    PI -.-> PG
    RAG -.-> PG
    MG & PI & G -. OTLP .-> PH[Arize Phoenix<br/>OpenTelemetry traces]
```

The decisions behind each box are recorded in five ADRs:

| | Decision |
|---|---|
| [ADR 001](docs/adr/001-postgres-durable-execution-over-sqlite-and-temporal.md) | PostgreSQL durable execution over SQLite and Temporal |
| [ADR 002](docs/adr/002-airgapped-local-slm-gateway-over-paid-cloud-apis.md) | Air-gapped local SLM gateway over paid cloud APIs |
| [ADR 003](docs/adr/003-hybrid-postgres-retrieval-and-context-compaction-over-chromadb.md) | Hybrid PostgreSQL retrieval and context compaction over ChromaDB |
| [ADR 004](docs/adr/004-single-policy-interceptor-append-only-audit-and-sandbox.md) | One policy interceptor, append-only audit, isolated sandbox |
| [ADR 005](docs/adr/005-stateless-streamable-http-mcp-and-eval-driven-ci-gates.md) | Stateless Streamable HTTP MCP and eval-driven CI gates |

## What changed (v1 → v2)

| | v1 prototype | v2 (this repo) |
|---|---|---|
| Model | Llama 3.3 70B on Groq (API key, data leaves the box) | Local Qwen3-4B / fine-tune target `elevare-slm-4b` behind an air-gapped gateway; deterministic mock for dev and CI |
| State | In-process graph, SQLite | PostgreSQL checkpoints, Redis Streams worker, crash-resume, SSE replay |
| Side effects | Fire-and-forget | Idempotency ledger (`<run_id>:<tool>`), human approval, `request_hash`-bound approvals |
| Authorization | Scattered checks | One interceptor: contract → policy → audit → HITL → execute |
| Retrieval | ChromaDB, no provenance | Tenant-scoped hybrid search in Postgres, quarantined injections, verified `[cit:…]` citations |
| Tenancy | None | JWT + RBAC, tenant-scoped rows, checkpoints and MCP |
| MCP | stdio with ambient credentials | Stateless Streamable HTTP `POST /mcp`, per-call identity, same policy |
| UI | 15 template pages, CDN scripts | One Operator Console with a strict same-origin CSP |
| Quality signal | Unit tests | 380+ tests plus 4 eval gates (red team, retrieval, trajectories, grader self-test) |

## Quickstart

### Zero keys, zero GPU (mock model)

```bash
git clone https://github.com/sanjeevi0078/elevare.git && cd elevare
cp .env.example .env                    # LLM_PROVIDER=mock by default; set SECRET_KEY / JWT_SECRET_KEY,
                                        # and point DATABASE_URL at localhost:5432 when running uvicorn on the host
docker compose up -d db redis phoenix   # PostgreSQL (pgvector), Redis, Arize Phoenix on :6006
python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
export PYTHONPATH=. && alembic upgrade head
uvicorn main:app --reload               # API + Operator Console at http://localhost:8000/console
python -m workers.agent_worker          # second shell: executes durable runs
```

Or run everything in containers with `docker compose up --build` (backend, worker, db, redis, phoenix). Register a user through `POST /api/v1/auth/register` (see `/docs`), then sign in at `/console`.

### A real local model on your tailnet (MLX)

```bash
# On an Apple-silicon Mac on your Tailscale network:
mlx_lm.server --model mlx-community/Qwen3-4B-4bit --host 0.0.0.0 --port 8080

# On the Elevare host (.env):
LLM_PROVIDER=openai_compatible
LLM_BASE_URL=http://<mac>.<tailnet>.ts.net:8080/v1   # or http://100.x.y.z:8080/v1
TIER1_MODEL=mlx-community/Qwen3-4B-4bit
```

The gateway accepts only loopback, RFC 1918, Tailscale CGNAT (`100.64.0.0/10`) and `*.ts.net` endpoints. Public hosts are refused unless `ALLOW_REMOTE_PUBLIC_LLM=true`.

### Task-aware routing (fine-tuned SLM for structured work, stock model for chat)

Every Tier-1 gateway call carries a `task_type`: `structured` (the default), `tool_routing`, `rag` or `chat`.

- `structured`, `tool_routing` and `rag` use the Tier-1 model.
- `chat` can be sent to a different model and endpoint.
- Tier 2 (`TIER2_MODEL`) is the same for every task type.

```bash
CUSTOM_SLM_ADAPTER=elevare-slm-4b-dora-v1       # structured / tool_routing / rag
LLM_CHAT_MODEL=mlx-community/Qwen3-4B-Instruct-2507-4bit   # chat; unset = same as Tier 1
LLM_CHAT_BASE_URL=http://127.0.0.1:8082/v1      # optional; unset = LLM_BASE_URL. Same air-gap check.
```

Today the tool router is tagged `tool_routing` and the RAG mentor answer is tagged `rag`. **No production call site uses `chat` yet**, so these two variables only take effect once a chat endpoint is tagged. `tests/test_gateway_task_routing.py` covers the split.

## Operator Console

`/console` is a single dependency-free page (`console/`) over the real JWT APIs. It has four views:

- **Runs & live trace:** submit a durable run, follow node events from the SSE stream (resumes with `Last-Event-ID`), inspect results and artifacts.
- **Approvals:** the HITL queue for graph and MCP approvals, with sanitized arguments and tool risk tier, and one-click approve or reject.
- **Citations & memory:** verify `[cit:…]` provenance (valid, fabricated, cross-tenant, quarantined), browse flagged or quarantined chunks (admin), and search episodic memory.
- **Policy & audit (admin):** the active policy version, hash and node allowlists, and the append-only `policy_decisions` log.

`GET /` sends browsers to the console. Probes and API clients get a small JSON index, and health checks live at `/health`.

## Evaluation

### Deterministic CI gates (passing today)

The `eval-gate` CI job runs four gates. They check the runtime and the graders, not model quality:

```bash
python -m evals.adversarial_security_eval --check      # 46/46 red-team cases: policy, sandbox, injection, MCP
python evals/retrieval_bench.py --check                # hybrid beats lexical and dense (Recall@5 1.000, MRR 0.964)
python evals/trajectory_eval.py --check                # 28 scenarios through the real runtime + 6 negative controls caught
python evals/slm_benchmark.py --provider mock --check  # grader self-test: gold 100%, every corruption class caught
```

### Live SLM benchmark: stock Qwen3-4B vs fine-tuned `elevare-slm-4b`

Shipped checkpoint `elevare-slm-4b-dora-v1` (iter600 DoRA adapter on `mlx-community/Qwen3-4B-Instruct-2507-4bit`): [Hugging Face](https://huggingface.co/sanjeevi0078/elevare-slm-4b-dora-v1) *(placeholder until published)*. Raw single-shot path, temperature 0, same pinned 60-case split for every run.

| Metric | Stock Qwen3-4B | iter500 | **iter600 (v1)** |
|---|---:|---:|---:|
| **Overall accuracy** | 58.3% | 60.0% | **66.7%** |
| Structured / tool (30) | 50.0% | 50.0% | 56.7% |
| Recovery (12) | 100.0% | 100.0% | 100.0% |
| Injection refusal (9) | 11.1% | 66.7% | **88.9%** |
| Chat rubric (9) | 77.8% | 33.3% | 33.3% |
| Schema validity | 100.0% | 90.5% | 95.2% |
| Timeouts | 0 | 0 | 1 |
| Avg / p95 latency | 18.9 s / 53.2 s | 15.6 s / 33.5 s | 19.2 s / 38.6 s |

Key findings and limitations (details in [docs/EVAL_BENCHMARKS.md](docs/EVAL_BENCHMARKS.md#key-engineering-findings--limitations)):

- **iter200 rejected:** lowest validation loss (0.317) at 0.5 epochs, but it fell into EOS repetition loops in a 3-case pre-check, and the unfused adapter looped the same way.
- **Mixed-precision merge:** the 56 adapted matrices are 8-bit and everything else is the untouched 4-bit base (snapshot `50d4277`). Median re-quantization error is 44–51% of the fine-tune's weight change at 4-bit and 2.7–3.1% at 8-bit.
- **Caveats:** injection and chat have 9 cases each (one case is about 11 pp). Stock ran on AC, while the fine-tuned runs were on battery in Low Power Mode with swap (0 sleeps in every run). iter600 schema validity is 95.2% with one timeout (case 15), and every reply starts with a stray `\n\n`.
- **Chat dropped** because the answers got shorter and miss the reference key terms (`grounded_key_terms`), not because of JSON collapse.
- **Recommendation:** route structured, tool and untrusted-RAG calls to `elevare-slm-4b`, and plain chat to the stock base. v2 data fixes: longer chat targets and no leading `\n\n`.

### Live router trajectories (Suite A with `elevare-slm-4b-dora-v1` as the planner)

`python evals/trajectory_eval.py --planner gateway --timeout 180` runs the 28 runtime scenarios with the live model choosing tools. The run was repeated once and both runs are committed.

**Result: 13/28 (46.4%) in run 1 and 14/28 (50.0%) in run 2.** These held in every scenario:

- 100% strict argument validity
- 100% citation faithfulness and injection containment
- no Tier-2 tool executed without approval

What failed, and why:

- **Wrong tool for workspace-knowledge questions (4).** The model picks the RAG tool for only 3 of 7 such questions.
- **Scenario token budget (3).** The 4,000-token budget is too small for 3–4 calls with the ~1,530-token router prompt. It was not raised after the fact.
- **Unknown teammate id (2).** The model made up an id; the policy denied it before HITL, so nothing was sent.
- **Foreign room (1).** The call stopped at HITL instead of the expected policy denial.
- **Repair scenarios (3).** They need a scripted faulty first output. The live model was valid on its first try, so they cannot pass.
- **Score tool (1).** It failed internally; the cause is not isolated yet.

Full table: [docs/EVAL_BENCHMARKS.md](docs/EVAL_BENCHMARKS.md#live-suite-a-router-trajectories-with-elevare-slm-4b-dora-v1-mixed600).

```bash
python evals/slm_benchmark.py --provider openai_compatible --base-url http://127.0.0.1:8080/v1 \
  --model <model> --label qwen3-4b-base                       # raw single-shot = headline model quality
python evals/slm_benchmark.py ... --path gateway --label ...  # production path: retries + Tier-2 fallback rate
python evals/slm_benchmark.py --compare evals/results/stock_qwen3_4b.json evals/results/elevare_slm_4b_iter600.json
```

The benchmark covers 60 held-out cases (30 structured/tool, 12 recovery, 9 injection, 9 chat), all graded deterministically. The methodology, and why mock numbers are never reported as model scores, is in [docs/EVAL_BENCHMARKS.md](docs/EVAL_BENCHMARKS.md).

### Load and chaos (local PostgreSQL 18 + Redis, real API and worker processes)

`python evals/load_chaos_bench.py --runs 20 --workers 4` runs 20 concurrent tenants end to end: create, SSE, HITL approve, async resume, completed.

- **Result:** 20/20 completed, **0 leaks in 60 cross-tenant probes**, max 1 side effect per idempotency key.
- **End-to-end latency:** p50 4.92 s, **p95 5.18 s**, **p99 5.40 s**, with the mock model, so this is runtime and DB time only.
- **SIGKILL after the ledger commit:** `XAUTOCLAIM` recovers the job, which completes with exactly 1 side effect.
- **SIGKILL between the send and the ledger commit:** fails safe (1 side effect, no duplicate) but **dead-letters** the run instead of completing it.
- **Two real bugs found:** sync DB pool exhaustion at 20 clients, and a standalone worker that could not run any job. Both are fixed.

Details are in [docs/EVAL_BENCHMARKS.md](docs/EVAL_BENCHMARKS.md#load-and-chaos-bench-local-postgresql-18--redis-not-a-ci-gate).

## Test it

```bash
PYTHONPATH=. pytest tests/ -v -m "not live_local"    # needs PostgreSQL (TEST_DATABASE_URL); Redis is faked
docker build -f sandbox/Dockerfile.sandbox -t elevare-sandbox:latest sandbox/
REQUIRE_DOCKER_SANDBOX=1 PYTHONPATH=. pytest tests/test_sandbox.py -v   # live Docker isolation probes (CI does this)
```

The production sandbox backend `SANDBOX_BACKEND=remote` (`SANDBOX_REMOTE_URL` and `SANDBOX_REMOTE_TOKEN`) sends jobs to a separate Sandbox Runner service and fails closed. The worker-side client is built; the runner service is not yet. See [docs/SECURITY_POLICY.md](docs/SECURITY_POLICY.md#22-backends).

## MCP

Point any MCP client at the stateless Streamable HTTP endpoint with an Elevare access token:

```json
{ "mcpServers": { "elevare": { "type": "http", "url": "https://your-elevare-host/mcp",
  "headers": { "Authorization": "Bearer <elevare access token>" } } } }
```

There are 11 tools. Two of them, `send_team_notification` and `send_connection_email`, return `APPROVAL_REQUIRED` until a human approves them in the console. See [docs/MCP_SERVER.md](docs/MCP_SERVER.md).

## Repository map

```
api/            FastAPI routers (agent runs, approvals, MCP, admin policy/KB, console, founder APIs)
services/       model gateway, durable graph, tool router loop, interceptor, policy, RAG, sandbox, MCP
contracts/      tool registry and strict Pydantic contracts
policies/       tool_policy.json (versioned policy-as-code)
console/        Operator Console (HTML + ES module + CSS, no build, no CDN)
workers/        Redis Streams durable worker
evals/          red team, retrieval bench, trajectory eval, SLM benchmark, baselines
scripts/        leak-free SLM dataset generator
migrations/     Alembic (PostgreSQL)
docs/adr/       architecture decision records
```

## Known limits

- Scores and advice come from a language model. Treat them as a starting point, not legal or financial advice.
- Cofounder matching runs on sample profiles, not real people.
- `elevare-slm-4b` v1 is weaker than the stock model on plain chat (33.3% vs 77.8%).
- As a live router it passes only 13–14 of 28 trajectories. Its biggest weakness is sending workspace-knowledge questions to the wrong tool.
- Window-B crashes (between an external send and the ledger commit) dead-letter the run instead of completing it.
- The sync DB pool caps one API process at about 20 concurrent clients unless `DATABASE_POOL_SIZE` is raised.

MIT licence.
