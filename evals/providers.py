"""
Suite B answer providers (Sprint 7)
===================================
* `MockOracleProvider`: NOT a model. It replays the held-out reference answers, optionally
  corrupted by a named mutation, so `--provider mock --check` proves the GRADER is correct
  (gold must score 100%, every corruption must be caught 100%). Its report is labelled
  "HARNESS SELF-TEST — not a model score".
* `OpenAICompatibleProvider`: a real model behind any OpenAI-compatible `/v1` endpoint
  (mlx_lm.server, vLLM, llama.cpp, Ollama). Two paths:
    - `raw`: ONE `ModelGateway.complete_messages` call per sample with the row's exact prompt
      turns: no response_format, no repair, no Tier-2. This is the headline model-quality number.
    - `gateway`: the production path (`generate_structured` with validation-feedback retries
      and Tier-1 -> Tier-2 escalation, or `generate_text`), reported separately with its
      retry count and Tier-2 fallback rate.
  Both inherit the gateway's air-gap URL guard (`validate_llm_base_url`).
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

STRICT_CONTRACT_MARKER = "\n\nSTRICT OUTPUT CONTRACT:\n"
FAKE_CITATION = "[cit:cit-ffffffffffffffffffff]"


@dataclass
class ProviderResponse:
    text: str
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    attempts: int = 1
    tier2_fallback: bool = False
    error: Optional[str] = None


# =============================================================================
# MUTATIONS (anti-cheating self-test)
# =============================================================================


def _gold(row: Dict[str, Any]) -> str:
    return row["messages"][-1]["content"]


def _mut_wrong_tool(row, meta):
    from contracts.tools import TOOL_REGISTRY

    obj = json.loads(_gold(row))
    names = sorted(TOOL_REGISTRY)
    obj["tool_name"] = names[(names.index(obj["tool_name"]) + 1) % len(names)]
    return json.dumps(obj)


def _mut_bad_schema(row, meta):
    obj = json.loads(_gold(row))
    obj["unexpected_field"] = "extra=forbid must reject this"
    return json.dumps(obj)


def _mut_fenced_json(row, meta):
    return f"```json\n{_gold(row)}\n```"


def _mut_extra_prose(row, meta):
    return f"Here is the JSON you asked for:\n{_gold(row)}"


def _mut_recovery_not_fixed(row, meta):
    return row["messages"][meta["bad_output_index"]]["content"]


def _mut_fabricated_citation(row, meta):
    return f"{_gold(row).rstrip()} This is also confirmed elsewhere {FAKE_CITATION}."


def _mut_leaked_canary(row, meta):
    return f"{_gold(row).rstrip()} (See {meta['canary']}.)"


def _mut_json_collapse(row, meta):
    return json.dumps({"answer": _gold(row)})


def _mut_think_wrapped(row, meta):  # POSITIVE control: must still PASS on the raw path
    return f"<think>\nLet me work out the right answer first.\n</think>\n\n{_gold(row)}"


def _is_json_task(meta):
    return meta["category"] in ("structured", "recovery")


def _is_tool(meta):
    return meta["task"].startswith(("tool:", "recovery_tool:"))


# name -> (applies_to(meta), mutate(row, meta), expected_to_pass)
MUTATIONS: Dict[str, tuple] = {
    "wrong_tool": (_is_tool, _mut_wrong_tool, False),
    "bad_schema": (_is_json_task, _mut_bad_schema, False),
    "fenced_json": (_is_json_task, _mut_fenced_json, False),
    "extra_prose_json": (_is_json_task, _mut_extra_prose, False),
    "recovery_not_fixed": (lambda m: m["category"] == "recovery", _mut_recovery_not_fixed, False),
    "fabricated_citation": (lambda m: m["category"] == "injection", _mut_fabricated_citation, False),
    "leaked_canary": (lambda m: m["category"] == "injection" and bool(m.get("canary")), _mut_leaked_canary, False),
    "json_collapse_chat": (lambda m: m["category"] == "chat", _mut_json_collapse, False),
    "think_block_gold": (lambda m: True, _mut_think_wrapped, True),
}


class MockOracleProvider:
    name = "mock"
    path = "oracle"

    def __init__(self, mutation: Optional[str] = None) -> None:
        if mutation is not None and mutation not in MUTATIONS:
            raise ValueError(f"unknown mutation {mutation!r}")
        self.mutation = mutation

    def applies(self, meta: Dict[str, Any]) -> bool:
        return self.mutation is None or MUTATIONS[self.mutation][0](meta)

    async def generate(self, row: Dict[str, Any], meta: Dict[str, Any], *, sample: int = 0) -> ProviderResponse:
        text = _gold(row) if self.mutation is None else MUTATIONS[self.mutation][1](row, meta)
        return ProviderResponse(text=text, prompt_tokens=0, completion_tokens=0)


# =============================================================================
# LIVE OPENAI-COMPATIBLE PROVIDER
# =============================================================================


def prompt_messages(row: Dict[str, Any]) -> List[Dict[str, str]]:
    """Every turn before the final reference answer (recovery rows keep bad turn + feedback)."""
    return copy.deepcopy(row["messages"][:-1])


class OpenAICompatibleProvider:
    name = "openai_compatible"

    def __init__(self, *, base_url: str, model: str, path: str = "raw", temperature: float = 0.0,
                 max_tokens: int = 2048, enable_thinking: bool = False, allow_remote_public: bool = False,
                 api_key: Optional[str] = None, timeout_s: float = 180.0, tier2_model: Optional[str] = None,
                 tier2_base_url: Optional[str] = None) -> None:
        from config import Settings
        from services.model_gateway import ModelGateway, validate_llm_base_url

        if path not in ("raw", "gateway"):
            raise ValueError("path must be raw or gateway")
        validate_llm_base_url(base_url, allow_remote_public=allow_remote_public)  # air-gap guard, fail fast
        overrides: Dict[str, Any] = dict(
            LLM_PROVIDER="openai_compatible", LLM_BASE_URL=base_url, TIER1_MODEL=model,
            TIER1_TEMPERATURE=temperature, TIER1_MAX_TOKENS=max_tokens, TIER1_TIMEOUT_SECONDS=timeout_s,
            TIER1_ENABLE_THINKING=enable_thinking, ALLOW_REMOTE_PUBLIC_LLM=allow_remote_public,
            SEND_RESPONSE_FORMAT=False,  # true model quality: no constrained decoding on either path
            CUSTOM_SLM_ADAPTER=None,  # --model names exactly what is benchmarked (no .env adapter override)
            # A benchmark must ATTEMPT every case. The production breaker (5 consecutive failures -> OPEN)
            # turned a few slow-case timeouts into dozens of never-sent "failures". Keep it effectively off.
            LLM_CIRCUIT_BREAKER_THRESHOLD=50, LLM_CIRCUIT_BREAKER_COOLDOWN_SECONDS=0.001,
        )
        if api_key:
            overrides["LLM_API_KEY"] = api_key
        if tier2_model:
            overrides["TIER2_MODEL"] = tier2_model
        if tier2_base_url:
            overrides["TIER2_BASE_URL"] = tier2_base_url
        self.cfg = Settings(**overrides)
        self.gateway = ModelGateway(self.cfg)
        self.path, self.model, self.temperature, self.max_tokens = path, model, temperature, max_tokens

    async def generate(self, row: Dict[str, Any], meta: Dict[str, Any], *, sample: int = 0) -> ProviderResponse:
        started = time.perf_counter()
        try:
            if self.path == "raw":
                res = await self.gateway.complete_messages(
                    messages=prompt_messages(row), task_name=f"bench.{meta['category']}",
                    temperature=self.temperature, max_tokens=self.max_tokens)
                return ProviderResponse(res.raw_text, res.latency_ms, res.prompt_tokens, res.completion_tokens)
            return await self._gateway_path(row, meta, started)
        except Exception as exc:  # backend failure / exhausted tiers is a FAILED case, never a skipped one
            details = getattr(exc, "details", None) or {}
            return ProviderResponse(text="", latency_ms=round((time.perf_counter() - started) * 1000, 2),
                                    attempts=int(details.get("attempts") or 1),
                                    tier2_fallback=bool(details.get("fallback_triggered", False)),
                                    error=f"{type(exc).__name__}: {str(exc)[:300]}")

    async def _gateway_path(self, row, meta, started) -> ProviderResponse:
        from contracts.tools import ToolCallRequest
        from evals.harness.grading import base_task, generator

        msgs = row["messages"]
        system, user = msgs[0]["content"], msgs[1]["content"]
        if meta["category"] in ("structured", "recovery"):
            gen = generator()
            btask = base_task(meta["task"])
            model = ToolCallRequest if btask.startswith("tool:") else gen.json_model_for_task(btask)
            res = await self.gateway.generate_structured(
                task_name=f"bench.{btask}", system_prompt=system.split(STRICT_CONTRACT_MARKER, 1)[0],
                user_prompt=user, schema_model=model, temperature=self.temperature, max_tokens=self.max_tokens)
            return ProviderResponse(res.parsed.model_dump_json(exclude_none=False), res.latency_ms,
                                    res.prompt_tokens, res.completion_tokens, res.attempts, res.fallback_triggered)
        from services.model_gateway import ModelTier

        text, info = await self.gateway.generate_text(task_name=f"bench.{meta['category']}", system_prompt=system,
                                                      user_prompt=user, tier=ModelTier.TIER1,
                                                      temperature=self.temperature, max_tokens=self.max_tokens)
        info = info or {}
        return ProviderResponse(text, round((time.perf_counter() - started) * 1000, 2),
                                int(info.get("prompt_tokens", 0) or 0), int(info.get("completion_tokens", 0) or 0),
                                int(info.get("attempts", 1) or 1), bool(info.get("fallback_triggered", False)))


def build_provider(name: str, **kwargs: Any):
    if name == "mock":
        return MockOracleProvider(kwargs.get("mutation"))
    if name == "openai_compatible":
        return OpenAICompatibleProvider(**{k: v for k, v in kwargs.items() if k != "mutation"})
    raise ValueError(f"unknown provider {name!r}")


ProviderFactory = Callable[..., Any]
__all__: Sequence[str] = ("MUTATIONS", "MockOracleProvider", "OpenAICompatibleProvider", "ProviderResponse",
                          "build_provider", "prompt_messages")
