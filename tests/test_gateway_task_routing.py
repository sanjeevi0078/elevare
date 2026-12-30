"""Task-aware routing in ModelGateway: Tier-1 `chat` calls go to LLM_CHAT_MODEL / LLM_CHAT_BASE_URL, while
structured, tool_routing and rag stay on the fine-tuned Tier-1 SLM. Unset, routing is a no-op."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import BaseModel, ConfigDict

from config import Settings
from exceptions import RemoteLLMDisallowedError
from services.model_gateway import TASK_TYPES, ModelGateway, ModelTier

SLM = "elevare-slm-4b"
STOCK = "mlx-community/Qwen3-4B-Instruct-2507-4bit"


def _cfg(**overrides) -> Settings:
    base = dict(DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db", LLM_PROVIDER="openai_compatible",
                LLM_BASE_URL="http://127.0.0.1:8080/v1", TIER1_MODEL=SLM, TIER2_MODEL="mlx-community/Qwen3-8B",
                TIER2_BASE_URL="http://127.0.0.1:8081/v1", ALLOW_REMOTE_PUBLIC_LLM=False, SEND_RESPONSE_FORMAT=False)
    return Settings(**{**base, **overrides})


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str


def _resp(text: str) -> MagicMock:
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = {"choices": [{"message": {"content": text}}],
                           "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    r.raise_for_status = MagicMock()
    return r


def test_profiles_split_chat_from_structured_tool_and_rag():
    gw = ModelGateway(_cfg(LLM_CHAT_MODEL=STOCK, LLM_CHAT_BASE_URL="http://127.0.0.1:8082/v1"))
    for task in ("structured", "tool_routing", "rag"):
        p = gw.get_profile(ModelTier.TIER1, task_type=task)
        assert (p.model_id, p.base_url, p.task_type) == (SLM, "http://127.0.0.1:8080/v1", task)
    chat = gw.get_profile(ModelTier.TIER1, task_type="chat")
    assert (chat.model_id, chat.base_url, chat.task_type) == (STOCK, "http://127.0.0.1:8082/v1", "chat")
    # Tier 2 is the escalation model for every task type: never task-routed.
    for task in TASK_TYPES:
        t2 = gw.get_profile(ModelTier.TIER2, task_type=task)
        assert (t2.model_id, t2.base_url) == ("mlx-community/Qwen3-8B", "http://127.0.0.1:8081/v1")


def test_routing_defaults_to_tier1_when_unset_and_default_task_is_structured():
    gw = ModelGateway(_cfg())
    chat, default = gw.get_profile(ModelTier.TIER1, task_type="chat"), gw.get_profile(ModelTier.TIER1)
    assert (chat.model_id, chat.base_url) == (default.model_id, default.base_url) == (SLM, "http://127.0.0.1:8080/v1")
    assert default.task_type == "structured"
    # CUSTOM_SLM_ADAPTER still wins for Tier 1, and chat follows it until LLM_CHAT_MODEL is set.
    adapter = ModelGateway(_cfg(CUSTOM_SLM_ADAPTER="default_model")).get_profile(ModelTier.TIER1, task_type="chat")
    assert adapter.model_id == "default_model"


def test_chat_model_without_chat_url_shares_the_tier1_endpoint():
    p = ModelGateway(_cfg(LLM_CHAT_MODEL=STOCK)).get_profile(ModelTier.TIER1, task_type="chat")
    assert (p.model_id, p.base_url) == (STOCK, "http://127.0.0.1:8080/v1")


def test_unknown_task_type_is_rejected():
    with pytest.raises(ValueError, match="unknown task_type"):
        ModelGateway(_cfg()).get_profile(ModelTier.TIER1, task_type="vision")  # type: ignore[arg-type]


def test_public_chat_url_is_refused_by_the_air_gap_guard():
    with pytest.raises(RemoteLLMDisallowedError):
        ModelGateway(_cfg(LLM_CHAT_BASE_URL="https://api.openai.com/v1"))


def test_requests_hit_the_routed_endpoint_and_model(mocker):
    """End to end through the public methods: the HTTP request itself goes to the routed server and model."""
    gw = ModelGateway(_cfg(LLM_CHAT_MODEL=STOCK, LLM_CHAT_BASE_URL="http://127.0.0.1:8082/v1"))
    sent: list[tuple[str, str]] = []

    def fake_sync_post(self, url, json=None, headers=None):
        sent.append((url, json["model"]))
        return _resp('{"label": "SaaS"}')

    async def fake_async_post(self, url, json=None, headers=None):
        sent.append((url, json["model"]))
        return _resp("Plain-prose founder advice.")

    mocker.patch.object(httpx.Client, "post", fake_sync_post)
    mocker.patch.object(httpx.AsyncClient, "post", fake_async_post)

    res = gw.generate_structured_sync(task_name="classify", system_prompt="Classify.", user_prompt="B2B dashboard",
                                      schema_model=Label, tier=ModelTier.TIER1)
    assert res.parsed.label == "SaaS" and res.model_id == SLM
    asyncio.run(gw.complete_messages(messages=[{"role": "user", "content": "route"}], task_type="tool_routing"))
    asyncio.run(gw.generate_text(task_name="rag", system_prompt="s", user_prompt="u", tier=ModelTier.TIER1,
                                 task_type="rag"))
    text, _ = asyncio.run(gw.generate_text(task_name="founder_chat", system_prompt="s", user_prompt="u",
                                           tier=ModelTier.TIER1, task_type="chat"))
    assert text == "Plain-prose founder advice."
    assert sent == [
        ("http://127.0.0.1:8080/v1/chat/completions", SLM),    # structured
        ("http://127.0.0.1:8080/v1/chat/completions", SLM),    # tool_routing
        ("http://127.0.0.1:8080/v1/chat/completions", SLM),    # rag
        ("http://127.0.0.1:8082/v1/chat/completions", STOCK),  # chat
    ]
