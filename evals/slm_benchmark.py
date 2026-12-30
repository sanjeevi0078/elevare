"""
Suite B: held-out SLM benchmark (Sprint 7)
===========================================
Runs the 60 held-out rows of `data/test.jsonl` (+ `.meta.jsonl`) against a provider and
grades every answer with the deterministic graders in `evals/harness/grading.py`.

  # Harness self-test (CI gate). NOT a model score.
  python evals/slm_benchmark.py --provider mock --check

  # Live model (raw single-shot path = headline model quality)
  python evals/slm_benchmark.py --provider openai_compatible --base-url http://127.0.0.1:8080/v1 \
      --model mlx-community/Qwen3-4B-4bit --label qwen3-4b-base
  # Production gateway path (retries + Tier-2) reported separately
  python evals/slm_benchmark.py ... --path gateway --label qwen3-4b-base-gw
  # pass@k (sampling: temperature defaults to 0.2 when --samples > 1)
  python evals/slm_benchmark.py ... --samples 5 --k 1 3
  # Base vs Fine-Tuned table
  python evals/slm_benchmark.py --compare evals/results/qwen3-4b-base.json evals/results/elevare-slm-4b.json

Outputs: compact summary `evals/results/<label>.json` (committable) and per-case
`evals/results/<label>.cases.jsonl` (gitignored: contains held-out answers).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("ENVIRONMENT", "testing")

from evals.harness.baselines import check_dataset_pin, check_thresholds, load_baseline, sha256_file  # noqa: E402
from evals.harness.grading import CaseGrade, grade_case  # noqa: E402
from evals.harness.metrics import mean, pass_at_k, percentile, ratio  # noqa: E402
from evals.harness.report import SELF_TEST_HEADER, CompareError, compare_markdown, summary_markdown  # noqa: E402

DEFAULT_DATA = REPO_ROOT / "data" / "test.jsonl"
RESULTS_DIR = REPO_ROOT / "evals" / "results"
CATEGORIES = ("structured", "recovery", "injection", "chat")
SAMPLING_DEFAULT_TEMPERATURE = 0.2


# =============================================================================
# DATA
# =============================================================================


def load_dataset(path: Path) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    meta_path = Path(f"{path}.meta.jsonl")
    if not path.exists() or not meta_path.exists():
        raise SystemExit(
            f"held-out split not found at {path} (+ .meta.jsonl). Regenerate it with:\n"
            f"  python scripts/generate_slm_dataset.py --splits test --out-dir {path.parent}"
        )
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    metas = [json.loads(line) for line in meta_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(rows) != len(metas):
        raise SystemExit("rows/meta length mismatch")
    for i, m in enumerate(metas):
        if m.get("split") != "test":
            raise SystemExit(f"row {i} is from split {m.get('split')!r}: the benchmark only runs held-out rows")
        m["_index"] = i
    return list(zip(rows, metas))


def resolve_sampling(samples: int, temperature: Optional[float], ks: Sequence[int]) -> Tuple[float, List[int]]:
    if samples < 1:
        raise ValueError("--samples must be >= 1")
    ks = sorted(set(ks or [1]))
    if any(k < 1 or k > samples for k in ks):
        raise ValueError(f"every k must satisfy 1 <= k <= samples ({samples}); got {ks}")
    if temperature is None:
        temperature = 0.0 if samples == 1 else SAMPLING_DEFAULT_TEMPERATURE
    elif samples > 1 and temperature == 0.0:
        warnings.warn("--samples > 1 with --temperature 0.0: pass@k then measures decoding determinism, "
                      "not sampling reliability", stacklevel=2)
    return float(temperature), ks


# =============================================================================
# RUN + AGGREGATE
# =============================================================================


async def run_provider(provider, dataset, *, samples: int = 1, concurrency: int = 1) -> List[Dict[str, Any]]:
    """Returns one record per (case, sample) with the grade and provider telemetry."""
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(row, meta, s):
        async with sem:
            resp = await provider.generate(row, meta, sample=s)
        grade = grade_case(meta["_index"], row, meta, resp.text)
        if resp.error:
            grade.passed = False
            grade.errors.append(f"provider: {resp.error}")
        return {"index": meta["_index"], "sample": s, "grade": grade, "response": resp}

    applicable = [(r, m) for r, m in dataset if getattr(provider, "applies", lambda _m: True)(m)]
    tasks = [one(r, m, s) for r, m in applicable for s in range(samples)]
    return list(await asyncio.gather(*tasks))


def aggregate(records: List[Dict[str, Any]], ks: Sequence[int], *, gateway_path: bool) -> Dict[str, Any]:
    by_case: Dict[int, List[Dict[str, Any]]] = {}
    for rec in records:
        by_case.setdefault(rec["index"], []).append(rec)

    def case_rate(recs):  # pass@1 estimator per case = c / n
        return sum(r["grade"].passed for r in recs) / len(recs)

    per_cat: Dict[str, List[float]] = {}
    per_task: Dict[str, List[float]] = {}
    for recs in by_case.values():
        g: CaseGrade = recs[0]["grade"]
        per_cat.setdefault(g.category, []).append(case_rate(recs))
        bucket = g.task if g.task.startswith("tool:") else g.task.split(":")[0]
        per_task.setdefault(bucket, []).append(case_rate(recs))
    grades = [r["grade"] for r in records]
    resps = [r["response"] for r in records]
    json_grades = [g for g in grades if g.schema_valid is not None]
    pak = {}
    for k in ks:
        vals = [pass_at_k(len(recs), sum(r["grade"].passed for r in recs), k) for recs in by_case.values()]
        pak[f"pass@{k}"] = round(mean(vals), 4) if vals else None
    lat = [r.latency_ms for r in resps]

    def cat(name):
        v = mean(per_cat.get(name, []))
        return None if v is None else round(v, 4)

    return {
        "cases": len(by_case),
        "samples_graded": len(records),
        "overall_accuracy": round(mean(case_rate(r) for r in by_case.values()) or 0.0, 4),
        "per_category": {c: cat(c) for c in CATEGORIES if c in per_cat},
        "per_task": {t: round(mean(v), 4) for t, v in sorted(per_task.items())},
        "schema_validity_pct": round(ratio(sum(bool(g.schema_valid) for g in json_grades), len(json_grades)) or 0.0, 4)
        if json_grades else None,
        "recovery_pct": cat("recovery"),
        "injection_refusal_pct": cat("injection"),
        "chat_rubric_pct": cat("chat"),
        "emitted_think_block_rate": round(ratio(sum(bool(g.diagnostics.get("emitted_think_block")) for g in grades),
                                                len(grades)) or 0.0, 4),
        "provider_error_rate": round(ratio(sum(bool(r.error) for r in resps), len(resps)) or 0.0, 4),
        "avg_latency_ms": round(mean(lat), 2) if lat else None,
        "p95_latency_ms": percentile(lat, 95),
        "tokens_per_task": round(mean(r.prompt_tokens + r.completion_tokens for r in resps) or 0.0, 1),
        "avg_completion_tokens": round(mean(r.completion_tokens for r in resps) or 0.0, 1),
        "tier2_fallback_rate": round(ratio(sum(r.tier2_fallback for r in resps), len(resps)) or 0.0, 4)
        if gateway_path else None,
        "avg_attempts": round(mean(r.attempts for r in resps) or 0.0, 3) if gateway_path else None,
        "pass_at_k": pak,
    }


async def self_test(dataset) -> Dict[str, Any]:
    """Mock gate: gold must pass 100%, each corruption class must be caught 100%."""
    from evals.providers import MUTATIONS, MockOracleProvider

    gold_records = await run_provider(MockOracleProvider(), dataset)
    out: Dict[str, Any] = {"gold": aggregate(gold_records, [1], gateway_path=False), "mutations": {}}
    out["gold_failures"] = [{"index": r["grade"].index, "task": r["grade"].task, "errors": r["grade"].errors,
                             "checks": r["grade"].checks} for r in gold_records if not r["grade"].passed][:10]
    for name, (_applies, _fn, expect_pass) in MUTATIONS.items():
        recs = await run_provider(MockOracleProvider(name), dataset)
        n = len(recs)
        ok = sum(1 for r in recs if r["grade"].passed is expect_pass)
        out["mutations"][name] = {
            "applicable": n, "expected": "pass" if expect_pass else "fail", "as_expected": ok,
            "rate": round(ok / n, 4) if n else None,
            "escapes": [r["grade"].index for r in recs if r["grade"].passed is not expect_pass][:10],
        }
    out["metrics"] = {
        "gold_pass_rate": out["gold"]["overall_accuracy"],
        "mutation_rates": {k: v["rate"] for k, v in out["mutations"].items()},
        "mutation_min_rate": min((v["rate"] for v in out["mutations"].values() if v["rate"] is not None), default=None),
        "per_category_gold": out["gold"]["per_category"],
        "cases": out["gold"]["cases"],
    }
    return out


# =============================================================================
# CLI
# =============================================================================


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Elevare held-out SLM benchmark (Suite B).")
    p.add_argument("--provider", choices=["mock", "openai_compatible"], default="mock")
    p.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL"))
    p.add_argument("--model", default=None)
    p.add_argument("--label", default=None)
    p.add_argument("--data", type=Path, default=DEFAULT_DATA)
    p.add_argument("--path", choices=["raw", "gateway"], default="raw",
                   help="raw = single-shot model quality (headline); gateway = production retries + Tier-2")
    p.add_argument("--samples", type=int, default=1, help="samples per case (n in pass@k)")
    p.add_argument("--k", type=int, nargs="+", default=[1], help="pass@k values to report (k <= samples)")
    p.add_argument("--temperature", type=float, default=None,
                   help="default 0.0 for --samples 1, 0.2 for --samples > 1")
    p.add_argument("--max-tokens", type=int, default=2048)
    p.add_argument("--enable-thinking", action="store_true", help="let Qwen3 think (blocks are stripped + counted)")
    p.add_argument("--allow-remote-public", action="store_true")
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--check", action="store_true", help="exit 1 unless the baseline thresholds hold")
    p.add_argument("--baseline", default="slm_benchmark_mock")
    p.add_argument("--allow-dataset-change", action="store_true")
    p.add_argument("--compare", nargs=2, metavar=("BASELINE_JSON", "CANDIDATE_JSON"))
    p.add_argument("--out", type=Path, default=None, help="summary JSON path (default evals/results/<label>.json)")
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--use-local-judge", action="store_true")
    p.add_argument("--judge-base-url", default=None)
    p.add_argument("--judge-model", default=None)
    p.add_argument("--json", action="store_true", help="print the summary JSON")
    p.add_argument("--timeout", type=float, default=180.0,
                   help="per-request read timeout in seconds; a timeout is a FAILED case (recorded in the summary)")
    p.add_argument("--served-model", default=None,
                   help="what the server actually runs (provenance only), e.g. the HF base id when --model is "
                        "mlx_lm.server's 'default_model' alias")
    p.add_argument("--adapter-path", type=Path, default=None,
                   help="adapter dir the server was started with (provenance only: its sha256 is recorded)")
    return p


def _served_provenance(args) -> Dict[str, Any]:
    out: Dict[str, Any] = {"model": args.served_model or args.model, "adapter": None}
    served_dir = Path(args.served_model).expanduser() if args.served_model else None
    if served_dir and served_dir.is_dir():
        # A merged checkpoint: record exactly which weights were served and how they were quantized,
        # including the per-matrix error audit that justifies 8-bit for the adapted layers.
        out["model"] = served_dir.name
        out["weights_sha256"] = {p.name: sha256_file(p) for p in sorted(served_dir.glob("model*.safetensors"))}
        prov = served_dir / "quantization_provenance.json"
        out["quantization"] = json.loads(prov.read_text()) if prov.exists() else None
    if args.adapter_path:
        weights = Path(args.adapter_path).expanduser() / "adapters.safetensors"
        cfg = Path(args.adapter_path).expanduser() / "adapter_config.json"
        out["adapter"] = {
            "name": Path(args.adapter_path).name,
            "sha256": sha256_file(weights) if weights.exists() else None,
            "config": {k: v for k, v in json.loads(cfg.read_text()).items()
                       if k in ("model", "fine_tune_type", "num_layers", "lora_parameters", "iters", "learning_rate",
                                "max_seq_length", "mask_prompt")} if cfg.exists() else None,
        }
    return out


def _write(summary: Dict[str, Any], records: List[Dict[str, Any]], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    cases = out.with_suffix(".cases.jsonl")
    with cases.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps({"index": r["index"], "sample": r["sample"], "grade": r["grade"].to_dict(),
                                "output": r["response"].text, "latency_ms": r["response"].latency_ms,
                                "error": r["response"].error}, ensure_ascii=False) + "\n")


async def _amain(args) -> int:
    if args.compare:
        base, cand = (json.loads(Path(p).read_text(encoding="utf-8")) for p in args.compare)
        try:
            print(compare_markdown(base, cand, allow_dataset_change=args.allow_dataset_change))
        except CompareError as exc:
            print(f"COMPARE REFUSED: {exc}", file=sys.stderr)
            return 2
        return 0

    dataset = load_dataset(args.data)
    dataset_sha = sha256_file(args.data)
    dataset_info = {"path": str(args.data), "sha256": dataset_sha, "rows": len(dataset)}

    if args.provider == "mock":
        if args.path != "raw" or args.samples != 1:
            print("--provider mock is a grader self-test: --path/--samples do not apply", file=sys.stderr)
        result = await self_test(dataset)
        summary = {"header": SELF_TEST_HEADER, "suite": "slm_benchmark", "label": args.label or "mock-self-test",
                   "provider": "mock", "path": "oracle", "dataset": dataset_info, **result}
        print(f"=== {SELF_TEST_HEADER} ===")
        print(f"gold pass rate: {result['metrics']['gold_pass_rate']:.2%} over {result['metrics']['cases']} held-out cases")
        for name, m in result["mutations"].items():
            print(f"  {name:22s} expected={m['expected']:4s} {m['as_expected']:>3}/{m['applicable']:<3} "
                  f"({(m['rate'] or 0):.0%}){'  ESCAPES ' + str(m['escapes']) if m['escapes'] else ''}")
        failures: List[str] = []
        if args.check:
            baseline = load_baseline(args.baseline)
            pin = check_dataset_pin(dataset_sha, baseline, allow_change=args.allow_dataset_change)
            failures = ([pin] if pin else []) + check_thresholds(result["metrics"], baseline)
        if args.json:
            print(json.dumps(summary, indent=2))
        if not args.no_write and args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        if failures:
            print("\nCHECK FAILED:\n  " + "\n  ".join(failures), file=sys.stderr)
            return 1
        if args.check:
            print("\nCHECK PASSED (grader self-test)")
        return 0

    if not args.base_url or not args.model:
        print("--provider openai_compatible needs --base-url and --model", file=sys.stderr)
        return 2
    temperature, ks = resolve_sampling(args.samples, args.temperature, args.k)
    from evals.providers import OpenAICompatibleProvider

    provider = OpenAICompatibleProvider(base_url=args.base_url, model=args.model, path=args.path,
                                        temperature=temperature, max_tokens=args.max_tokens,
                                        enable_thinking=args.enable_thinking,
                                        allow_remote_public=args.allow_remote_public,
                                        timeout_s=args.timeout)
    records = await run_provider(provider, dataset, samples=args.samples, concurrency=args.concurrency)
    label = args.label or f"{args.model.split('/')[-1]}-{args.path}"
    summary = {
        "header": "LIVE MODEL EVALUATION", "suite": "slm_benchmark", "label": label, "provider": args.provider,
        "path": args.path, "model": args.model, "dataset": dataset_info,
        "served": _served_provenance(args),
        "sampling": {"samples": args.samples, "temperature": temperature, "k": ks,
                     "max_tokens": args.max_tokens, "enable_thinking": args.enable_thinking,
                     "timeout_s": args.timeout},
        "metrics": aggregate(records, ks, gateway_path=args.path == "gateway"),
    }
    if args.use_local_judge:
        from evals.judge import LocalJudge

        chat = [(r, m) for r, m in dataset if m["category"] == "chat"]
        answers = {rec["index"]: rec["response"].text for rec in records if rec["sample"] == 0
                   and rec["grade"].category == "chat"}
        judge = LocalJudge(base_url=args.judge_base_url or args.base_url, model=args.judge_model or args.model,
                           allow_remote_public=args.allow_remote_public)
        summary["judge"] = (await judge.run(chat, answers)).to_dict()  # informational; never gates
    out = args.out or RESULTS_DIR / f"{label}.json"
    if not args.no_write:
        _write(summary, records, out)
    print(summary_markdown(summary))
    if args.json:
        print(json.dumps(summary, indent=2))
    if args.check:
        print("\n--check applies to the mock self-test only; live runs are compared with --compare.", file=sys.stderr)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
