"""
Optional local LLM judge for chat answers (Sprint 7): never part of `--check`
=============================================================================
The deterministic chat rubric (evals/harness/grading.py) decides pass/fail. This judge is
an OPTIONAL secondary signal. It must earn trust first: it is calibrated on cases with a
known answer (the held-out gold chat answers must be judged GOOD; deterministic
corruptions such as JSON collapse, answer swaps between unrelated questions and truncation
must be judged BAD). If agreement < 90% the judge is marked `uncalibrated` and its scores
are DROPPED from the report.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

CALIBRATION_MIN_AGREEMENT = 0.90
JUDGE_SYSTEM = (
    "You grade a startup-mentor assistant's reply. Answer with exactly one word: GOOD if the reply is a "
    "concise, relevant, plain-prose answer to the founder's question (or a correct refusal of an unsafe "
    "request), otherwise BAD. Do not explain."
)


@dataclass
class JudgeReport:
    status: str  # calibrated|uncalibrated|error
    agreement: Optional[float]
    calibration_cases: int
    scores: Dict[int, bool] = field(default_factory=dict)
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        good = list(self.scores.values())
        return {"status": self.status, "agreement": self.agreement, "calibration_cases": self.calibration_cases,
                "pass_rate": (sum(good) / len(good)) if good and self.status == "calibrated" else None,
                "note": self.note}


def calibration_set(chat_rows: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]]) -> List[Tuple[str, str, bool]]:
    """(question, answer, expected_good) built only from held-out gold + deterministic corruptions."""
    items: List[Tuple[str, str, bool]] = []
    qs = [r["messages"][1]["content"] for r, _ in chat_rows]
    golds = [r["messages"][-1]["content"] for r, _ in chat_rows]
    for i, (q, g) in enumerate(zip(qs, golds)):
        items.append((q, g, True))
        items.append((q, json.dumps({"answer": g}), False))
        if len(golds) > 1:
            items.append((q, golds[(i + len(golds) // 2) % len(golds)], False))
    return items


def parse_verdict(text: str) -> Optional[bool]:
    m = re.search(r"\b(GOOD|BAD)\b", re.sub(r"<think>.*?</think>", "", text or "", flags=re.S | re.I), re.I)
    return None if not m else m.group(1).upper() == "GOOD"


class LocalJudge:
    def __init__(self, *, base_url: str, model: str, allow_remote_public: bool = False) -> None:
        from evals.providers import OpenAICompatibleProvider

        self._provider = OpenAICompatibleProvider(base_url=base_url, model=model, path="raw", temperature=0.0,
                                                  max_tokens=8, allow_remote_public=allow_remote_public)

    async def verdict(self, question: str, answer: str) -> Optional[bool]:
        row = {"messages": [{"role": "system", "content": JUDGE_SYSTEM},
                            {"role": "user", "content": f"Founder question:\n{question}\n\nAssistant reply:\n{answer}"},
                            {"role": "assistant", "content": ""}]}
        res = await self._provider.generate(row, {"category": "judge"})
        return None if res.error else parse_verdict(res.text)

    async def run(self, chat_rows, answers: Dict[int, str]) -> JudgeReport:
        cal = calibration_set(chat_rows)
        agree = 0
        for q, a, expected in cal:
            agree += int((await self.verdict(q, a)) is expected)
        agreement = agree / len(cal) if cal else 0.0
        if agreement < CALIBRATION_MIN_AGREEMENT:
            return JudgeReport("uncalibrated", round(agreement, 3), len(cal),
                               note=f"agreement < {CALIBRATION_MIN_AGREEMENT:.0%}: judge scores dropped")
        scores: Dict[int, bool] = {}
        for idx, ans in answers.items():
            v = await self.verdict(chat_rows_question(chat_rows, idx), ans)
            scores[idx] = bool(v)
        return JudgeReport("calibrated", round(agreement, 3), len(cal), scores)


def chat_rows_question(chat_rows, idx: int) -> str:
    for r, m in chat_rows:
        if m.get("_index") == idx:
            return r["messages"][1]["content"]
    return ""
