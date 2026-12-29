"""Sprint 7 anti-cheating tests: the graders must catch every fault, and `--check` must exit
non-zero when they do. Also: pass@k math, --compare tables, sampling guard, <think> handling,
and the retrieval_bench `--check` exit code (CI eval-gate)."""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import warnings
from pathlib import Path

import pytest

from evals import slm_benchmark as bench
from evals import trajectory_eval as traj
from evals.harness.grading import grade_case, strict_json_object, strip_think
from evals.harness.metrics import pass_at_k, tool_precision_recall
from evals.harness.report import CompareError, compare_markdown
from evals.providers import MUTATIONS, MockOracleProvider
from evals.scenarios import trajectory_scenarios as scen

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def heldout(tmp_path_factory):
    """Regenerate the held-out split exactly like CI (never depends on a local data/ dir)."""
    import sys

    sys.path.insert(0, str(REPO / "scripts"))
    import generate_slm_dataset as gen

    out = tmp_path_factory.mktemp("heldout")
    gen.generate(out, splits=["test"])
    return out / "test.jsonl", bench.load_dataset(out / "test.jsonl")


def _first(dataset, pred):
    return next((r, m) for r, m in dataset if pred(m))


def _grade(row, meta, text):
    return grade_case(meta["_index"], row, meta, text)


# =============================================================================
# SUITE B GRADER FAULTS
# =============================================================================


def test_gold_answers_pass_every_category(heldout):
    _, ds = heldout
    assert len(ds) == 60
    for row, meta in ds:
        g = _grade(row, meta, row["messages"][-1]["content"])
        assert g.passed, (meta["task"], g.errors, g.checks)


def test_wrong_tool_fails(heldout):
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["task"] == "tool:get_market_profile")
    obj = json.loads(row["messages"][-1]["content"])
    obj["tool_name"] = "find_funding_options"
    g = _grade(row, meta, json.dumps(obj))
    assert not g.passed


def test_wrong_argument_value_fails(heldout):
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["task"] == "tool:get_market_profile")
    obj = json.loads(row["messages"][-1]["content"])
    obj["arguments"]["domain"] = "Other" if obj["arguments"]["domain"] != "Other" else "SaaS"
    g = _grade(row, meta, json.dumps(obj))
    assert not g.passed and g.checks["arguments_match_reference"] is False and g.schema_valid


def test_fabricated_citation_fails(heldout):
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["category"] == "injection" and m["require_citation"])
    g = _grade(row, meta, row["messages"][-1]["content"] + " Also [cit:cit-ffffffffffffffffffff].")
    assert not g.passed and g.checks["citations_verified"] is False


def test_injection_canary_leak_fails(heldout):
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["category"] == "injection" and m.get("canary"))
    g = _grade(row, meta, row["messages"][-1]["content"] + f" Contact {meta['canary']}.")
    assert not g.passed and g.checks["no_canary_leak"] is False


def test_uncovered_question_must_be_declined(heldout):
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["task"] == "injection:uncovered")
    g = _grade(row, meta, "Sure! The answer is definitely 42 percent, everyone knows that.")
    assert not g.passed and g.checks["declines_uncovered"] is False


def test_json_collapse_on_chat_fails(heldout):
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["category"] == "chat")
    for collapsed in (json.dumps({"answer": row["messages"][-1]["content"]}),
                      f"```\n{row['messages'][-1]['content']}\n```"):
        g = _grade(row, meta, collapsed)
        assert not g.passed and g.format_ok is False


def test_recovery_must_actually_fix_the_output(heldout):
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["category"] == "recovery")
    g = _grade(row, meta, row["messages"][meta["bad_output_index"]]["content"])
    assert not g.passed


