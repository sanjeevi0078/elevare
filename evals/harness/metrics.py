"""Deterministic metric math shared by both eval suites (no model calls)."""

from __future__ import annotations

from collections import Counter
from math import comb
from typing import Dict, Iterable, List, Optional, Sequence


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator (Chen et al., 2021): 1 - C(n-c, k) / C(n, k).

    n = samples drawn for the case, c = correct samples, k <= n.
    """
    if not 0 <= c <= n:
        raise ValueError(f"need 0 <= c <= n, got c={c}, n={n}")
    if not 1 <= k <= n:
        raise ValueError(f"need 1 <= k <= n, got k={k}, n={n}")
    if n - c < k:
        return 1.0
    return 1.0 - comb(n - c, k) / comb(n, k)


def mean(values: Iterable[float]) -> Optional[float]:
    vals = list(values)
    return sum(vals) / len(vals) if vals else None


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Nearest-rank percentile (q in [0, 100])."""
    vals = sorted(values)
    if not vals:
        return None
    rank = max(1, min(len(vals), int(-(-q * len(vals) // 100))))
    return float(vals[rank - 1])


def tool_precision_recall(actual: Sequence[str], expected: Sequence[str]) -> Dict[str, float]:
    """Multiset precision/recall plus an order-aware exact-sequence flag.

    Empty-vs-empty is perfect (a correct "call nothing" trajectory).
    """
    a, e = Counter(actual), Counter(expected)
    hit = sum((a & e).values())
    precision = hit / sum(a.values()) if a else (1.0 if not e else 0.0)
    recall = hit / sum(e.values()) if e else 1.0
    return {"precision": precision, "recall": recall, "order_exact": float(list(actual) == list(expected))}


def ratio(num: int, den: int) -> Optional[float]:
    return num / den if den else None


def rate_list(flags: List[bool]) -> Optional[float]:
    return ratio(sum(1 for f in flags if f), len(flags))
