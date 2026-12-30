"""RemoteSandboxRunner: the worker-side client for the separate Sandbox Runner service.

Contract: never raises, never reports ok=True unless the service returned a well-formed ok=True result for the
same job, fails closed on timeout / 5xx / auth / malformed bodies, and only talks to internal hosts."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from services.sandbox import SandboxConfigurationError, SandboxLimits, SandboxRunner, build_sandbox_runner
from services.sandbox.local_backend import LocalSubprocessBackend
from services.sandbox.remote_backend import RemoteSandboxRunner
from services.sandbox.runner import SandboxJob

TOKEN = "test-sandbox-token"
UE = {"arpu_monthly": 50, "gross_margin_pct": 80, "monthly_churn_pct": 5, "cac": 400}


def _runner(handler, limits: SandboxLimits | None = None) -> SandboxRunner:
    backend = RemoteSandboxRunner("http://sandbox-runner:9000", TOKEN, transport=httpx.MockTransport(handler))
    return SandboxRunner(backend, limits or SandboxLimits(timeout_seconds=5))


def _ok(job: str, result: dict) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "job": job, "result": result, "error_code": None,
                                     "error_summary": None, "exit_code": 0, "elapsed_ms": 12.0, "peak_rss_mb": 18.5})


def test_success_sends_bearer_token_job_and_limits():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return _ok("self_test", {"uid": 65534, "network_blocked": True})

    res = _runner(handler, SandboxLimits(timeout_seconds=7, memory_mb=128)).run("self_test")
    assert res.ok and res.backend == "remote" and res.result == {"uid": 65534, "network_blocked": True}
    assert res.peak_rss_mb == 18.5 and res.exit_code == 0
    assert seen["auth"] == f"Bearer {TOKEN}" and seen["url"] == "http://sandbox-runner:9000/v1/jobs"
    assert seen["body"]["job"] == "self_test" and seen["body"]["limits"]["timeout_seconds"] == 7
    assert seen["body"]["limits"]["memory_mb"] == 128


def test_remote_job_failure_is_passed_through_with_its_error_code():
    def handler(request):
        return httpx.Response(200, json={"ok": False, "job": "python", "result": None, "error_code": "POLICY_VIOLATION",
                                         "error_summary": "import of 'os' blocked", "exit_code": 1})

    res = _runner(handler).run("python", {"code": "import os"})
    assert not res.ok and res.error_code == "POLICY_VIOLATION" and "blocked" in res.error_summary


@pytest.mark.parametrize(("status", "code"), [(500, "SANDBOX_UNAVAILABLE"), (502, "SANDBOX_UNAVAILABLE"),
                                               (503, "SANDBOX_UNAVAILABLE"), (401, "SANDBOX_UNAVAILABLE"),
                                               (403, "SANDBOX_UNAVAILABLE"), (400, "INVALID_JOB"),
                                               (422, "INVALID_JOB"), (404, "SANDBOX_CRASHED"),
                                               (302, "SANDBOX_CRASHED")])
def test_http_errors_fail_closed(status, code):
    res = _runner(lambda r: httpx.Response(status, headers={"location": "http://evil/"}, text="nope")).run("self_test")
    assert not res.ok and res.result is None and res.error_code == code


def test_timeout_fails_closed():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    res = _runner(handler).run("self_test")
    assert not res.ok and res.error_code == "TIMEOUT"


def test_connect_error_fails_closed():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    res = _runner(handler).run("self_test")
    assert not res.ok and res.error_code == "SANDBOX_UNAVAILABLE"


@pytest.mark.parametrize("body", [
    b"not json",
    json.dumps(["ok"]).encode(),
    json.dumps({"ok": True, "job": "pdf_extract", "result": {"text": "x"}}).encode(),   # wrong job
    json.dumps({"ok": "yes", "job": "self_test", "result": {}}).encode(),               # ok not a bool
    json.dumps({"ok": True, "job": "self_test", "result": None}).encode(),              # ok without a result
    json.dumps({"ok": True, "job": "self_test", "result": ["list"]}).encode(),
])
def test_malformed_bodies_never_become_ok(body):
    res = _runner(lambda r: httpx.Response(200, content=body)).run("self_test")
    assert not res.ok and res.error_code == "SANDBOX_CRASHED" and res.result is None


def test_unknown_remote_error_code_is_normalised():
    res = _runner(lambda r: httpx.Response(200, json={"ok": False, "job": "self_test", "error_code": "ROOTED"})).run(
        "self_test")
    assert not res.ok and res.error_code == "SANDBOX_CRASHED"


def test_oversized_response_is_rejected():
    limits = SandboxLimits(timeout_seconds=5, max_output_bytes=1024)
    big = _ok("self_test", {"blob": "x" * 200_000})
    res = _runner(lambda r: big, limits).run("self_test")
    assert not res.ok and res.error_code == "OUTPUT_LIMIT"


def test_remote_error_summaries_are_sanitised_and_bounded():
    long_path = "/home/runner/secret/" + "a" * 900
    res = _runner(lambda r: httpx.Response(200, json={"ok": False, "job": "self_test", "error_code": "JOB_ERROR",
                                                      "error_summary": long_path})).run("self_test")
    assert not res.ok and len(res.error_summary) <= 500


@pytest.mark.parametrize("url", ["https://sandbox.example.com", "http://8.8.8.8:9000",
                                 "http://127.0.0.1@evil.example.com:9000", "ftp://127.0.0.1/", ""])
def test_air_gap_guard_refuses_public_or_tricky_urls(url):
    with pytest.raises(SandboxConfigurationError):
        RemoteSandboxRunner(url, TOKEN)


@pytest.mark.parametrize("url", ["http://127.0.0.1:9000", "http://sandbox-runner:9000", "http://10.0.3.7:9000",
                                 "http://100.101.1.2:9000", "https://runner.tail1234.ts.net"])
def test_air_gap_guard_allows_internal_hosts(url):
    assert RemoteSandboxRunner(url, TOKEN).base_url == url.rstrip("/")


def test_token_is_required():
    with pytest.raises(SandboxConfigurationError, match="SANDBOX_REMOTE_TOKEN"):
        RemoteSandboxRunner("http://127.0.0.1:9000", "")


def _settings(**kw):
    base = dict(SANDBOX_BACKEND="remote", SANDBOX_REMOTE_URL="http://sandbox-runner:9000", SANDBOX_REMOTE_TOKEN=TOKEN,
                SANDBOX_IMAGE="elevare-sandbox:latest", SANDBOX_DOCKER_RUNTIME=None, SANDBOX_TIMEOUT_SECONDS=10.0,
                SANDBOX_MEMORY_MB=256, SANDBOX_CPUS=0.5, SANDBOX_PIDS_LIMIT=64, SANDBOX_MAX_OUTPUT_BYTES=2_000_000,
                is_production=True)
    base.update(kw)
    return SimpleNamespace(**base)


def test_factory_builds_the_remote_backend_and_requires_a_url():
    assert build_sandbox_runner(_settings()).backend_name == "remote"
    with pytest.raises(SandboxConfigurationError, match="SANDBOX_REMOTE_URL"):
        build_sandbox_runner(_settings(SANDBOX_REMOTE_URL=None))


# -----------------------------------------------------------------------------
# Real TCP round trip: a tiny Sandbox Runner service on 127.0.0.1 backed by the local backend.
# -----------------------------------------------------------------------------


class _FakeSandboxService(BaseHTTPRequestHandler):
    delay_s = 0.0

    def do_POST(self):  # noqa: N802 - http.server API
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_response(401)
            self.end_headers()
            return
        doc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        time.sleep(self.delay_s)
        res = LocalSubprocessBackend().execute(SandboxJob(job=doc["job"], payload=doc["payload"]),
                                               SandboxLimits(**doc["limits"]))
        out = json.dumps(res.model_dump(exclude={"backend"})).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


@pytest.fixture
def sandbox_service():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeSandboxService)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    _FakeSandboxService.delay_s = 0.0


def test_live_round_trip_over_tcp(sandbox_service):
    runner = SandboxRunner(RemoteSandboxRunner(sandbox_service, TOKEN), SandboxLimits(timeout_seconds=8))
    res = runner.run("unit_economics", UE)
    assert res.ok and res.backend == "remote" and res.result["ltv_to_cac"] == 2.0
    denied = SandboxRunner(RemoteSandboxRunner(sandbox_service, "wrong-token"), SandboxLimits(timeout_seconds=8))
    assert denied.run("unit_economics", UE).error_code == "SANDBOX_UNAVAILABLE"


def test_live_service_slower_than_the_deadline_fails_closed(sandbox_service, monkeypatch):
    monkeypatch.setattr("services.sandbox.remote_backend.REMOTE_TIMEOUT_GRACE_SECONDS", 0.2)
    _FakeSandboxService.delay_s = 2.0
    runner = SandboxRunner(RemoteSandboxRunner(sandbox_service, TOKEN), SandboxLimits(timeout_seconds=0.5))
    started = time.perf_counter()
    res = runner.run("self_test")
    assert not res.ok and res.error_code == "TIMEOUT" and time.perf_counter() - started < 1.9
