"""
Sprint 2 Verification Suite: Air-Gapped ModelGateway, Telemetry & 2-Stage Matching
===================================================================================
Verifies:
1. Hardened air-gap URL guard (`ALLOW_REMOTE_PUBLIC_LLM=false`, RFC1918, Tailscale 100.64/10
   & *.ts.net allowed; public clouds, non-http schemes, and userinfo/host-confusion blocked).
2. Zero-key `LLM_PROVIDER=mock` execution (0 GB local models) + RBAC-guarded `/metrics`.
3. `mlx_lm.server` resilience: explicit `max_tokens`, `response_format` 400/422 auto-fallback,
   compact JSON schema prompt injection, `<think>` & markdown fence stripping.
4. Independent `TIER2_BASE_URL` + automatic Tier-1 -> Tier-2 escalation on 2x schema failure
   and 2x timeout (`fallback_triggered=True`).
5. Hard FinOps & loop circuit breakers (`RunBudget`: max_steps, max_tokens, wall-clock timeout;
   `EndpointCircuitBreaker`: 5xx trip -> structured 503, `circuit_breaker_tripped=True`).
6. PII-scrubbed `mlx_lm.lora`-compatible Qwen3 JSONL trajectory capture + sidecar metadata.
7. Vendor-agnostic OpenTelemetry/OpenInference spans across LLM, TOOL, and CHAIN layers.
8. 2-Stage Batched Co-Founder Matching Funnel (EXACTLY 1 LLM call for 15+ candidates,
   0 GB lexical TF-IDF Stage 1, strict tenant isolation, zero email PII sent to LLM).
9. Optional `@pytest.mark.live_local` smoke test against `LLM_BASE_URL` (skips if offline).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field

from config import Settings
from exceptions import (
    BudgetExceededError,
    ModelGatewayUnavailableError,
    RemoteLLMDisallowedError,
)
from models.idea_model import RefinedIdea
from models.user_models import Skill, Tenant, User
from observability.telemetry import install_in_memory_exporter
from services.auth_service import AuthService
from services.cofounder_matching_engine import get_smart_matches
from services.model_gateway import (
    ModelGateway,
    ModelTier,
    RunBudget,
    extract_json_payload,
    scrub_pii,
    strip_thinking_and_fences,
    validate_llm_base_url,
)


class SimpleExtraction(BaseModel):
    label: str = Field(..., min_length=2)
    confidence: float = Field(..., ge=0.0, le=1.0)
    model_config = ConfigDict(extra="forbid")


def _make_http_response(status_code: int, content_text: str, prompt_tokens: int = 120, completion_tokens: int = 60):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {
        "choices": [{"message": {"content": content_text}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            f"HTTP {status_code}", request=MagicMock(), response=resp
        )
    return resp


# =============================================================================
# 1. HARDENED AIR-GAP URL GUARD
# =============================================================================


@pytest.mark.parametrize(
    "allowed_url",
    [
        "http://127.0.0.1:8080/v1",
        "http://localhost:8080/v1",
        "http://[::1]:8080/v1",
        "http://host.docker.internal:8080/v1",
        "http://mlx-server:8080/v1",
        "http://10.0.0.15:8080/v1",
        "http://172.16.5.20:8080/v1",
        "http://192.168.1.99:8080/v1",
        "http://100.64.12.34:8080/v1",  # Tailscale CGNAT start
        "http://100.127.255.254:8080/v1",  # Tailscale CGNAT end
        "https://friends-mbp.tail9a2b.ts.net/v1",  # Tailscale MagicDNS
    ],
)
def test_airgap_guard_allows_local_rfc1918_and_tailscale(allowed_url: str):
    normalized = validate_llm_base_url(allowed_url, allow_remote_public=False)
    assert normalized == allowed_url.rstrip("/")


@pytest.mark.parametrize(
    "blocked_url",
    [
        "https://api.openai.com/v1",
        "https://api.groq.com/openai/v1",
        "https://api.anthropic.com/v1",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "http://8.8.8.8:8080/v1",
        "http://100.128.0.1:8080/v1",  # Just outside Tailscale 100.64.0.0/10
        "file:///etc/passwd",
        "ftp://127.0.0.1:8080/v1",
        "http://127.0.0.1@api.openai.com/v1",  # Host-confusion bypass
        "http://user:secret@localhost:8080/v1",  # Embedded credentials
        "",
    ],
)
def test_airgap_guard_blocks_public_clouds_schemes_and_userinfo(blocked_url: str):
    with pytest.raises(RemoteLLMDisallowedError):
        validate_llm_base_url(blocked_url, allow_remote_public=False)


def test_airgap_opt_in_allows_public_https_but_still_blocks_userinfo():
    assert validate_llm_base_url("https://api.openai.com/v1", allow_remote_public=True) == "https://api.openai.com/v1"
    with pytest.raises(RemoteLLMDisallowedError):
        validate_llm_base_url("https://user:pass@api.openai.com/v1", allow_remote_public=True)


def test_gateway_init_rejects_public_tier2_url_when_airgapped():
    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="openai_compatible",
        LLM_BASE_URL="http://127.0.0.1:8080/v1",
        TIER2_BASE_URL="https://api.openai.com/v1",
        ALLOW_REMOTE_PUBLIC_LLM=False,
    )
    with pytest.raises(RemoteLLMDisallowedError):
        ModelGateway(cfg)


# =============================================================================
# 2. ZERO-KEY MOCK MODE & /metrics RBAC
# =============================================================================


def test_healthz_and_metrics_rbac(client: TestClient, founder_auth, admin_auth):
    # Personal .env must NOT leak cloud keys into test environment, and Settings boots key-free
    assert "GROQ_API_KEY" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ
    clean_cfg = Settings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
    )
    assert clean_cfg.LLM_PROVIDER == "mock"
    assert clean_cfg.ALLOW_REMOTE_PUBLIC_LLM is False

    health = client.get("/healthz")
    assert health.status_code == 200
    body = health.json()
    assert body["llm_provider"] == "mock"
    assert body["allow_remote_public_llm"] is False
    assert body["embedding_mode"] == "lexical"

    # /metrics requires admin RBAC by default (METRICS_REQUIRE_AUTH=true)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers=founder_auth["headers"]).status_code == 403
    metrics_ok = client.get("/metrics", headers=admin_auth["headers"])
    assert metrics_ok.status_code == 200
    assert "elevare_llm_requests_total" in metrics_ok.text


# =============================================================================
# 3. MLX STRUCTURED-OUTPUT RESILIENCE + TIER-1 -> TIER-2 ESCALATION
# =============================================================================


def test_thinking_strip_and_json_extraction():
    messy = '<think>internal reasoning about {"fake": 1}</think>\n```json\n{"label": "Fintech", "confidence": 0.91}\n```'
    assert strip_thinking_and_fences(messy) == '{"label": "Fintech", "confidence": 0.91}'
    parsed = SimpleExtraction.model_validate_json(extract_json_payload(messy))
    assert parsed.label == "Fintech"
    assert parsed.confidence == 0.91


def test_mlx_explicit_max_tokens_and_response_format_400_fallback(mocker):
    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="openai_compatible",
        LLM_BASE_URL="http://127.0.0.1:8080/v1",
        ALLOW_REMOTE_PUBLIC_LLM=False,
        SEND_RESPONSE_FORMAT=True,
        TIER1_MAX_TOKENS=1536,
        TIER1_ENABLE_THINKING=False,
    )
    gw = ModelGateway(cfg)

    recorded_bodies = []

    def fake_post(self, url, json=None, headers=None):
        recorded_bodies.append((url, dict(json)))
        if "response_format" in json:
            return _make_http_response(400, '{"error": "response_format unsupported"}')
        return _make_http_response(200, '<think>ignored</think>```json\n{"label": "SaaS", "confidence": 0.88}\n```')

    mocker.patch.object(httpx.Client, "post", fake_post)

    res = gw.generate_structured_sync(
        task_name="mlx_compat_test",
        system_prompt="Classify domain.",
        user_prompt="B2B developer analytics dashboard",
        schema_model=SimpleExtraction,
        tier=ModelTier.TIER1,
        tenant_id="tenant-mlx",
    )

    assert res.parsed.label == "SaaS"
    assert res.tier_used == ModelTier.TIER1
    assert res.fallback_triggered is False
    # 1st call had response_format + explicit max_tokens + thinking disabled
    assert recorded_bodies[0][1]["max_tokens"] == 1536
    assert recorded_bodies[0][1]["think"] is False
    assert recorded_bodies[0][1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "response_format" in recorded_bodies[0][1]
    assert "JSON_SCHEMA:" in recorded_bodies[0][1]["messages"][0]["content"]
    # 2nd call automatically retried WITHOUT response_format
    assert "response_format" not in recorded_bodies[1][1]
    assert recorded_bodies[1][1]["max_tokens"] == 1536


def test_tier1_to_tier2_escalation_on_schema_failure_and_independent_tier2_url(mocker):
    exporter = install_in_memory_exporter()
    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="openai_compatible",
        LLM_BASE_URL="http://127.0.0.1:8080/v1",
        TIER2_BASE_URL="http://100.64.20.10:8081/v1",  # Friend's Tailscale MacBook Pro Tier-2 port
        ALLOW_REMOTE_PUBLIC_LLM=False,
        SEND_RESPONSE_FORMAT=False,
    )
    gw = ModelGateway(cfg)

    calls = []

    def fake_post(self, url, json=None, headers=None):
        calls.append((url, json["model"], json["messages"]))
        if ":8080/" in url:
            # Tier 1 emits invalid schema twice (extra forbidden field / wrong type)
            return _make_http_response(200, '{"label": "X", "confidence": 99.0, "extra": true}')
        # Tier 2 on Tailscale port 8081 returns valid strict JSON
        return _make_http_response(200, '{"label": "HealthTech", "confidence": 0.92}')

    mocker.patch.object(httpx.Client, "post", fake_post)

    res = gw.generate_structured_sync(
        task_name="escalation_schema_test",
        system_prompt="Classify startup domain.",
        user_prompt="Clinical prior-authorization automation for hospitals",
        schema_model=SimpleExtraction,
        tier=ModelTier.TIER1,
        tenant_id="tenant-alpha",
    )

    assert res.parsed.label == "HealthTech"
    assert res.tier_used == ModelTier.TIER2
    assert res.fallback_triggered is True
    assert res.attempts == 3  # 2 Tier-1 attempts + 1 Tier-2 recovery
    assert calls[0][0].startswith("http://127.0.0.1:8080/v1/")
    assert calls[1][0].startswith("http://127.0.0.1:8080/v1/")
    assert calls[2][0].startswith("http://100.64.20.10:8081/v1/")
    # Verify 2nd Tier-1 attempt received concise Pydantic error feedback
    assert any("failed strict schema validation" in m["content"] for m in calls[1][2])
    # Retry layout matches the SLM training data: [system, user, assistant(failed), user(feedback)]
    retry_msgs = calls[1][2]
    assert [m["role"] for m in retry_msgs] == ["system", "user", "assistant", "user"]
    assert retry_msgs[2]["content"] == '{"label": "X", "confidence": 99.0, "extra": true}'
    feedback = retry_msgs[3]["content"]
    assert "validation errors for SimpleExtraction" in feedback
    assert "- extra: Extra inputs are not permitted [type=extra_forbidden]" in feedback
    assert "errors.pydantic.dev" not in feedback and "input_value" not in feedback
    # First attempt carries no retry turns
    assert [m["role"] for m in calls[0][2]] == ["system", "user"]

    spans = exporter.get_finished_spans()
    llm_spans = [s for s in spans if s.name == "llm.escalation_schema_test"]
    assert llm_spans
    attrs = dict(llm_spans[-1].attributes)
    assert attrs["openinference.span.kind"] == "LLM"
    assert attrs["tenant_id"] == "tenant-alpha"
    assert attrs["tier"] == "tier2"
    assert attrs["model_id"] == cfg.TIER2_MODEL
    assert attrs["fallback_triggered"] is True
    assert attrs["circuit_breaker_tripped"] is False
    assert attrs["prompt_tokens"] > 0
    assert attrs["completion_tokens"] > 0
    assert attrs["latency_ms"] >= 0.0


def test_tier1_to_tier2_escalation_on_timeout_and_total_failure_503(mocker):
    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="openai_compatible",
        LLM_BASE_URL="http://127.0.0.1:8080/v1",
        TIER2_BASE_URL="http://127.0.0.1:8081/v1",
        ALLOW_REMOTE_PUBLIC_LLM=False,
        SEND_RESPONSE_FORMAT=False,
    )
    gw = ModelGateway(cfg)

    def timeout_tier1(self, url, json=None, headers=None):
        if ":8080/" in url:
            raise httpx.ReadTimeout("Tier-1 timed out")
        return _make_http_response(200, '{"label": "EdTech", "confidence": 0.85}')

    mocker.patch.object(httpx.Client, "post", timeout_tier1)

    res = gw.generate_structured_sync(
        task_name="escalation_timeout_test",
        system_prompt="Classify.",
        user_prompt="AI tutor for STEM students",
        schema_model=SimpleExtraction,
        tier=ModelTier.TIER1,
    )
    assert res.tier_used == ModelTier.TIER2
    assert res.fallback_triggered is True
    assert res.parsed.label == "EdTech"

    # Total failure across both tiers raises clean 503 ModelGatewayUnavailableError
    def fail_both(self, url, json=None, headers=None):
        raise httpx.ConnectError("Connection refused")

    mocker.patch.object(httpx.Client, "post", fail_both)
    with pytest.raises(ModelGatewayUnavailableError) as exc_info:
        gw.generate_structured_sync(
            task_name="total_outage_test",
            system_prompt="Classify.",
            user_prompt="Test outage",
            schema_model=SimpleExtraction,
            tier=ModelTier.TIER1,
        )
    assert exc_info.value.status_code == 503


# =============================================================================
# 4. HARD FINOPS BUDGET & BACKEND CIRCUIT BREAKERS
# =============================================================================


def test_run_budget_circuit_breakers_trip_and_annotate_otel_span():
    exporter = install_in_memory_exporter()
    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="mock",
    )
    gw = ModelGateway(cfg)

    # A) max_steps overflow
    step_budget = RunBudget(max_steps=1, max_tokens=50_000, max_wall_time_s=60.0)
    gw.generate_structured_sync(
        task_name="step1_ok",
        system_prompt="Extract.",
        user_prompt="Test",
        schema_model=SimpleExtraction,
        budget=step_budget,
        tenant_id="tenant-finops",
    )
    with pytest.raises(BudgetExceededError) as step_exc:
        gw.generate_structured_sync(
            task_name="step2_blocked",
            system_prompt="Extract.",
            user_prompt="Test",
            schema_model=SimpleExtraction,
            budget=step_budget,
            tenant_id="tenant-finops",
        )
    assert step_exc.value.status_code == 503

    # B) max_tokens overflow
    tok_budget = RunBudget(max_steps=10, max_tokens=10, max_wall_time_s=60.0)
    with pytest.raises(BudgetExceededError):
        gw.generate_structured_sync(
            task_name="token_overflow",
            system_prompt="Extract.",
            user_prompt="Longer input exceeding ten tokens immediately",
            schema_model=SimpleExtraction,
            budget=tok_budget,
            tenant_id="tenant-finops",
        )

    # C) wall-clock overflow
    time_budget = RunBudget(max_steps=10, max_tokens=50_000, max_wall_time_s=0.001)
    time.sleep(0.01)
    with pytest.raises(BudgetExceededError):
        gw.generate_structured_sync(
            task_name="wall_clock_overflow",
            system_prompt="Extract.",
            user_prompt="Test",
            schema_model=SimpleExtraction,
            budget=time_budget,
            tenant_id="tenant-finops",
        )

    spans = exporter.get_finished_spans()
    tripped_spans = [s for s in spans if s.name == "llm.step2_blocked"]
    assert tripped_spans
    assert dict(tripped_spans[-1].attributes)["circuit_breaker_tripped"] is True


def test_endpoint_circuit_breaker_opens_on_consecutive_5xx(mocker):
    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="openai_compatible",
        LLM_BASE_URL="http://127.0.0.1:8080/v1",
        ALLOW_REMOTE_PUBLIC_LLM=False,
        LLM_CIRCUIT_BREAKER_THRESHOLD=2,
        LLM_CIRCUIT_BREAKER_COOLDOWN_SECONDS=60.0,
    )
    gw = ModelGateway(cfg)

    post_calls = 0

    def always_503(self, url, json=None, headers=None):
        nonlocal post_calls
        post_calls += 1
        return _make_http_response(503, '{"error": "overloaded"}')

    mocker.patch.object(httpx.Client, "post", always_503)

    with pytest.raises(ModelGatewayUnavailableError):
        gw.generate_structured_sync(
            task_name="breaker_test",
            system_prompt="Extract.",
            user_prompt="Test",
            schema_model=SimpleExtraction,
            tier=ModelTier.TIER2,
        )
    # Threshold=2 opened the breaker; a new call must short-circuit without hitting httpx again!
    calls_before = post_calls
    with pytest.raises(ModelGatewayUnavailableError) as open_exc:
        gw.generate_structured_sync(
            task_name="breaker_short_circuit",
            system_prompt="Extract.",
            user_prompt="Test",
            schema_model=SimpleExtraction,
            tier=ModelTier.TIER2,
        )
    assert post_calls == calls_before
    assert open_exc.value.details.get("circuit_breaker_tripped") is True


# =============================================================================
# 5. PII-SAFE MLX_LM.LORA TRAJECTORY CAPTURE
# =============================================================================


def test_trajectory_capture_scrubs_pii_and_writes_pure_mlx_jsonl(tmp_path):
    train_path = tmp_path / "train.jsonl"
    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="mock",
        TRAJECTORY_CAPTURE_PATH=str(train_path),
    )
    gw = ModelGateway(cfg)

    secret_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    prompt_with_pii = (
        f"Contact founder@secretstartup.io using Bearer {secret_jwt} "
        "and backup key sk-live1234567890abcdef1234567890 for Fintech MVP."
    )

    gw.generate_structured_sync(
        task_name="refine_capture_test",
        system_prompt="Refine startup idea.",
        user_prompt=prompt_with_pii,
        schema_model=RefinedIdea,
        tenant_id="tenant-capture",
    )

    assert train_path.exists()
    meta_path = tmp_path / "train.jsonl.meta.jsonl"
    assert meta_path.exists()

    train_lines = [json.loads(line) for line in train_path.read_text(encoding="utf-8").splitlines()]
    assert len(train_lines) == 1
    # Pure mlx_lm.lora schema: ONLY top-level "messages" key!
    assert list(train_lines[0].keys()) == ["messages"]
    roles = [m["role"] for m in train_lines[0]["messages"]]
    assert roles == ["system", "user", "assistant"]

    user_msg = train_lines[0]["messages"][1]["content"]
    assert "founder@secretstartup.io" not in user_msg
    assert "[REDACTED_EMAIL]" in user_msg
    assert secret_jwt not in user_msg
    assert "sk-live1234567890abcdef1234567890" not in user_msg
    assert "[REDACTED_KEY]" in user_msg

    # Metadata stored separately in sidecar
    meta_lines = [json.loads(line) for line in meta_path.read_text(encoding="utf-8").splitlines()]
    assert meta_lines[0]["task"] == "refine_capture_test"
    assert meta_lines[0]["schema_name"] == "RefinedIdea"
    assert meta_lines[0]["tenant_id"] == "tenant-capture"


# =============================================================================
# 6. OTEL TOOL & WORKFLOW CHAIN SPAN EMISSION
# =============================================================================


def test_tool_and_workflow_chain_spans_recorded():
    exporter = install_in_memory_exporter()

    from services.agent_tools import find_funding_options
    from services.agent_workflow import funding_analysis_node

    asyncio.run(find_funding_options.ainvoke({"domain": "Fintech", "stage": "pre-seed"}))
    asyncio.run(
        funding_analysis_node(
            {
                "raw_idea": "Fintech treasury platform",
                "tenant_id": "tenant-otel",
                "actor_id": 1,
                "team_id": "tenant-otel:room1",
                "messages": [],
                "validation_profile": {"refined_concept": {"core_domain": "Fintech"}},
                "dimensions": {},
                "dimension_explanations": {},
                "domain": [],
                "domain_confidence": 0.0,
                "overall_score": 0.0,
                "cofounder_matches": [],
                "market_insights": {},
                "funding_report": "",
                "legal_report": "",
                "final_report": "",
                "next_action": "continue_to_funding",
            }
        )
    )

    spans = exporter.get_finished_spans()
    kinds = {s.name: dict(s.attributes).get("openinference.span.kind") for s in spans}
    assert kinds.get("tool.find_funding_options") == "TOOL"
    assert kinds.get("workflow.funding_analysis") == "CHAIN"

    chain_spans = [s for s in spans if s.name == "workflow.funding_analysis"]
    assert dict(chain_spans[-1].attributes)["tenant_id"] == "tenant-otel"


# =============================================================================
# 7. 2-STAGE BATCHED CO-FOUNDER MATCHING FUNNEL (ZERO N+1, 0 GB LEXICAL)
# =============================================================================


def test_two_stage_matching_uses_single_batched_llm_call_no_pii_and_tenant_isolated(
    db_session, mocker
):
    tenant_a = Tenant(id=str(uuid.uuid4()), name="Tenant A", slug=f"ta-{uuid.uuid4().hex[:8]}")
    tenant_b = Tenant(id=str(uuid.uuid4()), name="Tenant B", slug=f"tb-{uuid.uuid4().hex[:8]}")
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    skills_pool = {}
    for sname in ["Python", "FastAPI", "Fintech", "Security", "React", "Marketing"]:
        sk = Skill(name=sname)
        db_session.add(sk)
        skills_pool[sname] = sk
    db_session.flush()

    # Seed 15 active candidates in Tenant A + 5 in Tenant B
    pw = AuthService.get_password_hash("Password123!")
    for i in range(15):
        u = User(
            tenant_id=tenant_a.id,
            role="founder",
            is_active=True,
            name=f"Alpha Founder {i}",
            email=f"alpha.secret.{i}@tenant-a.io",
            hashed_password=pw,
            location="San Francisco",
            interest="Fintech, Payments" if i % 2 == 0 else "SaaS, Cloud",
            personality="Built secure Python FastAPI fintech ledgers" if i < 6 else "Growth marketer",
            commitment_level=0.9,
        )
        u.skills = [skills_pool["Python"], skills_pool["Fintech"]] if i < 8 else [skills_pool["Marketing"]]
        db_session.add(u)

    for j in range(5):
        u = User(
            tenant_id=tenant_b.id,
            role="founder",
            is_active=True,
            name=f"Beta Secret {j}",
            email=f"beta.secret.{j}@tenant-b.io",
            hashed_password=pw,
            location="New York",
            interest="Fintech",
            personality="Python Fintech architect",
            commitment_level=0.95,
        )
        u.skills = [skills_pool["Python"], skills_pool["Fintech"], skills_pool["Security"]]
        db_session.add(u)
    db_session.commit()

    # Ensure SentenceTransformer is NEVER touched in default lexical 0-GB mode
    mocker.patch(
        "services.matching_service.get_embedding_model",
        side_effect=AssertionError("SentenceTransformer must not be loaded in lexical mode!"),
    )

    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="mock",
        EMBEDDING_MODE="lexical",
    )
    gw = ModelGateway(cfg)
    spy = mocker.spy(gw, "generate_structured_sync")

    results = get_smart_matches(
        "A Python FastAPI Fintech treasury compliance platform needing security and backend expertise",
        db_session,
        top_k=8,
        tenant_id=tenant_a.id,
        gateway=gw,
    )

    # CRITICAL PROOF: EXACTLY 1 batched LLM call for 15 candidates (zero N+1!)
    assert spy.call_count == 1
    assert len(results) == 8

    # Strict tenant isolation: zero Tenant B candidates
    returned_names = {r.name for r in results}
    assert all(name.startswith("Alpha Founder") for name in returned_names)
    assert not any("Beta Secret" in name for name in returned_names)

    # Zero email PII leaked into the LLM prompt
    sent_user_prompt = spy.call_args.kwargs["user_prompt"]
    assert "@tenant-a.io" not in sent_user_prompt
    assert "@tenant-b.io" not in sent_user_prompt
    assert "Beta Secret" not in sent_user_prompt

    # Sorted descending by match percentage
    percentages = [r.match_percentage for r in results]
    assert percentages == sorted(percentages, reverse=True)


# =============================================================================
# 8. OPTIONAL LIVE LOCAL / TAILSCALE MLX SMOKE TEST
# =============================================================================


@pytest.mark.live_local
def test_live_local_openai_compatible_server_smoke():
    """Optional live smoke test against `LLM_BASE_URL` (e.g., mlx_lm.server or Tailscale MacBook Pro)."""
    base_url = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8080/v1").rstrip("/")
    try:
        r = httpx.get(f"{base_url}/models", timeout=1.5)
        if r.status_code != 200:
            pytest.skip(f"Local LLM server at {base_url} returned HTTP {r.status_code}")
    except Exception as exc:
        pytest.skip(f"Local LLM server not reachable at {base_url}: {exc}")

    cfg = Settings(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        LLM_PROVIDER="openai_compatible",
        LLM_BASE_URL=base_url,
        ALLOW_REMOTE_PUBLIC_LLM=False,
    )
    gw = ModelGateway(cfg)
    res = gw.generate_structured_sync(
        task_name="live_local_smoke",
        system_prompt="Classify startup idea domain and confidence.",
        user_prompt="A B2B fintech invoice reconciliation engine for SaaS CFOs.",
        schema_model=SimpleExtraction,
        tier=ModelTier.TIER1,
    )
    assert isinstance(res.parsed, SimpleExtraction)
    assert 0.0 <= res.parsed.confidence <= 1.0
