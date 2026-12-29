"""
Sprint 1 Strict Pydantic v2 Tool Contracts, Postgres-Only Guards & P0 Fix Tests
================================================================================
Verifies:
- All tools in TOOL_REGISTRY export standard JSON Schema + use_when/do_not_use_when
- OpenAI/Ollama/MLX constrained-decoding tool export & risk-tier filtering
- Policy-as-Code structural invariants (Tier-2 EXTERNAL_MUTATING -> requires_hitl + idempotency_key)
- ToolResult bounded/sanitized error truncation (<=500 chars) & envelope consistency
- SQLite rejection in db/database.py and config.py
- Workflow P0 bug fixes (_extract_domain, _extract_refined_concept, 8-dim prompt, HTTPException import)
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from config import Settings
from contracts.tools import (
    MAX_ERROR_SUMMARY_LEN,
    TOOL_REGISTRY,
    FindCofoundersInput,
    ToolAnnotations,
    ToolErrorCode,
    ToolResult,
    ToolRiskTier,
    ToolSpec,
    ValidateIdeaInput,
    export_all_tool_schemas,
    export_openai_tools,
    export_tool_schema,
)
from db.database import build_database_urls


def test_all_registered_tools_export_valid_json_schema_and_routing_metadata():
    schemas = export_all_tool_schemas()
    assert len(schemas) == len(TOOL_REGISTRY) == 11

    for schema in schemas:
        assert schema["name"] in TOOL_REGISTRY
        assert schema["version"]
        assert len(schema["use_when"]) >= 10
        assert len(schema["do_not_use_when"]) >= 10
        assert schema["risk_tier"] in {t.value for t in ToolRiskTier}

        # Standard Pydantic v2 JSON Schema check
        in_schema = schema["input_schema"]
        out_schema = schema["output_schema"]
        assert in_schema["type"] == "object"
        assert out_schema["type"] == "object"
        assert "properties" in in_schema
        assert in_schema.get("additionalProperties") is False
        assert out_schema.get("additionalProperties") is False

        # Single-tool export matches batch export
        assert export_tool_schema(schema["name"]) == schema


def test_openai_tool_export_supports_risk_tier_scoping_for_constrained_decoding():
    all_defs = export_openai_tools()
    readonly_defs = export_openai_tools(risk_tiers={ToolRiskTier.READ_ONLY})

    all_names = {d["function"]["name"] for d in all_defs}
    readonly_names = {d["function"]["name"] for d in readonly_defs}

    assert "send_team_notification" in all_names
    assert "send_connection_email" in all_names
    assert "send_team_notification" not in readonly_names
    assert "send_connection_email" not in readonly_names

    for tool_def in readonly_defs:
        assert tool_def["type"] == "function"
        fn = tool_def["function"]
        assert fn["strict"] is True
        assert "Use when:" in fn["description"]
        assert "Do NOT use when:" in fn["description"]
        assert fn["parameters"]["additionalProperties"] is False


def test_external_mutating_tools_enforce_hitl_and_idempotency_key():
    for spec in TOOL_REGISTRY.values():
        if spec.annotations.risk_tier == ToolRiskTier.EXTERNAL_MUTATING:
            assert spec.annotations.requires_hitl is True
            assert spec.annotations.read_only_hint is False
            assert "idempotency_key" in spec.input_model.model_fields

    class BadInput(BaseModel):
        msg: str
        model_config = ConfigDict(extra="forbid")

    class DummyOut(BaseModel):
        ok: bool
        model_config = ConfigDict(extra="forbid")

    # Attempting to register EXTERNAL_MUTATING without requires_hitl=True must fail
    with pytest.raises(ValidationError):
        ToolAnnotations(
            read_only_hint=False,
            risk_tier=ToolRiskTier.EXTERNAL_MUTATING,
            requires_hitl=False,
            use_when="Valid test use_when clause.",
            do_not_use_when="Valid test do_not_use_when clause.",
        )

    # Attempting to register EXTERNAL_MUTATING without idempotency_key in input schema must fail
    with pytest.raises(ValidationError):
        ToolSpec(
            name="bad_mutating_tool",
            description="A mutating tool missing idempotency key.",
            input_model=BadInput,
            output_model=DummyOut,
            annotations=ToolAnnotations(
                read_only_hint=False,
                risk_tier=ToolRiskTier.EXTERNAL_MUTATING,
                requires_hitl=True,
                use_when="Valid test use_when clause.",
                do_not_use_when="Valid test do_not_use_when clause.",
            ),
        )


def test_tool_input_models_forbid_extra_fields():
    with pytest.raises(ValidationError):
        ValidateIdeaInput(raw_idea_text="A valid startup idea description", unexpected="bad")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        FindCofoundersInput(domain="Fintech", skills_needed=["Python"], email="leak@x.com")  # type: ignore[call-arg]


def test_tool_result_bounds_and_sanitizes_errors():
    huge_trace = "Traceback:\n\x00\x07" + ("A" * 2000)
    res = ToolResult.failure(
        tool_name="validate_and_score_idea",
        error_code=ToolErrorCode.UPSTREAM_ERROR,
        error_summary=huge_trace,
        retryable=True,
    )
    assert res.ok is False
    assert res.error_summary is not None
    assert len(res.error_summary) <= MAX_ERROR_SUMMARY_LEN
    assert "\x00" not in res.error_summary
    assert res.error_summary.endswith("...")

    # Inconsistent envelope: ok=True with error_code rejected
    with pytest.raises(ValidationError):
        ToolResult(
            ok=True,
            tool_name="validate_and_score_idea",
            error_code=ToolErrorCode.TIMEOUT,
        )

    # Inconsistent envelope: ok=False without error_code rejected
    with pytest.raises(ValidationError):
        ToolResult(ok=False, tool_name="validate_and_score_idea")


@pytest.mark.parametrize(
    "bad_url",
    [
        "sqlite:///./elevare.db",
        "sqlite+aiosqlite:///test.db",
        "sqlite:///:memory:",
        "mysql://user:pass@localhost/db",
        "",
    ],
)
def test_sqlite_and_non_postgres_urls_rejected(bad_url: str):
    with pytest.raises(ValueError):
        build_database_urls(bad_url)

    with pytest.raises(ValidationError):
        Settings(DATABASE_URL=bad_url)


def test_postgres_url_normalization():
    async_url, sync_url = build_database_urls("postgresql://u:p@localhost:5432/elevare_test")
    assert async_url == "postgresql+asyncpg://u:p@localhost:5432/elevare_test"
    assert sync_url == "postgresql+psycopg2://u:p@localhost:5432/elevare_test"


def test_workflow_p0_bug_fixes():
    import inspect
    import api.agent as agent_api
    from services.agent_workflow import _extract_domain, _extract_refined_concept, final_report_node

    # 1. HTTPException must be imported in api/agent.py
    assert hasattr(agent_api, "HTTPException")

    # 2. Nested refined_concept domain must not silently default to "SaaS"
    fake_state = {
        "validation_profile": {
            "refined_concept": {
                "core_domain": "HealthTech",
                "problem_statement": "Clinics waste hours on prior authorizations",
                "solution_concept": "Automated HL7/FHIR prior-auth copilot",
            }
        }
    }
    assert _extract_domain(fake_state) == "HealthTech"
    assert _extract_refined_concept(fake_state)["problem_statement"].startswith("Clinics")

    # 3. final_report_node prompt includes all 8 dimensions (no truncated "- Technical")
    src = inspect.getsource(final_report_node)
    for dim in [
        "Problem Clarity",
        "Problem Significance",
        "Solution Specificity",
        "Technical Complexity",
        "Market Validation",
        "Technical Viability",
        "Differentiation",
        "Scalability",
    ]:
        assert dim in src
