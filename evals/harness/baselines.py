"""Versioned `--check` thresholds (evals/baselines/*.json) and dataset pinning."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

BASELINE_DIR = Path(__file__).resolve().parents[1] / "baselines"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_baseline(name_or_path: str | Path) -> Dict[str, Any]:
    path = Path(name_or_path)
    if not path.suffix:
        path = BASELINE_DIR / f"{name_or_path}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["_path"] = str(path)
    return data


def lookup(metrics: Dict[str, Any], dotted: str) -> Any:
    cur: Any = metrics
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def check_thresholds(metrics: Dict[str, Any], baseline: Dict[str, Any]) -> List[str]:
    """Return human-readable failures. A missing metric is a failure (never a silent pass)."""
    failures: List[str] = []
    for key, rule in baseline.get("thresholds", {}).items():
        value = lookup(metrics, key)
        if value is None:
            failures.append(f"{key}: metric missing")
            continue
        if "min" in rule and value < rule["min"]:
            failures.append(f"{key}: {value} < min {rule['min']}")
        if "max" in rule and value > rule["max"]:
            failures.append(f"{key}: {value} > max {rule['max']}")
        if "eq" in rule and value != rule["eq"]:
            failures.append(f"{key}: {value} != {rule['eq']}")
    return failures


def check_dataset_pin(actual_sha: str, baseline: Dict[str, Any], *, allow_change: bool) -> Optional[str]:
    pinned = baseline.get("dataset_sha256")
    if not pinned or pinned == actual_sha:
        return None
    msg = f"dataset sha256 {actual_sha[:16]}... != pinned {pinned[:16]}... ({baseline['_path']})"
    return None if allow_change else msg
