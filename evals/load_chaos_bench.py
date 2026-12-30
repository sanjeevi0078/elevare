"""
Load + chaos bench: real API, real Redis Streams workers, real PostgreSQL
=========================================================================
Not a CI gate. It needs a migrated PostgreSQL (`DATABASE_URL`) and a real Redis (`REDIS_URL`), and it starts
its own processes: one uvicorn API server and N `workers.agent_worker` subprocesses. All of them use a stream
key unique to this invocation, so a reused Redis is safe.

(a) Load: `--runs` founders, each in a separate tenant, start together. Each runs the full durable HITL flow
    over HTTP: POST /runs -> poll the SSE replay stream until AWAITING_APPROVAL -> approve (async resume
    onto Redis Streams) -> poll SSE until workflow_completed. Every request is timed. Each founder also probes
    the next founder's run, stream and approval (expected 404), and every SSE frame and approval list is
    checked for foreign run ids. A leak is any non-404 on a foreign resource or any foreign id in a payload.
    Every worker appends each team notification it actually sends to a sink file, so external side effects
    are counted outside the idempotency ledger.

(b) Chaos: a worker is SIGKILLed mid-flight, in two windows of the approved resume job:
    A  after the notification was sent AND the ledger row is COMPLETED, before the run outcome is persisted
       and before XACK. This is the window the ledger is designed for.
    B  after the notification was sent but BEFORE the ledger row is marked COMPLETED (left IN_PROGRESS),
       i.e. the inherent at-least-once window of any external side effect. Run once with the production
       lease (IDEMPOTENCY_LEASE_SECONDS=120) and once with a 5 s lease.
    A fresh worker then recovers the message via XAUTOCLAIM. Reported per scenario: final run status,
    side-effect count, ledger status, pending-entry count, DLQ entries and recovery time.

    python evals/load_chaos_bench.py --runs 20 --workers 4 --out evals/results/load_chaos_bench.json

Percentiles use linear interpolation between order statistics (numpy's default); n is always reported.
The API's in-memory per-IP rate limiter is disabled for the bench (every client is 127.0.0.1).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

TERMINAL = {"COMPLETED", "DEAD_LETTERED", "FAILED"}


# =============================================================================
# WORKER MODE (runs inside each worker subprocess)
# =============================================================================


def _worker_main(sink: str, hook: str, marker: Optional[str]) -> None:
    """Real `workers.agent_worker._main()` with two bench-only patches applied in this process only:
    every team notification is appended to `sink`, and an optional hook parks the worker in a kill window."""
    import services.agent_tools as agent_tools
    import services.agent_workflow as agent_workflow
    import workers.agent_worker as agent_worker

    def _record(team_id: str, message: str) -> None:
        try:
            key = json.loads(message).get("idempotency_key")
        except ValueError:
            key = None
        line = json.dumps({"pid": os.getpid(), "team_id": team_id, "idempotency_key": key, "t": time.time()})
        fd = os.open(sink, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def _park(window: str) -> None:
        Path(marker).write_text(json.dumps({"window": window, "pid": os.getpid(), "t": time.time()}))
        time.sleep(3600)  # blocks the event loop on purpose: the parent SIGKILLs us here

    async def broadcast(message: str, team_id: str) -> None:
        _record(team_id, message)
        if hook == "after_effect":
            _park("B")

    # One shared ConnectionManager: agent_workflow.manager is this same object, and its progress pings
    # (notify_team) are skipped in HITL mode, so every recorded line is a dispatched team notification.
    agent_tools.ws_manager.broadcast_message = broadcast
    assert agent_workflow.manager is agent_tools.ws_manager

    if hook == "before_ack":
        original = agent_worker.apply_graph_outcome

        def outcome_then_park(db, *, run, result):
            if isinstance(result, dict) and (result.get("approval_outcome") or {}).get("executed"):
                _park("A")
            return original(db, run=run, result=result)

        agent_worker.apply_graph_outcome = outcome_then_park

    asyncio.run(agent_worker._main())


# =============================================================================
# ORCHESTRATION HELPERS
# =============================================================================


def pct(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (pos - lo), 2)


def summarize(values: List[float]) -> Dict[str, Any]:
    return {"n": len(values), "p50_ms": pct(values, 0.50), "p95_ms": pct(values, 0.95),
            "p99_ms": pct(values, 0.99), "max_ms": round(max(values), 2) if values else None}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def parse_sse(body: str) -> List[Dict[str, Any]]:
    frames, cur = [], {}
    for line in body.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            if cur:
                frames.append(cur)
                cur = {}
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        cur[field] = value.lstrip(" ")
    if cur:
        frames.append(cur)
    return [json.loads(f["data"]) for f in frames if "data" in f]


class Bench:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.tag = uuid.uuid4().hex[:8]
        self.tmp = Path(tempfile.mkdtemp(prefix=f"elevare-bench-{self.tag}-"))
        self.sink = self.tmp / "side_effects.jsonl"
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.stream_key = f"elevare:bench:{self.tag}:jobs"
        self.group = f"elevare_bench_{self.tag}"
        self.dlq = f"elevare:bench:{self.tag}:dlq"
        self.procs: List[subprocess.Popen] = []
        self.env = {**os.environ, "ENVIRONMENT": "testing", "TESTING": "True", "LLM_PROVIDER": "mock",
                    "EMBEDDING_MODE": "lexical", "ALLOW_REMOTE_PUBLIC_LLM": "false", "RATE_LIMIT_ENABLED": "false",
                    "AGENT_STREAM_KEY": self.stream_key, "AGENT_CONSUMER_GROUP": self.group,
                    "AGENT_DLQ_STREAM_KEY": self.dlq, "PYTHONPATH": str(REPO_ROOT),
                    "LOG_LEVEL": "WARNING"}
        import redis

        self.redis = redis.from_url(os.environ["REDIS_URL"], decode_responses=True)

    # ---- processes ------------------------------------------------------------------------------------------
    def spawn_api(self) -> None:
        log = open(self.tmp / "api.log", "w")
        p = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port",
                              str(self.port), "--log-level", "warning", "--workers", "1"],
                             cwd=REPO_ROOT, env=self.env, stdout=log, stderr=subprocess.STDOUT)
        self.procs.append(p)
        import httpx

        deadline = time.time() + 60
        while time.time() < deadline:
            if p.poll() is not None:
                raise SystemExit(f"API server exited early; see {self.tmp / 'api.log'}")
            try:
                if httpx.get(f"{self.base}/health", timeout=1).status_code < 500:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        raise SystemExit("API server did not become healthy within 60 s")

    def spawn_worker(self, name: str, hook: str = "none", extra_env: Optional[Dict[str, str]] = None) -> subprocess.Popen:
        marker = self.tmp / f"{name}.marker"
        log = open(self.tmp / f"{name}.log", "w")
        p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--_worker", "--sink", str(self.sink),
                              "--hook", hook, "--marker", str(marker)],
                             cwd=REPO_ROOT, env={**self.env, **(extra_env or {})}, stdout=log, stderr=subprocess.STDOUT)
        self.procs.append(p)
        return p

    def stop(self, p: subprocess.Popen) -> None:
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def cleanup(self) -> None:
        for p in self.procs:
            self.stop(p)
        for key in (self.stream_key, self.dlq):
            self.redis.delete(key)

    # ---- data -----------------------------------------------------------------------------------------------
    def seed_founders(self, n: int, label: str) -> List[Dict[str, Any]]:
        from db.database import SessionLocal
        from models.user_models import Tenant, User
        from services.auth_service import AuthService

        out = []
        pw = AuthService.get_password_hash("BenchPass123!")
        with SessionLocal() as db:
            for i in range(n):
                t = Tenant(id=str(uuid.uuid4()), name=f"bench {label} {i}", slug=f"b-{self.tag}-{label}-{i}")
                db.add(t)
                db.flush()
                u = User(tenant_id=t.id, role="founder", is_active=True, name=f"Bench {label} {i}",
                         email=f"bench-{self.tag}-{label}-{i}@example.com", hashed_password=pw, location="Remote",
                         interest="Fintech", personality="Technical Founder", commitment_level=0.9)
                db.add(u)
                db.commit()
                db.refresh(u)
                token = AuthService.create_access_token(subject=u.id, tenant_id=u.tenant_id, role=u.role)
                out.append({"i": i, "tenant_id": t.id, "user_id": u.id,
                            "headers": {"Authorization": f"Bearer {token}"}})
        return out

    def side_effects(self) -> List[Dict[str, Any]]:
        if not self.sink.exists():
            return []
        return [json.loads(line) for line in self.sink.read_text().splitlines() if line.strip()]

    def ledger_status(self, tenant_id: str, key: str) -> Optional[str]:
        from sqlalchemy import text

        from db.database import SessionLocal

        with SessionLocal() as db:
            row = db.execute(text("SELECT status FROM idempotency_keys WHERE tenant_id=:t AND idempotency_key=:k"),
                             {"t": tenant_id, "k": key}).fetchone()
        return row[0] if row else None

    def pending(self) -> int:
        try:
            return int(self.redis.xpending(self.stream_key, self.group)["pending"])
        except Exception:
            return -1

    # ---- (a) load -------------------------------------------------------------------------------------------
    async def _founder_flow(self, client, me, other, shared, lat, leaks, errors) -> None:
        import httpx

        async def timed(op: str, method: str, url: str, **kw) -> httpx.Response:
            t = time.perf_counter()
            r = await client.request(method, url, **kw)
            lat.setdefault(op, []).append((time.perf_counter() - t) * 1000.0)
            return r

        def check_frames(frames: List[Dict[str, Any]], run_id: str) -> None:
            for f in frames:
                if f.get("run_id") != run_id:
                    leaks.append({"kind": "foreign_sse_frame", "client": me["i"], "frame_run_id": f.get("run_id")})

        async def stream_until(run_id: str, done: set, cursor: int) -> int:
            deadline = time.time() + self.args.run_timeout
            while time.time() < deadline:
                r = await timed("sse_replay", "GET", f"/api/v1/agent/runs/{run_id}/stream",
                                params={"after_event_id": cursor}, headers=me["headers"])
                if r.status_code != 200:
                    errors.append({"client": me["i"], "op": "sse_replay", "status": r.status_code})
                else:
                    frames = parse_sse(r.text)
                    check_frames(frames, run_id)
                    for f in frames:
                        cursor = max(cursor, int(f["id"]))
                        if f["event_type"] in done:
                            return cursor
                await asyncio.sleep(self.args.poll_s)
            raise TimeoutError(f"run {run_id} did not reach {done} within {self.args.run_timeout}s")

        async def get_run(run_id: str, attempts: int = 3) -> Optional[Dict[str, Any]]:
            for _ in range(attempts):  # a 5xx is recorded as an error, then retried
                r = await timed("get_run", "GET", f"/api/v1/agent/runs/{run_id}", headers=me["headers"])
                if r.status_code == 200:
                    return r.json()
                errors.append({"client": me["i"], "op": "get_run", "status": r.status_code})
            return None

        t0 = time.perf_counter()
        r = await timed("create_run", "POST", "/api/v1/agent/runs", headers=me["headers"],
                        json={"raw_idea": f"An AI bookkeeping copilot for independent clinics #{me['i']}",
                              "conversation_id": f"bench-{self.tag}-{me['i']}", "team_id": f"room-{me['i']}"})
        if r.status_code != 202:
            errors.append({"client": me["i"], "op": "create_run", "status": r.status_code, "body": r.text[:200]})
            return
        run_id = r.json()["run_id"]
        shared[me["i"]] = {"run_id": run_id}
        cursor = await stream_until(run_id, {"approval_requested"}, 0)
        body = await get_run(run_id)
        if not body or not body.get("approvals"):
            errors.append({"client": me["i"], "op": "get_run", "detail": "no approval after approval_requested"})
            return
        approval_id = body["approvals"][0]["id"]
        shared[me["i"]]["approval_id"] = approval_id

        # Cross-tenant probes against the neighbour (its run exists by now or the probe is skipped).
        for _ in range(int(self.args.run_timeout / self.args.poll_s)):
            if other["i"] in shared and "approval_id" in shared[other["i"]]:
                break
            await asyncio.sleep(self.args.poll_s)
        theirs = shared.get(other["i"], {})
        probes = []
        if "run_id" in theirs:
            probes += [("GET", f"/api/v1/agent/runs/{theirs['run_id']}", None),
                       ("GET", f"/api/v1/agent/runs/{theirs['run_id']}/stream", None)]
        if "approval_id" in theirs:
            probes.append(("POST", f"/api/v1/agent/approvals/{theirs['approval_id']}/decision",
                           {"decision": "reject", "async_resume": True}))
        for method, url, payload in probes:
            pr = await timed("cross_tenant_probe", method, url, headers=me["headers"], json=payload)
            if pr.status_code != 404:
                leaks.append({"kind": "foreign_resource_reachable", "client": me["i"], "url": url,
                              "status": pr.status_code})
        lr = await timed("list_approvals", "GET", "/api/v1/agent/approvals", headers=me["headers"])
        if lr.status_code != 200:
            errors.append({"client": me["i"], "op": "list_approvals", "status": lr.status_code})
        foreign = [a for a in (lr.json().get("approvals", []) if lr.status_code == 200 else [])
                   if a.get("run_id") != run_id]
        if foreign:
            leaks.append({"kind": "foreign_approval_listed", "client": me["i"], "count": len(foreign)})

        r = await timed("approve", "POST", f"/api/v1/agent/approvals/{approval_id}/decision", headers=me["headers"],
                        json={"decision": "approve", "reason": "bench", "async_resume": True})
        if r.status_code != 200:
            errors.append({"client": me["i"], "op": "approve", "status": r.status_code, "body": r.text[:200]})
            return
        await stream_until(run_id, {"workflow_completed"}, cursor)
        lat.setdefault("e2e_run", []).append((time.perf_counter() - t0) * 1000.0)
        final = await get_run(run_id) or {}
        shared[me["i"]]["final_status"] = final.get("status")
        shared[me["i"]]["executed"] = ((final.get("result_payload") or {}).get("approval_outcome") or {}).get("executed")

    async def load(self) -> Dict[str, Any]:
        import httpx

        workers = [self.spawn_worker(f"load-w{k}") for k in range(self.args.workers)]
        founders = self.seed_founders(self.args.runs, "load")
        lat: Dict[str, List[float]] = {}
        leaks: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        shared: Dict[int, Dict[str, Any]] = {}
        limits = httpx.Limits(max_connections=self.args.runs * 2)
        started = time.perf_counter()
        async with httpx.AsyncClient(base_url=self.base, timeout=60, limits=limits) as client:
            results = await asyncio.gather(*[
                self._founder_flow(client, f, founders[(f["i"] + 1) % len(founders)], shared, lat, leaks, errors)
                for f in founders], return_exceptions=True)
        wall_s = time.perf_counter() - started
        for res in results:
            if isinstance(res, BaseException):
                errors.append({"op": "flow", "error": f"{type(res).__name__}: {res}"[:300]})
        for w in workers:
            self.stop(w)
        effects = self.side_effects()
        per_key: Dict[str, int] = {}
        for e in effects:
            per_key[e["idempotency_key"]] = per_key.get(e["idempotency_key"], 0) + 1
        completed = [s for s in shared.values() if s.get("final_status") == "COMPLETED"]
        return {
            "runs": self.args.runs, "tenants": self.args.runs, "workers": self.args.workers,
            "completed": len(completed), "executed_true": sum(1 for s in completed if s.get("executed")),
            "wall_time_s": round(wall_s, 2), "throughput_runs_per_s": round(len(completed) / wall_s, 3),
            "latency": {op: summarize(v) for op, v in sorted(lat.items())},
            "cross_tenant": {"probes": len(lat.get("cross_tenant_probe", [])), "leaks": len(leaks),
                             "leak_details": leaks[:10]},
            "side_effects": {"total": len(effects), "distinct_keys": len(per_key),
                             "max_per_key": max(per_key.values()) if per_key else 0},
            "errors": errors[:20], "error_count": len(errors),
        }

    # ---- (b) chaos ------------------------------------------------------------------------------------------
    async def _start_and_await_approval(self, client, me) -> Dict[str, str]:
        r = await client.post("/api/v1/agent/runs", headers=me["headers"],
                              json={"raw_idea": "A carbon-accounting API for logistics SMEs",
                                    "conversation_id": f"chaos-{self.tag}-{me['i']}-{uuid.uuid4().hex[:6]}",
                                    "team_id": "chaos-room"})
        r.raise_for_status()
        run_id = r.json()["run_id"]
        deadline = time.time() + self.args.run_timeout
        while time.time() < deadline:
            body = (await client.get(f"/api/v1/agent/runs/{run_id}", headers=me["headers"])).json()
            if body["status"] == "AWAITING_APPROVAL" and body.get("approvals"):
                return {"run_id": run_id, "approval_id": body["approvals"][0]["id"],
                        "key": body["approvals"][0]["idempotency_key"]}
            await asyncio.sleep(0.2)
        raise TimeoutError("chaos run never reached AWAITING_APPROVAL")

    async def chaos_case(self, client, me, name: str, hook: str, recover_env: Dict[str, str]) -> Dict[str, Any]:
        victim = self.spawn_worker(f"chaos-{name}-victim", hook=hook)
        marker = self.tmp / f"chaos-{name}-victim.marker"
        ids = await self._start_and_await_approval(client, me)
        effects_before = len([e for e in self.side_effects() if e["idempotency_key"] == ids["key"]])
        r = await client.post(f"/api/v1/agent/approvals/{ids['approval_id']}/decision", headers=me["headers"],
                              json={"decision": "approve", "async_resume": True})
        r.raise_for_status()
        deadline = time.time() + self.args.run_timeout
        while not marker.exists() and time.time() < deadline:
            await asyncio.sleep(0.05)
        if not marker.exists():
            raise TimeoutError(f"{name}: victim never reached its kill window")
        killed_at = time.time()
        os.kill(victim.pid, signal.SIGKILL)
        victim.wait()
        state_at_kill = {"exit_code": victim.returncode, "pending_entries": self.pending(),
                         "ledger": self.ledger_status(me["tenant_id"], ids["key"])}

        # Only the rescuer reclaims fast; load workers keep the production 60 s idle so no live job is stolen.
        rescuer = self.spawn_worker(f"chaos-{name}-rescuer", extra_env={"AGENT_CLAIM_IDLE_MS": "1000", **recover_env})
        final: Dict[str, Any] = {}
        while time.time() < killed_at + self.args.recovery_timeout:
            final = (await client.get(f"/api/v1/agent/runs/{ids['run_id']}", headers=me["headers"])).json()
            if final["status"] in TERMINAL:
                break
            await asyncio.sleep(0.2)
        recovered_s = round(time.time() - killed_at, 2)
        await asyncio.sleep(1.5)  # let the rescuer XACK / settle before reading Redis state
        self.stop(rescuer)
        events = parse_sse((await client.get(f"/api/v1/agent/runs/{ids['run_id']}/stream",
                                             headers=me["headers"])).text)
        effects = [e for e in self.side_effects() if e["idempotency_key"] == ids["key"]]
        dlq = [m for m in self.redis.xrange(self.dlq) if m[1].get("run_id") == ids["run_id"]]
        outcome = (final.get("result_payload") or {}).get("approval_outcome") or {}
        return {
            "scenario": name, "hook": hook, "recover_env": recover_env, "run_id": ids["run_id"],
            "killed_in_window": json.loads(marker.read_text())["window"], "victim_signal": "SIGKILL",
            "at_kill": state_at_kill,
            "final_status": final.get("status"), "time_to_terminal_s": recovered_s,
            "executed_reported": outcome.get("executed"),
            "side_effect_count": len(effects) - effects_before,
            "side_effect_pids": sorted({e["pid"] for e in effects}),
            "ledger_final": self.ledger_status(me["tenant_id"], ids["key"]),
            "pending_entries_after": self.pending(), "dlq_entries": len(dlq),
            "retry_count": final.get("retry_count"),
            "event_types": [e["event_type"] for e in events],
            "error": (final.get("error_message") or "")[:300] or None,
        }

    async def chaos(self) -> List[Dict[str, Any]]:
        import httpx

        founders = self.seed_founders(3, "chaos")
        cases = [("A_after_ledger_completed_before_ack", "before_ack", {}),
                 ("B_after_send_before_ledger_complete_lease120s", "after_effect", {}),
                 ("B_after_send_before_ledger_complete_lease5s", "after_effect", {"IDEMPOTENCY_LEASE_SECONDS": "5"})]
        out = []
        async with httpx.AsyncClient(base_url=self.base, timeout=60) as client:
            for me, (name, hook, env) in zip(founders, cases):
                out.append(await self.chaos_case(client, me, name, hook, env))
        return out


async def _amain(args: argparse.Namespace) -> int:
    for var in ("DATABASE_URL", "REDIS_URL"):
        if not os.environ.get(var):
            raise SystemExit(f"{var} must point at a migrated PostgreSQL / a real Redis")
    bench = Bench(args)
    try:
        bench.redis.ping()
        bench.spawn_api()
        summary: Dict[str, Any] = {"suite": "load_chaos_bench", "header": "LIVE RUNTIME BENCH (mock LLM)",
                                   "env": {"python": sys.version.split()[0], "platform": sys.platform,
                                           "llm_provider": "mock", "rate_limit": "disabled for bench",
                                           "claim_idle_ms": {"load_workers": 60000, "chaos_rescuer": 1000},
                                           # sync engine pool in db/database.py (code default 10 + 10 overflow)
                                           "db_pool_size": int(os.environ.get("DATABASE_POOL_SIZE", "10")),
                                           "db_max_overflow": int(os.environ.get("DATABASE_MAX_OVERFLOW", "10"))}}
        if not args.skip_load:
            summary["load"] = await bench.load()
        if not args.skip_chaos:
            summary["chaos"] = await bench.chaos()
    finally:
        bench.cleanup()
    print(json.dumps(summary, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=2) + "\n")
    load = summary.get("load") or {}
    ok = (not load or (load["completed"] == load["runs"] and load["cross_tenant"]["leaks"] == 0
                       and load["side_effects"]["max_per_key"] == 1))
    return 0 if ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--runs", type=int, default=20)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--poll-s", type=float, default=0.25)
    p.add_argument("--run-timeout", type=float, default=180.0)
    p.add_argument("--recovery-timeout", type=float, default=90.0)
    p.add_argument("--skip-load", action="store_true")
    p.add_argument("--skip-chaos", action="store_true")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--sink", default=None, help=argparse.SUPPRESS)
    p.add_argument("--hook", default="none", choices=["none", "before_ack", "after_effect"], help=argparse.SUPPRESS)
    p.add_argument("--marker", default=None, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args._worker:
        _worker_main(args.sink, args.hook, args.marker)
        return 0
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    sys.exit(main())