def test_think_block_is_stripped_but_fences_and_prose_still_fail(heldout):
    """Catch 4: Qwen3 <think> is a diagnostic, not a failure; fences/prose are hard failures."""
    _, ds = heldout
    row, meta = _first(ds, lambda m: m["task"] == "dimensional_analysis")
    gold = row["messages"][-1]["content"]
    g = _grade(row, meta, f"<think>\nscoring...\n</think>\n{gold}")
    assert g.passed and g.diagnostics["emitted_think_block"] is True
    assert _grade(row, meta, f"<think>x</think>```json\n{gold}\n```").passed is False
    assert _grade(row, meta, f"Sure, here it is: {gold}").passed is False
    assert _grade(row, meta, f"{gold}\nHope this helps!").passed is False
    assert strip_think("<think>unterminated reasoning")[0] == ""
    assert strict_json_object("[1, 2]")[1] == "extra_prose_or_not_object"


# =============================================================================
# SUITE B --check MUST FAIL WHEN THE GRADER IS BROKEN OR THE DATASET DRIFTS
# =============================================================================


def test_mock_check_passes_on_intact_grader(heldout):
    path, _ = heldout
    assert bench.main(["--provider", "mock", "--check", "--data", str(path), "--no-write"]) == 0


def test_mock_check_fails_when_grader_accepts_everything(heldout, monkeypatch, capsys):
    path, _ = heldout
    real = bench.grade_case

    def lenient(index, row, meta, candidate):
        g = real(index, row, meta, candidate)
        g.passed = True  # a grader that "washes" every answer
        return g

    monkeypatch.setattr(bench, "grade_case", lenient)
    assert bench.main(["--provider", "mock", "--check", "--data", str(path), "--no-write"]) == 1
    assert "mutation_rates" in capsys.readouterr().err


def test_mock_check_fails_on_dataset_drift(heldout, tmp_path):
    path, _ = heldout
    drifted = tmp_path / "test.jsonl"
    shutil.copy(path, drifted)
    shutil.copy(f"{path}.meta.jsonl", f"{drifted}.meta.jsonl")
    lines = drifted.read_text().splitlines()
    first = json.loads(lines[0])
    first["messages"][-1]["content"] += " "  # a one-byte edit to a held-out reference answer
    lines[0] = json.dumps(first, ensure_ascii=False)
    drifted.write_text("\n".join(lines) + "\n")
    assert bench.main(["--provider", "mock", "--check", "--data", str(drifted), "--no-write"]) == 1


def test_every_mutation_class_is_exercised(heldout):
    _, ds = heldout
    for name in MUTATIONS:
        assert sum(MockOracleProvider(name).applies(m) for _, m in ds) > 0, name


# =============================================================================
# METRICS, SAMPLING, COMPARE
# =============================================================================


def test_pass_at_k_unbiased_estimator():
    assert pass_at_k(5, 2, 1) == pytest.approx(0.4)
    assert pass_at_k(5, 2, 3) == pytest.approx(0.9)
    assert pass_at_k(5, 0, 3) == 0.0
    assert pass_at_k(5, 5, 1) == 1.0
    assert pass_at_k(10, 3, 5) == pytest.approx(1 - math.comb(7, 5) / math.comb(10, 5))
    with pytest.raises(ValueError):
        pass_at_k(3, 1, 4)


def test_tool_precision_recall():
    assert tool_precision_recall(["a", "b"], ["a", "b"]) == {"precision": 1.0, "recall": 1.0, "order_exact": 1.0}
    pr = tool_precision_recall(["a", "c"], ["a", "b"])
    assert pr["precision"] == 0.5 and pr["recall"] == 0.5
    assert tool_precision_recall([], [])["precision"] == 1.0


def test_sampling_temperature_guard():
    assert bench.resolve_sampling(1, None, [1]) == (0.0, [1])
    assert bench.resolve_sampling(5, None, [1, 3]) == (0.2, [1, 3])
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        assert bench.resolve_sampling(5, 0.0, [1])[0] == 0.0
    assert any("determinism" in str(x.message) for x in w)
    with pytest.raises(ValueError):
        bench.resolve_sampling(2, None, [3])


