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

Elevare also runs as an [MCP](https://modelcontextprotocol.io) server, so a client such as Claude Desktop can call its seven tools directly:

| Tool | What it does |
|---|---|
| `validate_and_score_idea` | Refines an idea and scores it from 0 to 5 |
| `find_compatible_cofounders` | Lists people whose skills and interests fit |
| `get_market_profile` | Reads market interest from Google Trends |
| `ecosystem_discovery_tool` | Answers startup questions from a small document library |
| `find_funding_options` | Suggests funding routes for a stage and sector |
| `analyze_legal_requirements` | Lists legal points to check |
| `send_team_notification` | Posts an update to a team's live chat |

<details>
<summary><b>Connect Claude Desktop</b></summary>
<br>

Start the API first, then add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "elevare": {
      "command": "/path/to/elevare/.venv/bin/python",
      "args": ["/path/to/elevare/mcp_server.py"],
      "env": { "GROQ_API_KEY": "your-key" }
    }
  }
}
```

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
mcp_server.py   MCP server
tests/          test suite
docs/           deployment, Docker and troubleshooting guides
docs/devlog/    notes written while building, kept as they were
```

## Known limits

- Scores and advice come from a language model. Treat them as a starting point, not as legal or financial advice.
- Cofounder matching runs on sample profiles, not real people.
- Login is optional on the live chat, so don't expose it to the internet as it is.

MIT licence.
