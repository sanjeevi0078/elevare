"""
Working-Memory Context Compaction (Tier-1 Memory) with Prefix-Stable Prompt Layout
==================================================================================
Keeps per-run LLM context under a strict token budget while preserving prefix
KV / prompt caching:

    [static system prompt]                 <- byte-identical across calls (cacheable)
    [compacted history block 1..N]         <- append-only: a block, once written, never changes
    [recent verbatim turns]                <- sliding window, the only mutable part
    [dynamic user payload]                 <- always last

Rules:
- History is compacted in fixed-size blocks counted from the START of the
  conversation, so adding turns only ever appends new blocks. The rendered text
  for history H is therefore a strict prefix of the rendering for any extension
  of H (until the hard token budget forces elision of the oldest blocks).
- Oversized messages are externalized to the `ArtifactStore` (tenant-scoped) and
  replaced by an `[artifact:<id> ...]` pointer + bounded preview; without a DB
  they are truncated with an explicit marker.
- Block summaries are deterministic (no LLM call), so compaction is reproducible
  and safe to replay after a durable-execution resume.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from config import settings

WORKING_MEMORY_MAX_MESSAGES = 32
HISTORY_OPEN = "<compacted_history>"
HISTORY_CLOSE = "</compacted_history>"

_ROLE_ALIASES = {"human": "user", "ai": "assistant", "tool": "tool", "system": "system"}


def estimate_tokens(text: str) -> int:
    """Cheap, deterministic token estimate (~4 chars/token, the usual BPE average for English)."""
    return int(math.ceil(len(text or "") / 4.0))


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def normalize_message(message: Any) -> Dict[str, str]:
    """Normalize LangChain `BaseMessage`, dicts, or `(role, content)` tuples to `{role, content}`."""
    if isinstance(message, Mapping):
        role = str(message.get("role") or message.get("type") or "user")
        content = message.get("content", "")
    elif isinstance(message, (tuple, list)) and len(message) == 2:
        role, content = str(message[0]), message[1]
    else:
        role = str(getattr(message, "type", None) or getattr(message, "role", None) or "user")
        content = getattr(message, "content", "")
    if not isinstance(content, str):
        content = str(content)
    return {"role": _ROLE_ALIASES.get(role, role), "content": content}


def bounded_add_messages(left: Optional[List[Any]], right: Optional[List[Any]]) -> List[Any]:
    """LangGraph state reducer: append, then keep only the newest WORKING_MEMORY_MAX_MESSAGES.

    Replaces the unbounded `operator.add` reducer so checkpointed state cannot grow without limit.
    """
    merged = list(left or []) + list(right or [])
    if len(merged) > WORKING_MEMORY_MAX_MESSAGES:
        merged = merged[-WORKING_MEMORY_MAX_MESSAGES:]
    return merged


@dataclass
class CompactedContext:
    system_prompt: str
    summary_blocks: List[str]
    recent_messages: List[Dict[str, str]]
    elided_blocks: int = 0
    elided_messages: int = 0
    compacted_message_count: int = 0
    artifact_ids: List[str] = field(default_factory=list)

    @property
    def system_prefix_sha256(self) -> str:
        return _sha(self.system_prompt)

    def history_block(self) -> str:
        if not (self.summary_blocks or self.elided_blocks or self.elided_messages):
            return ""
        lines = [HISTORY_OPEN]
        if self.elided_blocks:
            lines.append(f"[{self.elided_blocks} earlier block(s) elided to fit the token budget]")
        lines.extend(self.summary_blocks)
        if self.elided_messages:
            lines.append(f"[{self.elided_messages} later turn(s) elided to fit the token budget]")
        lines.append(HISTORY_CLOSE)
        return "\n".join(lines)

    def to_messages(self, dynamic_user_prompt: Optional[str] = None) -> List[Dict[str, str]]:
        msgs: List[Dict[str, str]] = [{"role": "system", "content": self.system_prompt}]
        hist = self.history_block()
        if hist:
            msgs.append({"role": "user", "content": hist})
        msgs.extend(self.recent_messages)
        if dynamic_user_prompt:
            msgs.append({"role": "user", "content": dynamic_user_prompt})
        return msgs

    def render(self, dynamic_user_prompt: Optional[str] = None) -> str:
        return "\n\n".join(
            f"{m['role']}: {m['content']}" for m in self.to_messages(dynamic_user_prompt)
        )

    def stable_prefix(self) -> str:
        """The portion expected to stay byte-identical as the conversation grows."""
        return "\n\n".join([self.system_prompt, *self.summary_blocks])

    @property
    def total_tokens(self) -> int:
        return sum(estimate_tokens(m["content"]) for m in self.to_messages())


class ContextCompactor:
    """Deterministic, budget-bounded working-memory compactor."""

    def __init__(
        self,
        *,
        max_tokens: Optional[int] = None,
        keep_recent: int = 6,
        block_size: int = 4,
        max_message_chars: int = 1200,
        summary_chars_per_message: int = 160,
        artifact_threshold_bytes: Optional[int] = None,
    ) -> None:
        if block_size < 1 or keep_recent < 0:
            raise ValueError("block_size must be >= 1 and keep_recent >= 0")
        self.max_tokens = int(max_tokens or settings.CONTEXT_MAX_TOKENS)
        self.keep_recent = keep_recent
        self.block_size = block_size
        self.max_message_chars = max_message_chars
        self.summary_chars_per_message = summary_chars_per_message
        self.artifact_threshold_bytes = int(
            artifact_threshold_bytes or settings.ARTIFACT_EXTERNALIZE_THRESHOLD_BYTES
        )

    # ------------------------------------------------------------------ pieces

    def _shrink(
        self,
        msg: Dict[str, str],
        *,
        db: Any,
        tenant_id: Optional[str],
        run_id: Optional[str],
        artifact_store: Any,
        artifact_ids: List[str],
    ) -> Dict[str, str]:
        content = msg["content"]
        if len(content.encode("utf-8")) <= self.artifact_threshold_bytes and len(content) <= self.max_message_chars:
            return msg
        if db is not None and tenant_id:
            from services.artifact_store import ArtifactStore

            store = artifact_store or ArtifactStore()
            ref = store.put(
                db,
                tenant_id=tenant_id,
                payload=content,
                artifact_type="context_blob",
                run_id=run_id,
            )
            artifact_ids.append(ref.artifact_id)
            return {"role": msg["role"], "content": ref.to_context_marker()}
        cut = len(content) - self.max_message_chars
        return {
            "role": msg["role"],
            "content": content[: self.max_message_chars] + f" …[truncated {cut} chars]",
        }

    def summarize_block(self, block: Sequence[Dict[str, str]], start_index: int) -> str:
        """Deterministic extractive block summary (first N chars of each turn, whitespace-collapsed)."""
        end_index = start_index + len(block) - 1
        lines = [f"[turns {start_index}-{end_index}]"]
        for m in block:
            flat = " ".join(m["content"].split())
            if len(flat) > self.summary_chars_per_message:
                flat = flat[: self.summary_chars_per_message - 1] + "…"
            lines.append(f"- {m['role']}: {flat}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ main

    def compact(
        self,
        messages: Iterable[Any],
        *,
        system_prompt: str,
        db: Any = None,
        tenant_id: Optional[str] = None,
        run_id: Optional[str] = None,
        artifact_store: Any = None,
    ) -> CompactedContext:
        artifact_ids: List[str] = []
        normalized = [normalize_message(m) for m in messages]
        normalized = [m for m in normalized if m["role"] != "system"]
        normalized = [
            self._shrink(
                m,
                db=db,
                tenant_id=tenant_id,
                run_id=run_id,
                artifact_store=artifact_store,
                artifact_ids=artifact_ids,
            )
            for m in normalized
        ]

        compactable = max(0, len(normalized) - self.keep_recent)
        n_blocks = compactable // self.block_size
        cutoff = n_blocks * self.block_size
        blocks = [
            self.summarize_block(normalized[i : i + self.block_size], i)
            for i in range(0, cutoff, self.block_size)
        ]
        ctx = CompactedContext(
            system_prompt=system_prompt,
            summary_blocks=blocks,
            recent_messages=normalized[cutoff:],
            compacted_message_count=cutoff,
            artifact_ids=artifact_ids,
        )

        # Hard budget: elide oldest summary blocks first, then oldest verbatim turns.
        while ctx.total_tokens > self.max_tokens and ctx.summary_blocks:
            ctx.summary_blocks.pop(0)
            ctx.elided_blocks += 1
        while ctx.total_tokens > self.max_tokens and len(ctx.recent_messages) > 1:
            ctx.recent_messages.pop(0)
            ctx.elided_messages += 1
        return ctx


def build_prefix_stable_prompt(
    static_system_prompt: str,
    dynamic_sections: Mapping[str, Any],
) -> tuple[str, str]:
    """Split a prompt into an immutable cacheable system prefix and a dynamic user suffix.

    Dynamic sections render in the caller's insertion order inside XML-ish tags so the
    static prefix never contains per-request data.
    """
    parts = []
    for name, value in dynamic_sections.items():
        if value is None or value == "":
            continue
        parts.append(f"<{name}>\n{value}\n</{name}>")
    return static_system_prompt, "\n\n".join(parts)