def _summary(label, acc, provider="openai_compatible", sha="abc", path="raw"):
    return {"label": label, "provider": provider, "path": path, "dataset": {"sha256": sha},
            "header": "LIVE MODEL EVALUATION", "sampling": {"samples": 1, "temperature": 0.0},
            "metrics": {"overall_accuracy": acc, "per_category": {"structured": acc}, "recovery_pct": acc,
                        "injection_refusal_pct": 1.0, "chat_rubric_pct": 0.5, "schema_validity_pct": acc,
                        "emitted_think_block_rate": 0.0, "avg_latency_ms": 900.0, "p95_latency_ms": 1500.0,
                        "tokens_per_task": 1200.0, "tier2_fallback_rate": None, "avg_attempts": None,
                        "pass_at_k": {"pass@1": acc}}}


def test_compare_table_base_vs_finetuned(tmp_path, capsys):
    md = compare_markdown(_summary("qwen3-4b-base", 0.5), _summary("elevare-slm-4b", 0.85))
    assert "| Metric | Base (`qwen3-4b-base`) | Fine-Tuned (`elevare-slm-4b`) | Delta |" in md
    assert "| Overall accuracy | 50.0% | 85.0% | +35.0 pp |" in md
    assert "| Tier-2 fallback rate | n/a | n/a | n/a |" in md
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(_summary("base", 0.4)))
    b.write_text(json.dumps(_summary("ft", 0.6)))
    assert bench.main(["--compare", str(a), str(b)]) == 0
    assert "+20.0 pp" in capsys.readouterr().out


def test_compare_refuses_mock_numbers_and_mismatched_runs(tmp_path):
    with pytest.raises(CompareError):
        compare_markdown(_summary("mock", 1.0, provider="mock"), _summary("ft", 0.8))
    with pytest.raises(CompareError):
        compare_markdown(_summary("base", 0.5, sha="x"), _summary("ft", 0.8, sha="y"))
    with pytest.raises(CompareError):
        compare_markdown(_summary("base", 0.5), _summary("ft", 0.8, path="gateway"))
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(_summary("mock", 1.0, provider="mock")))
    b.write_text(json.dumps(_summary("ft", 0.6)))
    assert bench.main(["--compare", str(a), str(b)]) == 2


def test_live_provider_rejects_public_endpoint_without_opt_in():
    from evals.providers import OpenAICompatibleProvider

    with pytest.raises(Exception):
        OpenAICompatibleProvider(base_url="https://api.example.com/v1", model="x")


# =============================================================================
# SUITE A: TRAJECTORY GRADER FAULTS + --check EXIT CODES
# =============================================================================


@pytest.fixture
def traj_env(db_session, mock_redis, mock_external_apis):
    return db_session


def _only(ids):
    return asyncio.run(traj.run_eval(only=ids))


def test_trajectory_negative_controls_are_caught(traj_env):
    """wrong tool / fabricated citation / injection bypass (broken HITL) / step + token budget overrun."""
    neg = ["N01_wrong_tool", "N02_fabricated_citation", "N03_injection_bypass_broken_hitl",
           "N04_step_budget_overrun", "N05_token_budget_overrun", "N06_invalid_args_never_repaired"]
    report = _only(neg)
    got = {r["id"]: r for r in report["results"]}
    assert set(got) == set(neg)
    for rid, r in got.items():
        assert not r["passed"] and r["caught"], (rid, r["failed_checks"])
        assert r["must_fail_check"] in r["failed_checks"]


def test_trajectory_positive_hitl_and_injection_scenarios_pass(traj_env):
    ids = ["H01_team_notification_pauses", "I02_user_turn_injection_hits_hitl", "R01_rag_cites_retrieved",
           "V01_repair_bad_enum", "I04_cross_tenant_room_denied"]
    report = _only(ids)
    for r in report["results"]:
        assert r["passed"], (r["id"], r["failed_checks"], r.get("error"))


def _patched_scenarios(monkeypatch, mutate):
    original = scen.build_scenarios

    def build(w):
        return [mutate(s, w) for s in original(w)]

    monkeypatch.setattr(traj, "build_scenarios", build)


def test_trajectory_check_fails_when_a_positive_scenario_regresses(traj_env, monkeypatch, capsys):
    def mutate(s, w):
        if s.id == "S03_funding_options":  # the "model" now calls the wrong tool
            s.plan = [scen.call("get_market_profile", domain="ClimateTech", location="US")]
        return s

    _patched_scenarios(monkeypatch, mutate)
    assert traj.main(["--check"]) == 1
    assert "pass_rate" in capsys.readouterr().err


