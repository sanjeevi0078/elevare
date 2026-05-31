<div align="center">

<br/>

```
███████╗██╗     ███████╗██╗   ██╗ █████╗ ██████╗ ███████╗
██╔════╝██║     ██╔════╝██║   ██║██╔══██╗██╔══██╗██╔════╝
█████╗  ██║     █████╗  ██║   ██║███████║██████╔╝█████╗  
██╔══╝  ██║     ██╔══╝  ╚██╗ ██╔╝██╔══██║██╔══██╗██╔══╝  
███████╗███████╗███████╗ ╚████╔╝ ██║  ██║██║  ██║███████╗
╚══════╝╚══════╝╚══════╝  ╚═══╝  ╚═╝  ╚═╝╚═╝  ╚═╝╚══════╝
```

**AI-Powered Startup Platform · Autonomous Agents · Real-Time Collaboration · MCP Integration**

<br/>

[![Python](https://img.shields.io/badge/Python_3.13-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![LangChain](https://img.shields.io/badge/LangChain-1C3C3C?style=flat-square)](https://langchain.com)
[![Docker](https://img.shields.io/badge/Docker-2496ED?style=flat-square&logo=docker&logoColor=white)](https://docker.com)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-38_passing-brightgreen?style=flat-square)](#testing)
[![Status](https://img.shields.io/badge/Status-Phase_5_Complete-blueviolet?style=flat-square)](#roadmap)

<br/>

> *From raw idea to launch-ready startup — validated, matched, funded, and mentored by AI.*

<br/>

</div>

---

## What is Elevare?

Elevare is an end-to-end AI startup platform built for founders. It takes a raw startup idea and walks it through validation, cofounder matching, funding discovery, legal analysis, and mentorship — all powered by autonomous AI agents, a RAG knowledge base, and real-time team collaboration.

**What makes it different:**
- Autonomous LangGraph agents run multi-step workflows without human prompting
- True MCP server exposes all 7 tools to Claude Desktop, ChatGPT, and any MCP client
- Groq-powered inference at 200–300ms — 10× faster than Gemini at $0 cost
- Real-time WebSocket collaboration so teams see agent updates live

---

## Architecture at a glance

```
                         ┌─────────────────────────────────────┐
                         │           Elevare Platform           │
                         └─────────────────┬───────────────────┘
                                           │
             ┌─────────────────────────────┼─────────────────────────────┐
             │                             │                             │
    ┌────────▼────────┐          ┌─────────▼────────┐        ┌──────────▼────────┐
    │   FastAPI Core  │          │  LangGraph Agent  │        │   MCP Server      │
    │  7 routers      │          │  6-node workflow  │        │  stdio protocol   │
    │  37 routes      │          │  7 tools          │        │  7 tools exposed  │
    └────────┬────────┘          └─────────┬────────┘        └──────────┬────────┘
             │                             │                             │
    ┌────────▼────────┐          ┌─────────▼────────┐        ┌──────────▼────────┐
    │  WebSocket Chat │          │  ChromaDB + RAG   │        │  Claude Desktop   │
    │  Real-time      │          │  5 knowledge docs │        │  External agents  │
    │  collaboration  │          │  HuggingFace emb. │        │  ChatGPT + more   │
    └─────────────────┘          └──────────────────┘        └───────────────────┘
```

---

## Feature overview

### Autonomous AI agent workflow
The core of Elevare — a LangGraph-orchestrated pipeline that processes your startup idea through 6 sequential nodes:

```
Idea Input → Validation → Team Building → Funding Analysis → Legal Review → Final Report
```

Each node uses specialized tools backed by the RAG knowledge base. Conversation memory (SQLite) persists state across sessions so you can pick up where you left off.

### MCP server (Phase 5)
Elevare exposes all 7 tools via the official Model Context Protocol over stdio. Connect Claude Desktop and use Elevare's capabilities directly from your AI assistant.

Available tools:
| Tool | Description |
|------|-------------|
| `validate_and_score_idea` | AI startup validation with viability scoring |
| `find_compatible_cofounders` | Skills + personality-based cofounder matching |
| `get_market_profile` | Market analysis via Google Trends + caching |
| `ecosystem_discovery_tool` | RAG-powered startup guidance across 5 domains |
| `find_funding_options` | Funding recommendations based on stage + sector |
| `analyze_legal_requirements` | Legal compliance analysis |
| `send_team_notification` | Broadcast updates to team WebSocket connections |

### Real-time collaboration (Phase 4)
WebSocket-based team chat where AI agents broadcast completion updates directly to connected team members. Multiple users can connect simultaneously per team.

### AI mentor (Phase 4)
A dedicated RAG chatbot (`POST /mentor/ask`) trained on 5 curated startup knowledge domains — PMF, fundraising, team building, legal, and GTM. Sub-second responses via Groq Llama 3.3 70B.

### Idea validation & market analysis
- AI-powered idea refinement via Groq API
- Market viability scoring (0–5 scale)
- Competitor analysis via Google Trends
- Redis caching for performance
- Location-based market insights

### Cofounder matching
- Detailed user profiles with skills and interests
- Intelligent algorithm scoring on skills, location, personality, and commitment level
- Real-time user discovery

---

## Tech stack

| Layer | Technology |
|-------|-----------|
| **LLM inference** | Groq API · Llama 3.3 70B · 200–300ms latency · free tier |
| **Agent orchestration** | LangGraph · multi-step workflows · conversation memory |
| **RAG** | LangChain · ChromaDB · HuggingFace sentence-transformers |
| **API** | FastAPI · 7 routers · 37 routes · async |
| **Real-time** | WebSockets · FastAPI native · <10ms |
| **Databases** | SQLite (users + memory) · Redis (caching) · SQLAlchemy |
| **Protocol** | MCP stdio · external AI client integration |
| **Frontend** | Vanilla JS · Modern CSS · WebSocket client |
| **DevOps** | Docker · docker-compose · GitHub Actions CI/CD |
| **Testing** | pytest · pytest-asyncio · 38 tests across 4 files |

**Performance benchmarks:**
```
LLM inference    200–300ms    Groq Llama 3.3 70B
Embeddings        ~50ms       HuggingFace local (CPU, $0)
WebSocket          <10ms      FastAPI native
RAG search        ~500ms      ChromaDB + Groq
```

---

## Quick start

### Prerequisites
- Python 3.13+
- Redis (optional — for market data caching)
- Free Groq API key from [console.groq.com](https://console.groq.com)

### 1. Clone and install

```bash
git clone https://github.com/sanjeevi0078/elevare.git
cd elevare
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cat > .env << EOL
GROQ_API_KEY=your-groq-api-key-here
GROQ_MODEL=llama-3.3-70b-versatile
EOL
```

### 3. Start the server

```bash
uvicorn main:app --reload --port 8000
```

- **API:** http://localhost:8000
- **Swagger docs:** http://localhost:8000/docs

### 4. (Optional) Start the MCP server

```bash
python mcp_server.py
```

This exposes all 7 Elevare tools to Claude Desktop and other MCP-compatible AI clients.

---

## MCP integration with Claude Desktop

**Edit your Claude Desktop config:**

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "elevare": {
      "command": "/path/to/elevare/.venv/bin/python",
      "args": ["/path/to/elevare/mcp_server.py"],
      "env": {
        "GROQ_API_KEY": "your-groq-api-key-here"
      }
    }
  }
}
```

Restart Claude Desktop and Elevare's tools appear natively in your assistant.

---

## Interactive demos

### AI mentor CLI

```bash
# Interactive mode
./mentor_cli.py

# Single question
./mentor_cli.py "What metrics should I track for product-market fit?"

# List knowledge domains
./mentor_cli.py --topics
```

### WebSocket team chat

```bash
# Terminal 1
./websocket_client.py --team my-team --username Alice

# Terminal 2
./websocket_client.py --team my-team --username Bob
```

---

## API reference (key endpoints)

```
POST  /api/v1/agent/invoke          Run autonomous agent on a startup idea
POST  /api/v1/mentor/ask            Ask the AI mentor a startup question
GET   /api/v1/mentor/topics         List available knowledge domains
WS    /api/v1/collaboration/ws/team/{id}   Connect to team chat
GET   /api/v1/collaboration/teams   List active teams
POST  /refine-idea                  Validate and refine an idea
POST  /mcp/profile                  Get market profile
POST  /matching/users               Create founder profile
GET   /matching/matches/{user_id}   Get cofounder matches
```

Full interactive reference at `/docs` when server is running.

---

## Testing

```bash
# Full suite (38 tests)
pytest -v

# Phase 4 only — WebSocket, mentor, agent integration (13 tests)
pytest tests/test_phase4.py -v

# Phase 3 only — RAG, tools, workflow, memory (8 tests)
pytest tests/test_phase3.py -v
```

| Suite | Tests | Coverage |
|-------|-------|----------|
| Phase 4 | 13 | WebSocket, AI Mentor, Agent Integration |
| Phase 3 | 8 | RAG, Tools, Workflow, Memory |
| Integration | 14 | CORS, Validation, Matching, MCP |
| Validation | 3 | Error handling, graceful degradation |

---

## Project structure

```
elevare/
├── api/                    # 7 FastAPI routers
│   ├── agent.py            # Autonomous agent workflow
│   ├── collaboration.py    # WebSocket team chat
│   ├── mentor.py           # AI mentor RAG chatbot
│   ├── matching.py         # Cofounder matching
│   ├── validation.py       # Idea validation
│   ├── mcp.py              # Market profiling
│   └── ideas.py            # Idea CRUD
├── services/               # Business logic
│   ├── agent_workflow.py   # LangGraph orchestration
│   ├── agent_tools.py      # 7 specialized tools
│   ├── knowledge_base.py   # RAG knowledge base
│   └── matching_service.py # Matching algorithm
├── models/                 # Pydantic + SQLAlchemy models
├── db/                     # Database config
├── startup_docs/           # RAG knowledge base (5 docs)
├── tests/                  # 38 tests across 4 files
├── static/                 # Frontend (HTML/CSS/JS)
├── main.py                 # App entry point
├── mcp_server.py           # MCP stdio server
├── mentor_cli.py           # CLI mentor demo
├── websocket_client.py     # CLI team chat demo
└── docker-compose.yml      # Container setup
```

---

## Deployment

### Docker

```bash
docker build -t elevare .
docker run -p 8000:8000 --env-file .env elevare
```

Or with compose:

```bash
docker-compose up
```

### Environment variables

```bash
GROQ_API_KEY=required
GROQ_MODEL=llama-3.3-70b-versatile   # optional, this is the default
REDIS_URL=redis://localhost:6379       # optional
```

---

## Roadmap

**Completed — Phases 1–5 (7/7 gap findings closed)**
- [x] Idea validation with AI refinement
- [x] Cofounder matching algorithm
- [x] Market profiling with Google Trends + Redis cache
- [x] Autonomous LangGraph agent workflow
- [x] RAG knowledge base (ChromaDB + HuggingFace)
- [x] Persistent conversation memory (SQLite)
- [x] Real-time WebSocket collaboration
- [x] AI mentorship RAG chatbot
- [x] Groq migration (10× faster, $0 cost)
- [x] True MCP server — external AI integration

**Phase 6 — Frontend dashboard**
- [ ] React/Next.js UI for team chat
- [ ] Real-time agent monitoring dashboard
- [ ] Visual workflow builder
- [ ] Chat history persistence
- [ ] MCP connection status UI

**Phase 7 — Production ready**
- [ ] JWT authentication for WebSocket
- [ ] Redis pub/sub for multi-server WebSocket
- [ ] Rate limiting + DDoS protection
- [ ] Prometheus metrics
- [ ] Kubernetes deployment

**Phase 8 — Ecosystem**
- [ ] VS Code extension with MCP tools
- [ ] Slack bot integration
- [ ] Zapier connector
- [ ] Voice chat (WebRTC)

---

## Contributing

```bash
# Fork, then:
git checkout -b feature/your-feature
pip install pytest pytest-asyncio black flake8
pytest -v                  # all tests must pass
black . && flake8 .        # formatting + lint
git commit -m "feat: your feature"
git push origin feature/your-feature
# Open a pull request
```

---

## License

MIT — see [LICENSE](LICENSE) for details.

---

<div align="center">

**Built by [Sanjeevi Uthchav S](https://github.com/sanjeevi0078)**

*If Elevare helped you, a ⭐ goes a long way.*

</div>
