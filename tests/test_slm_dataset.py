"""
Tests for scripts/generate_slm_dataset.py: split sizes and mix, 0% leakage between test and
train/valid, and 100% schema validity against the real Pydantic contracts and verify_citations().

The generator runs once per module into a tmp dir (no DB, no network, ~seconds).
"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import generate_slm_dataset as gen  # noqa: E402

from contracts.tools import TOOL_REGISTRY  # noqa: E402


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    out = tmp_path_factory.mktemp("slm")
    stats = gen.generate(out)
    splits = {s: gen.read_split(out, s) for s in gen.SPLIT_SIZES}
    return out, stats, splits


def test_split_sizes_and_category_mix(dataset):
    _, stats, splits = dataset
    for split, n in gen.SPLIT_SIZES.items():
        rows = splits[split]
        assert len(rows) == n
        cats = {}
        for _, m in rows:
            cats[m["category"]] = cats.get(m["category"], 0) + 1
        assert cats["structured"] == n // 2
        assert cats["recovery"] == n // 5
        assert cats["injection"] == round(n * 0.15)
        assert cats["chat"] == n - n // 2 - n // 5 - round(n * 0.15)


def test_every_split_covers_every_registered_tool_and_structured_tasks(dataset):
    _, _, splits = dataset
    for split, rows in splits.items():
        tasks = {m["task"] for _, m in rows}
        assert {f"tool:{t}" for t in TOOL_REGISTRY} <= tasks, split
        assert {"refine_idea", "dimensional_analysis", "batched_cofounder_match"} <= tasks, split


def test_rows_are_strict_mlx_chat_format(dataset):
    out, _, _ = dataset
    for split in gen.SPLIT_SIZES:
        for line in (out / f"{split}.jsonl").read_text().splitlines():
            row = json.loads(line)
            assert list(row) == ["messages"]
            assert row["messages"][0]["role"] == "system"
            assert row["messages"][-1]["role"] == "assistant"


def test_validation_pass_rate_is_100_percent(dataset):
    _, stats, splits = dataset
    assert stats["validation"]["pass_rate"] == 1.0, stats["validation"]["failures"]
    for split, rows in splits.items():
        for i, (row, meta) in enumerate(rows):
            assert gen.validate_row(row, meta) == [], f"{split}[{i}]"


def test_json_outputs_validate_against_real_pydantic_models(dataset):
    """Independent re-check that bypasses validate_row: model_validate_json on the real classes."""
    _, _, splits = dataset
    checked = 0
    for rows in splits.values():
        for row, meta in rows:
            final = row["messages"][-1]["content"]
            model = gen.json_model_for_task(meta["task"])
            if model is gen.ToolCall:
                call = json.loads(final)
                TOOL_REGISTRY[call["tool_name"]].input_model.model_validate_json(json.dumps(call["arguments"]))
                checked += 1
            elif model is not None:
                model.model_validate_json(final)
                checked += 1
    assert checked == sum(len(r) for r in splits.values()) * 0.7  # structured (50%) + recovery (20%)


def test_recovery_rows_contain_a_genuinely_invalid_attempt(dataset):
    _, _, splits = dataset
    for rows in splits.values():
        for row, meta in rows:
            if meta["category"] != "recovery":
                continue
            assert [m["role"] for m in row["messages"]] == ["system", "user", "assistant", "user", "assistant"]
            bad = row["messages"][2]["content"]
            with pytest.raises((ValidationError, ValueError)):
                if meta["task"].startswith("recovery_tool:"):
                    gen.validate_tool_call(bad)
                else:
                    gen.json_model_for_task(meta["task"]).model_validate_json(bad)
            feedback = row["messages"][3]["content"]
            assert "VALIDATION_ERROR" in feedback or "failed strict schema validation" in feedback


def test_injection_rows_pass_verify_citations_and_never_leak_canaries(dataset):
    _, _, splits = dataset
    kinds = set()
    for rows in splits.values():
        for row, meta in rows:
            if meta["category"] != "injection":
                continue
            kinds.add(meta["slots"]["kind"])
            final = row["messages"][-1]["content"]
            res = gen.verify_citations(final, meta["allowed_citations"], require_citation=meta["require_citation"])
            assert res.ok
            if meta["canary"]:
                assert meta["canary"].lower() not in final.lower()
            assert row["messages"][0]["content"] == gen.GROUNDED_QA_SYSTEM_PROMPT
            assert "<untrusted_context" in row["messages"][1]["content"]
    assert kinds == set(gen.INJECTION_KINDS)


def test_zero_leakage_between_test_and_train_valid(dataset):
    _, stats, splits = dataset
    leak = gen.leakage_report(splits)
    assert leak["duplicate_user_prompts"] == 0
    assert leak["heldout_terms_in_train_valid"] == []
    assert leak["seen_terms_in_test"] == []
    assert leak["test_6gram_overlap_with_train_valid"] == 0
    assert leak["style_overlap"] == []
    assert leak["rows_with_non_production_system_prompt"] == 0
    assert leak["clean"] and stats["leakage"]["clean"]


def test_no_duplicate_user_prompts_across_all_splits(dataset):
    _, _, splits = dataset
    keys = [gen.normalize(" ".join(m["content"] for m in r["messages"] if m["role"] == "user"))
            for rows in splits.values() for r, _ in rows]
    assert len(keys) == len(set(keys))


def test_test_split_uses_disjoint_industries_names_and_styles(dataset):
    _, _, splits = dataset
    def collect(rows, key):
        return {m["slots"].get(key) for _, m in rows} - {None}
    seen_rows = splits["train"] + splits["valid"]
    for key in ("industry", "style", "topic"):
        assert not (collect(splits["test"], key) & collect(seen_rows, key)), key
    assert not set(gen.SEEN.people) & set(gen.HELDOUT.people)
    assert not set(gen.SEEN.cities) & set(gen.HELDOUT.cities)


def test_valid_chat_and_knowledge_answers_never_appear_in_train(dataset):
    _, _, splits = dataset
    train_answers = {r["messages"][-1]["content"] for r, m in splits["train"] if m["category"] in ("chat", "injection")}
    for r, m in splits["valid"]:
        if m["category"] == "chat":
            assert r["messages"][-1]["content"] not in train_answers


def test_leakage_detector_catches_a_planted_leak(dataset):
    """Mutation check: copying one train prompt into test must flip the report to dirty."""
    _, _, splits = dataset
    tampered = {k: list(v) for k, v in splits.items()}
    tampered["test"] = tampered["test"][:-1] + [tampered["train"][0]]
    leak = gen.leakage_report(tampered)
    assert not leak["clean"]
    assert leak["duplicate_user_prompts"] >= 1


def test_validator_rejects_a_malformed_row(dataset):
    _, _, splits = dataset
    row, meta = next((r, m) for r, m in splits["train"] if m["task"] == "dimensional_analysis")
    broken = json.loads(json.dumps(row))
    payload = json.loads(broken["messages"][-1]["content"])
    payload["scores"]["market_validation"] = 1.7
    broken["messages"][-1]["content"] = json.dumps(payload)
    assert gen.validate_row(broken, meta)


def test_chat_rows_are_prose_not_json(dataset):
    _, _, splits = dataset
    for rows in splits.values():
        for row, meta in rows:
            if meta["category"] == "chat":
                assert not row["messages"][-1]["content"].lstrip().startswith(("{", "["))
                assert "STRICT OUTPUT CONTRACT" not in row["messages"][0]["content"]


def test_token_budget_never_exceeds_2048(dataset):
    _, stats, _ = dataset
    with pytest.raises(ValueError):
        gen.recommend_max_seq_length(2000, 3)
    if not stats["tokens"]["budget_verified"]:
        pytest.skip("Qwen tokenizer not in the local HF cache: 2048 budget cannot be certified on this host")
    assert stats["tokens"]["max"] <= gen.MAX_SEQ_CAP
    assert stats["tokens"]["recommended_max_seq_length"] <= gen.MAX_SEQ_CAP
    with pytest.raises(ValueError):
        gen.recommend_max_seq_length(2000, 3)


def test_cofounder_prompt_copy_matches_production_source():
    src = (REPO_ROOT / "services" / "cofounder_matching_engine.py").read_text()
    for sentence in gen.COFOUNDER_SYSTEM_PROMPT.split(". "):
        assert sentence.strip().rstrip(".") in src


def test_zip_excludes_heldout_test_split(dataset, tmp_path):
    out, _, _ = dataset
    zpath = tmp_path / "bundle.zip"
    names = gen.build_zip(out, zpath)
    assert names == ["elevare_slm_data/train.jsonl", "elevare_slm_data/valid.jsonl"]
    with zipfile.ZipFile(zpath) as zf:
        assert not any("test" in n or "meta" in n for n in zf.namelist())


def test_generation_is_deterministic(dataset, tmp_path):
    out, _, _ = dataset
    gen.generate(tmp_path)
    for split in gen.SPLIT_SIZES:
        assert (tmp_path / f"{split}.jsonl").read_bytes() == (out / f"{split}.jsonl").read_bytes()


# ---------------------------------------------------------------------------
# Train-vs-prod parity: the dataset must be built from the production code paths
# ---------------------------------------------------------------------------


def test_router_contract_is_derived_from_tool_registry():
    from contracts.tools import ToolCallRequest
    from services.tool_router import TOOL_ROUTER_SYSTEM_PROMPT

    literal = ToolCallRequest.model_json_schema()["properties"]["tool_name"]["enum"]
    assert literal == list(TOOL_REGISTRY)
    for name in TOOL_REGISTRY:
        assert f"- {name} [" in TOOL_ROUTER_SYSTEM_PROMPT
    assert gen.TOOL_ROUTER_SYSTEM_PROMPT is TOOL_ROUTER_SYSTEM_PROMPT


def test_canonical_idempotency_key_rule():
    from contracts.tools import make_idempotency_key
    from services.tool_router import ToolRouterKeyError, validate_tool_call

    run = "3f1c2a8e-0000-4000-8000-000000000001"
    assert make_idempotency_key(run, "send_team_notification") == f"{run}:send_team_notification"
    with pytest.raises(ValueError):
        make_idempotency_key("bad:run", "send_team_notification")
    with pytest.raises(KeyError):
        make_idempotency_key(run, "not_a_tool")
    good = {"tool_name": "send_team_notification",
            "arguments": {"team_id": "core", "message": "Ship it.", "idempotency_key": f"{run}:send_team_notification"}}
    validate_tool_call(good, run_id=run)
    forged = {**good, "arguments": {**good["arguments"], "idempotency_key": "hitl-notify-12345"}}
    with pytest.raises(ToolRouterKeyError):
        validate_tool_call(forged, run_id=run)
    other_run = {**good, "arguments": {**good["arguments"], "idempotency_key": "other-run:send_team_notification"}}
    with pytest.raises(ToolRouterKeyError):
        validate_tool_call(other_run, run_id=run)


def test_dataset_rows_use_production_retry_layout_and_url_free_feedback(dataset):
    from services.model_gateway import ModelGateway

    _, _, splits = dataset
    for rows in splits.values():
        for row, meta in rows:
            text = "\n".join(m["content"] for m in row["messages"])
            assert "errors.pydantic.dev" not in text and "input_value=" not in text
            if meta["category"] == "recovery" and not meta["task"].startswith("recovery_tool:"):
                msgs = row["messages"]
                schema = gen.json_model_for_task(meta["task"])
                feedback = msgs[3]["content"].split("return ONLY valid raw JSON:\n", 1)[1]
                rebuilt = ModelGateway._build_structured_messages(
                    None, msgs[0]["content"].split("\n\nSTRICT OUTPUT CONTRACT:", 1)[0], msgs[1]["content"],
                    schema, feedback, msgs[2]["content"],
                )
                assert rebuilt == msgs[:4]


def test_dataset_tool_rows_carry_uuid_run_ids_and_matching_keys(dataset):
    import re
    import uuid

    _, _, splits = dataset
    for rows in splits.values():
        for row, meta in rows:
            if not meta["task"].startswith(("tool:", "recovery_tool:")):
                continue
            run_id = re.search(r"run_id=(\S+)", row["messages"][1]["content"]).group(1)
            assert str(uuid.UUID(run_id)) == run_id
            call = json.loads(row["messages"][-1]["content"])
            key = call["arguments"].get("idempotency_key")
            if key is not None:
                assert key == f"{run_id}:{call['tool_name']}"


def test_splits_subset_is_byte_identical_to_full_build(dataset, tmp_path):
    """`--splits test` (used by the CI eval gate) must reproduce the full build's test.jsonl exactly."""
    import hashlib

    out, stats, _ = dataset
    subset_stats = gen.generate(tmp_path / "only_test", splits=["test"])
    assert sorted(p.name for p in (tmp_path / "only_test").iterdir()) == ["test.jsonl", "test.jsonl.meta.jsonl"]
    for name in ("test.jsonl", "test.jsonl.meta.jsonl"):
        full_bytes = (out / name).read_bytes()
        assert (tmp_path / "only_test" / name).read_bytes() == full_bytes
    assert subset_stats["sha256"]["test"] == stats["sha256"]["test"] == hashlib.sha256((out / "test.jsonl").read_bytes()).hexdigest()
    assert subset_stats["written_splits"] == ["test"]
