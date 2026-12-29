"""
Phase 3 Integration Tests (Updated for Sprint 1 Contracts & PostgreSQL-Only Stack).
"""

from __future__ import annotations

import asyncio
import json
import os


def test_knowledge_base_creation():
    from services.knowledge_base import ensure_docs_directory

    docs_created = ensure_docs_directory()
    assert docs_created

    docs_dir = os.path.join(os.path.dirname(__file__), "..", "startup_docs")
    assert os.path.exists(docs_dir)

    expected_files = [
        "product_market_fit.txt",
        "fundraising_strategies.txt",
        "team_building.txt",
        "legal_compliance.txt",
        "go_to_market_strategies.txt",
    ]
    for filename in expected_files:
        filepath = os.path.join(docs_dir, filename)
        assert os.path.exists(filepath)
        with open(filepath, "r") as f:
            assert len(f.read()) > 100


def test_all_tools_registered():
    from services.agent_tools import ALL_TOOLS

    assert len(ALL_TOOLS) == 9  # 7 core + 2 Sprint 5 sandboxed tools
    tool_names = [t.name for t in ALL_TOOLS]
    for expected in [
        "validate_and_score_idea",
        "find_compatible_cofounders",
        "get_market_profile",
        "ecosystem_discovery_tool",
        "find_funding_options",
        "analyze_legal_requirements",
        "send_team_notification",
        "run_unit_economics_model",
        "extract_document_text",
    ]:
        assert expected in tool_names


def test_funding_tool_output():
    from services.agent_tools import find_funding_options

    raw = asyncio.run(find_funding_options.ainvoke({"domain": "Fintech", "stage": "pre-seed"}))
    envelope = json.loads(raw)
    assert envelope["ok"] is True
    assert envelope["tool_name"] == "find_funding_options"
    data = envelope["data"]
    assert data["domain"] == "Fintech"
    assert data["stage"] == "pre-seed"
    assert any("Stripe" in s or "Plaid" in s for s in data["recommended_sources"])


def test_legal_tool_output():
    from services.agent_tools import analyze_legal_requirements

    raw = asyncio.run(
        analyze_legal_requirements.ainvoke({"domain": "HealthTech", "location": "United States"})
    )
    envelope = json.loads(raw)
    assert envelope["ok"] is True
    data = envelope["data"]
    assert data["domain"] == "HealthTech"
    assert any("HIPAA" in reg for reg in data["industry_regulations"])
    assert any("FDA" in reg for reg in data["industry_regulations"])


def test_workflow_has_new_nodes():
    from services.agent_workflow import workflow_graph

    nodes = list(workflow_graph.nodes.keys())
    assert "funding_analysis" in nodes
    assert "legal_compliance" in nodes
    assert len(nodes) == 6


def test_workflow_compiles_without_sqlite():
    import inspect
    import services.agent_workflow as wf

    assert wf.app is not None
    # Verify SQLite checkpointer import has been completely removed
    src = inspect.getsource(wf)
    assert "AsyncSqliteSaver" not in src
    assert "sqlite" not in src.lower()


def test_agent_state_has_tenant_and_report_fields():
    from services.agent_workflow import AgentState

    annotations = AgentState.__annotations__
    for field in ("tenant_id", "actor_id", "team_id", "funding_report", "legal_report", "raw_idea", "messages"):
        assert field in annotations


def test_api_has_conversation_id():
    from api.agent import AgentInvokeRequest

    req = AgentInvokeRequest(
        raw_idea="This is a test startup idea for conversation tracking",
        conversation_id="test-session-123",
    )
    assert req.conversation_id == "test-session-123"
    req2 = AgentInvokeRequest(raw_idea="Another test idea for default session")
    assert req2.conversation_id == "default"
