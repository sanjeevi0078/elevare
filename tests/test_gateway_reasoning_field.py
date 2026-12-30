"""mlx_lm.server puts the reply in `message.reasoning` (content=None) whenever the prompt holds an
unclosed `<think>` token, which our own JSON output contract does. Pin how the gateway reads it."""
from __future__ import annotations

from services.model_gateway import _message_text

JSON = '{"tool_name": "send_connection_email", "arguments": {"recipient_user_id": 397}}'


def test_reasoning_field_is_the_answer_when_thinking_is_off():
    assert _message_text({"role": "assistant", "content": None, "reasoning": JSON}, False) == JSON
    assert _message_text({"role": "assistant", "content": "", "reasoning_content": JSON}, False) == JSON


def test_content_wins_when_present():
    assert _message_text({"content": JSON, "reasoning": "scratch work"}, False) == JSON


def test_reasoning_is_never_promoted_when_thinking_is_on():
    assert _message_text({"content": None, "reasoning": "let me think..."}, True) == ""


def test_empty_message():
    assert _message_text({}, False) == ""
