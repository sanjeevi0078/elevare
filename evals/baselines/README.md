# Eval baselines

Versioned `--check` thresholds. A metric that is missing from a run counts as a failure, never as a pass.

| File | Gate | What it pins |
|---|---|---|
| `trajectory_eval.json` | `evals/trajectory_eval.py --check` | 28 scenarios at 100% on every applicable check, at least 6 negative controls all caught, step-efficiency ratio ≤ 1.0. The group mix is also asserted in code (`EXPECTED_GROUP_COUNTS`). |
| `slm_benchmark_mock.json` | `evals/slm_benchmark.py --provider mock --check` | Grader self-test: gold answers 100% per category, every mutation class caught 100%, and the sha256 of the held-out `test.jsonl`. |

Neither file holds a model score. Live model runs are compared with `--compare`; they are not gated.

## Changing a baseline

- **Dataset changed on purpose** (for example a new generator seed or new rows): regenerate with `python scripts/generate_slm_dataset.py --splits test --out-dir <dir>`. Update `dataset_sha256` in the same commit as the generator change. Bump `version`, and note in the commit why the held-out set moved. To run once against a different file without editing the pin, use `--allow-dataset-change`.
- **New scenario or mutation class:** add it, make sure its positive control passes and its fault is caught, and update the counts here.
- **Never lower a threshold to make a red gate green.** Fix the runtime or the grader instead.
