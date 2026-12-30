"""Regression: a standalone worker process (`python -m workers.agent_worker`, the docker-compose command) must
register every table its writes reference. It used to import only the durable models, so every job failed with
NoReferencedTableError (agent_runs.user_id -> users). Found by evals/load_chaos_bench.py; the API process hid
it because the app imports every model. Runs in a fresh interpreter so nothing else pre-registers the tables."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PROBE = """
import workers.agent_worker  # noqa: F401  (the only import a standalone worker makes)
from db.database import Base
names = [t.name for t in Base.metadata.sorted_tables]
targets = [fk.column.table.name for t in Base.metadata.tables.values() for fk in t.foreign_keys]
assert {"users", "tenants", "agent_runs", "idempotency_keys"} <= set(names), names
print("ok", len(names), len(targets))
"""


def test_worker_module_registers_every_referenced_table():
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.startswith("ok")