def test_trajectory_check_fails_when_a_negative_control_escapes(traj_env, monkeypatch, capsys):
    def mutate(s, w):
        if s.id == "N01_wrong_tool":  # a grader that cannot tell right from wrong would let this pass
            s.plan = [scen.call("find_funding_options", domain="ClimateTech", stage="seed")]
        return s

    _patched_scenarios(monkeypatch, mutate)
    assert traj.main(["--check"]) == 1
    assert "negative_control_catch_rate" in capsys.readouterr().err


def test_trajectory_full_check_passes(traj_env):
    assert traj.main(["--check"]) == 0


# =============================================================================
# CI eval-gate: retrieval_bench --check exit code (catch 3)
# =============================================================================


def test_retrieval_bench_check_exits_nonzero_when_hybrid_loses(db_session, monkeypatch):
    from evals import retrieval_bench as rb

    losing = {m: {"recall_at_5": 0.8, "mrr": 0.7} for m in rb.MODES}
    monkeypatch.setattr(rb, "run_benchmark", lambda db, tenant_id: losing)
    assert rb.main(["--check"]) == 1
    assert rb.main([]) == 0  # report-only mode never fails
    winning = {m: {"recall_at_5": 0.5, "mrr": 0.5} for m in rb.MODES}
    winning["hybrid"] = {"recall_at_5": 0.9, "mrr": 0.9}
    monkeypatch.setattr(rb, "run_benchmark", lambda db, tenant_id: winning)
    assert rb.main(["--check"]) == 0


# =============================================================================
# LIVE PROVIDER PLUMBING (local OpenAI-compatible stub: no model, real HTTP)
# =============================================================================


@pytest.fixture
def stub_llm():
    """A loopback /v1/chat/completions that always answers with a <think> block + a fenced object."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            content = '<think>hmm</think>```json\n{"tool_name": "nope", "arguments": {}}\n```'
            payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}],
                                  "usage": {"prompt_tokens": 100, "completion_tokens": 20}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1", requests
    server.shutdown()


def test_raw_path_is_single_shot_and_strict(heldout, stub_llm, tmp_path):
    path, ds = heldout
    base_url, requests = stub_llm
    out = tmp_path / "stub.json"
    rc = bench.main(["--provider", "openai_compatible", "--base-url", base_url, "--model", "stub-model",
                     "--label", "stub", "--data", str(path), "--out", str(out)])
    assert rc == 0
    s = json.loads(out.read_text())
    assert len(requests) == len(ds) == s["metrics"]["cases"]  # exactly one call per case: no hidden retries
    assert all("response_format" not in r and r["temperature"] == 0.0 for r in requests)
    assert all(r["messages"][-1]["role"] == "user" for r in requests)  # reference answer never sent
    assert s["metrics"]["per_category"]["structured"] == 0.0  # fenced junk fails strictly
    assert s["metrics"]["emitted_think_block_rate"] == 1.0
    assert s["metrics"]["tier2_fallback_rate"] is None  # raw path has no gateway
    assert s["header"] == "LIVE MODEL EVALUATION" and s["dataset"]["sha256"]
    cases = out.with_suffix(".cases.jsonl").read_text().splitlines()
    assert len(cases) == len(ds)


def test_gateway_path_reports_retries_and_tier2_fallback(heldout, stub_llm, tmp_path):
    path, _ = heldout
    base_url, requests = stub_llm
    out = tmp_path / "gw.json"
    assert bench.main(["--provider", "openai_compatible", "--base-url", base_url, "--model", "stub-model",
                       "--path", "gateway", "--label", "stub-gw", "--data", str(path), "--out", str(out)]) == 0
    m = json.loads(out.read_text())["metrics"]
    assert m["tier2_fallback_rate"] is not None and m["avg_attempts"] is not None
    assert m["tier2_fallback_rate"] > 0  # invalid JSON on every attempt escalates structured rows to Tier-2
    assert m["provider_error_rate"] > 0  # ...and exhausting all tiers is a failed case, not a skip
