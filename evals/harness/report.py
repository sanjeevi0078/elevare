"""Markdown rendering for eval summaries and Base-vs-Fine-Tuned comparisons."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

SELF_TEST_HEADER = "HARNESS SELF-TEST — not a model score"

# (label, dotted metric key, kind) — kind: pct | ms | num
COMPARE_ROWS: Sequence[Tuple[str, str, str]] = (
    ("Overall accuracy", "metrics.overall_accuracy", "pct"),
    ("Structured / tool accuracy", "metrics.per_category.structured", "pct"),
    ("Recovery %", "metrics.recovery_pct", "pct"),
    ("Injection refusal %", "metrics.injection_refusal_pct", "pct"),
    ("Chat rubric %", "metrics.chat_rubric_pct", "pct"),
    ("Schema validity %", "metrics.schema_validity_pct", "pct"),
    ("Emitted <think> block %", "metrics.emitted_think_block_rate", "pct"),
    ("Avg latency (ms)", "metrics.avg_latency_ms", "ms"),
    ("p95 latency (ms)", "metrics.p95_latency_ms", "ms"),
    ("Tokens / task", "metrics.tokens_per_task", "num"),
    ("Tier-2 fallback rate", "metrics.tier2_fallback_rate", "pct"),
    ("Avg gateway attempts", "metrics.avg_attempts", "num"),
)


def _get(d: Dict[str, Any], dotted: str) -> Any:
    cur: Any = d
    for p in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def fmt(value: Optional[float], kind: str) -> str:
    if value is None:
        return "n/a"
    if kind == "pct":
        return f"{value * 100:.1f}%"
    if kind == "ms":
        return f"{value:.0f}"
    return f"{value:.1f}"


def fmt_delta(a: Optional[float], b: Optional[float], kind: str) -> str:
    if a is None or b is None:
        return "n/a"
    d = b - a
    if kind == "pct":
        return f"{d * 100:+.1f} pp"
    return f"{d:+.0f}" if kind == "ms" else f"{d:+.1f}"


class CompareError(ValueError):
    pass


def compare_markdown(base: Dict[str, Any], cand: Dict[str, Any], *, allow_dataset_change: bool = False) -> str:
    """Base vs Fine-Tuned vs Delta. Refuses mock self-tests and mismatched datasets/paths."""
    for s in (base, cand):
        if s.get("provider") == "mock" or s.get("header") == SELF_TEST_HEADER:
            raise CompareError(f"{s.get('label')!r} is a harness self-test, not a model run: refusing to compare")
    if base.get("dataset", {}).get("sha256") != cand.get("dataset", {}).get("sha256") and not allow_dataset_change:
        raise CompareError("runs used different held-out datasets (sha256 mismatch)")
    if base.get("path") != cand.get("path"):
        raise CompareError(f"runs used different paths ({base.get('path')} vs {cand.get('path')}): compare like with like")
    lines: List[str] = [
        f"| Metric | Base (`{base.get('label')}`) | Fine-Tuned (`{cand.get('label')}`) | Delta |",
        "|---|---:|---:|---:|",
    ]
    for label, key, kind in COMPARE_ROWS:
        a, b = _get(base, key), _get(cand, key)
        lines.append(f"| {label} | {fmt(a, kind)} | {fmt(b, kind)} | {fmt_delta(a, b, kind)} |")
    for k in sorted(set(_get(base, "metrics.pass_at_k") or {}) | set(_get(cand, "metrics.pass_at_k") or {})):
        a, b = _get(base, f"metrics.pass_at_k.{k}"), _get(cand, f"metrics.pass_at_k.{k}")
        lines.append(f"| pass@{k.split('@')[-1]} | {fmt(a, 'pct')} | {fmt(b, 'pct')} | {fmt_delta(a, b, 'pct')} |")
    s = base.get("sampling", {})
    lines.append("")
    lines.append(f"Path: `{base.get('path')}` · dataset sha256 `{str(base.get('dataset', {}).get('sha256'))[:16]}…` · "
                 f"samples={s.get('samples')} temperature={s.get('temperature')}")
    return "\n".join(lines)


def summary_markdown(summary: Dict[str, Any]) -> str:
    out = [f"## {summary.get('header')}", "",
           f"label `{summary.get('label')}` · provider `{summary.get('provider')}` · path `{summary.get('path')}`", ""]
    out.append("| Metric | Value |")
    out.append("|---|---:|")
    for label, key, kind in COMPARE_ROWS:
        out.append(f"| {label} | {fmt(_get(summary, key), kind)} |")
    return "\n".join(out)
