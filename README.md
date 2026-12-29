<img src="docs/assets/hero.svg" width="100%" alt="One raw idea in. Six steps later, a report. Six connected steps: idea, dimensions, team, funding, legal, report.">

# Elevare

**Type a startup idea in plain words. A LangGraph workflow carries it through six steps and writes the report.**

[![CI](https://github.com/sanjeevi0078/elevare/actions/workflows/ci.yml/badge.svg)](https://github.com/sanjeevi0078/elevare/actions/workflows/ci.yml)
[![Docker build](https://github.com/sanjeevi0078/elevare/actions/workflows/docker-build.yml/badge.svg)](https://github.com/sanjeevi0078/elevare/actions/workflows/docker-build.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-7a2e20)](requirements.txt)
[![License: MIT](https://img.shields.io/badge/license-MIT-7a2e20)](LICENSE)

> **Status: prototype.** It runs locally and has integration tests. It is not deployed and has no real users.

## What happens to an idea

```mermaid
flowchart LR
    I(["Raw idea"]) --> A["1. Idea<br/>validation"]
    A --> B["2. Dimensional<br/>analysis"]
    B --> C["3. Team<br/>building"]
    C --> D["4. Funding<br/>analysis"]
    D --> E["5. Legal<br/>compliance"]
    E --> F["6. Final<br/>report"]
```

Each step reads and adds to one typed state, so the report can use everything found earlier. The language model is Llama 3.3 70B, hosted on Groq.

## Use its tools from another AI

Elevare also runs as an [MCP](https://modelcontextprotocol.io) server, so an MCP client can call its 11 tools directly. Tools that send messages need a person to approve them first:

| Tool | What it does |
|---|---|
| `validate_and_score_idea` | Refines an idea and scores it from 0 to 5 |
| `score_idea_dimensions` | Scores an idea on each dimension, with reasons |
| `find_compatible_cofounders` | Lists people whose skills and interests fit |
| `get_market_profile` | Reads market interest from Google Trends |
| `ecosystem_discovery_tool` | Answers startup questions from a small document library |
| `find_funding_options` | Suggests funding routes for a stage and sector |
| `analyze_legal_requirements` | Lists legal points to check |
| `run_unit_economics_model` | Works out LTV, CAC payback, runway and market size in a sandbox |
| `extract_document_text` | Reads text from an uploaded PDF in a sandbox |
| `send_team_notification` | Posts an update to a team's live chat (needs approval) |
| `send_connection_email` | Sends an introduction to a cofounder in your workspace (needs approval) |

<details>
<summary><b>Connect an MCP client</b></summary>
<br>

The production MCP server is the remote, stateless Streamable HTTP endpoint `POST /mcp`. It needs an Elevare access token, and every call goes through the policy interceptor. See [docs/MCP_SERVER.md](docs/MCP_SERVER.md).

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

`mcp_server.py` is a deprecated stdio shim for local development only. It refuses to run in production and needs `ELEVARE_MCP_TOKEN`.

</details>

## Run it

You need Python 3.10 or newer and a free [Groq API key](https://console.groq.com). Redis is optional and only caches market data.

```bash
git clone https://github.com/sanjeevi0078/elevare.git && cd elevare
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

printf 'GROQ_API_KEY=your-key\nUSE_SQLITE=true\n' > .env
uvicorn main:app --reload
```

Open http://localhost:8000 for the app, or http://localhost:8000/docs for the API.

## Test it

```bash
PYTHONPATH=. pytest tests/ -q
```

Fifty tests cover the workflow, tools, chat, matching, login and validation. They use a throwaway database. One needs Redis and is skipped without it.

## Evaluate it

Four deterministic gates run in CI (`eval-gate` job): the red-team eval, the retrieval bench, a 28-scenario trajectory eval through the real tool router, policy engine and HITL boundary, and a self-test of the SLM benchmark's graders. These gates check the runtime and the graders. They do not measure model quality.

```bash
python -m evals.adversarial_security_eval --check
python evals/retrieval_bench.py --check
python evals/trajectory_eval.py --check
python evals/slm_benchmark.py --provider mock --check
```

To score a real model on the held-out split, point `evals/slm_benchmark.py` at any OpenAI-compatible endpoint. To compare two runs, use `--compare base.json fine_tuned.json`. No live model results are published yet. See [docs/EVAL_BENCHMARKS.md](docs/EVAL_BENCHMARKS.md).

## What's inside

| Part | Built with |
|---|---|
| Workflow and memory | LangGraph, SQLite |
| Document answers | ChromaDB, sentence-transformers, five guides in `startup_docs/` |
| API and live chat | FastAPI, WebSockets |
| Storage | SQLAlchemy with PostgreSQL or SQLite, Redis cache |
| Integration | MCP over stdio |

```
api/            FastAPI routers
services/       workflow, tools, matching, document library
startup_docs/   the guides the assistant answers from
mcp_server.py   dev-only stdio shim (production MCP: POST /mcp)
tests/          test suite
docs/           deployment, Docker and troubleshooting guides
docs/devlog/    notes written while building, kept as they were
```

## Known limits

- Scores and advice come from a language model. Treat them as a starting point, not as legal or financial advice.
- Cofounder matching runs on sample profiles, not real people.
- Login is optional on the live chat, so don't expose it to the internet as it is.

MIT licence.
