"""
Sprint 5: isolated code-execution sandbox.

Covers the local dev/test backend end-to-end (isolation probes, limits, sanitization),
the production guard (local backend refused when ENVIRONMENT=production), the docker
command hardening flags, the two sandboxed tools, and sandboxed PDF ingestion.
Docker-backed checks run only when a daemon and the `elevare-sandbox` image exist.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from services.sandbox import (
    SandboxConfigurationError,
    SandboxLimits,
    SandboxRunner,
    build_sandbox_runner,
)
from services.sandbox.docker_backend import DockerSandboxBackend
from services.sandbox.local_backend import LocalSubprocessBackend
from services.sandbox.runner import sanitize_sandbox_stderr, set_sandbox_runner


def make_pdf(text: str) -> bytes:
    """Minimal valid single-page PDF with one line of Helvetica text."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return out


@pytest.fixture(scope="module")
def runner():
    return SandboxRunner(LocalSubprocessBackend(), SandboxLimits(timeout_seconds=5, memory_mb=256))


UE = {"arpu_monthly": 50, "gross_margin_pct": 80, "monthly_churn_pct": 3, "cac": 400,
      "cash_on_hand": 600000, "monthly_net_burn": 60000, "total_addressable_customers": 200000,
      "serviceable_pct": 40, "obtainable_pct": 2}


def test_isolation_probes_all_blocked_and_no_secrets_in_env(runner):
    res = runner.run("self_test")
    assert res.ok, res
    flags = res.result
    for key in ("network_blocked", "dns_blocked", "subprocess_blocked", "fork_blocked",
                "write_outside_scratch_blocked", "read_etc_passwd_blocked", "import_ctypes_blocked",
                "scratch_write_allowed", "cwd_is_scratch"):
        assert flags[key] is True, key
    assert not [k for k in flags["env_keys"] if any(m in k.upper() for m in ("SECRET", "DATABASE", "KEY", "TOKEN"))]


def test_unit_economics_math(runner):
    res = runner.run("unit_economics", {**UE, "custom_metrics": {"payback_x2": "cac_payback_months * 2"}})
    assert res.ok, res
    r = res.result
    assert r["customer_lifetime_months"] == 33.33 and r["ltv"] == 1333.33 and r["ltv_to_cac"] == 3.33
    assert r["cac_payback_months"] == 10.0 and r["runway_months"] == 10.0
    assert r["tam_annual_revenue"] == 120_000_000.0 and r["som_annual_revenue"] == 960_000.0
    assert r["custom_metrics"] == {"payback_x2": 20.0}
    assert r["health_flags"] == ["runway_under_12_months"]


@pytest.mark.parametrize(
    "job, payload",
    [
        ("unit_economics", {**UE, "custom_metrics": {"x": "__import__('os').system('id')"}}),
        ("unit_economics", {**UE, "custom_metrics": {"x": "().__class__.__bases__"}}),
        ("unit_economics", {**UE, "custom_metrics": {"x": "(lambda: 1)()"}}),
        ("unit_economics", {**UE, "custom_metrics": {"x": "secret_variable * 2"}}),
        ("python", {"source": "import os\nresult = os.getcwd()"}),
        ("python", {"source": "import socket\nresult = 1"}),
        ("python", {"source": "result = open('/etc/passwd').read()"}),
        ("python", {"source": "result = (1).__class__.__mro__"}),
        ("python", {"source": "result = getattr(1, 'real')"}),
        ("python", {"source": "x = '__subclasses__'\nresult = 1"}),
    ],
)
def test_code_and_formula_escapes_are_rejected(runner, job, payload):
    res = runner.run(job, payload)
    assert not res.ok and res.error_code == "POLICY_VIOLATION", res


def test_allowed_code_runs_with_captured_stdout(runner):
    res = runner.run("python", {"source": "import math\nprint('hi')\nresult = round(math.sqrt(inputs['n']), 3)",
                                "inputs": {"n": 2}})
    assert res.ok and res.result == {"result": 1.414, "stdout": "hi\n"}


def test_timeout_kills_runaway_code(runner):
    res = runner.run("python", {"source": "while True:\n    pass"}, timeout_seconds=1.5)
    assert res.error_code == "TIMEOUT" and res.elapsed_ms < 5000


def test_memory_limit_kills_allocation_bomb():
    small = SandboxRunner(LocalSubprocessBackend(), SandboxLimits(timeout_seconds=8, memory_mb=128))
    res = small.run("python", {"source": "c = []\nfor i in range(300):\n    c.append('x' * (4 * 1024 * 1024))\nresult = 1"})
    assert res.error_code == "MEMORY_LIMIT", res


def test_output_limit(runner):
    tiny = SandboxRunner(runner.backend, runner.limits.model_copy(update={"max_output_bytes": 2048}))
    assert tiny.run("python", {"source": "result = 'y' * 100000"}).error_code == "OUTPUT_LIMIT"


def test_errors_are_sanitized_and_bounded(runner):
    from pathlib import Path

    home = str(Path.home())
    res = runner.run("python", {"source": f"raise ValueError('{home}/secret/path ' * 50)"})
    assert res.error_code == "JOB_ERROR" and home not in (res.error_summary or "")
    assert len(res.error_summary) <= 500
    assert "<home>" in sanitize_sandbox_stderr(f"File {home}/x.py line 1")


def test_unknown_job_is_rejected_before_execution(runner):
    assert runner.run("shell", {"cmd": "id"}).error_code == "INVALID_JOB"


def test_pdf_extract_job(runner):
    import base64

    res = runner.run("pdf_extract", {"content_b64": base64.b64encode(make_pdf("Hello Sandbox")).decode()})
    assert res.ok and "Hello Sandbox" in res.result["text"] and res.result["page_count"] == 1


# =============================================================================
# CONFIGURATION GUARDS
# =============================================================================


def _settings(**kw):
    base = dict(SANDBOX_BACKEND="auto", SANDBOX_IMAGE="elevare-sandbox:latest", SANDBOX_DOCKER_RUNTIME=None,
                SANDBOX_TIMEOUT_SECONDS=10.0, SANDBOX_MEMORY_MB=256, SANDBOX_CPUS=0.5, SANDBOX_PIDS_LIMIT=64,
                SANDBOX_MAX_OUTPUT_BYTES=2_000_000, is_production=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_production_refuses_local_backend_at_startup():
    from pydantic import ValidationError

    from config import Settings

    with pytest.raises(ValidationError, match="SANDBOX_BACKEND=local"):
        Settings(ENVIRONMENT="production", SANDBOX_BACKEND="local",
                 DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
                 SECRET_KEY="s" * 40, JWT_SECRET_KEY="j" * 40)
    with pytest.raises(SandboxConfigurationError):
        build_sandbox_runner(_settings(SANDBOX_BACKEND="local", is_production=True))


def test_backend_resolution():
    assert build_sandbox_runner(_settings(is_production=True)).backend_name == "docker"  # auto in prod
    assert build_sandbox_runner(_settings()).backend_name == "local"  # auto in dev/test
    disabled = build_sandbox_runner(_settings(SANDBOX_BACKEND="disabled"))
    assert disabled.run("self_test").error_code == "SANDBOX_UNAVAILABLE"
    runsc = build_sandbox_runner(_settings(SANDBOX_BACKEND="docker", SANDBOX_DOCKER_RUNTIME="runsc"))
    assert "--runtime=runsc" in runsc.backend.build_command("x", runsc.limits)


def test_docker_command_hardening_flags():
    cmd = DockerSandboxBackend(image="elevare-sandbox:latest").build_command(
        "elevare-sbx-test", SandboxLimits(memory_mb=256, cpus=0.5, pids_limit=64)
    )
    for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 "--user=65534:65534", "--memory=256m", "--memory-swap=256m", "--cpus=0.5", "--pids-limit=64",
                 "--ipc=none", "--rm"):
        assert flag in cmd, flag
    assert any(f.startswith("--tmpfs=/tmp:rw,noexec,nosuid") for f in cmd)
    assert not any("docker.sock" in f or f.startswith(("-v", "--volume", "--mount", "--privileged")) for f in cmd)
    assert cmd[-1] == "elevare-sandbox:latest"


def _docker_image_ready() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        out = subprocess.run(["docker", "image", "inspect", "elevare-sandbox:latest"], capture_output=True, timeout=10)
        return out.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# CI builds the image and sets REQUIRE_DOCKER_SANDBOX=1, so a broken image or daemon FAILS there instead of
# silently skipping. Locally (no daemon / no image) these still skip.
_REQUIRE_DOCKER = os.environ.get("REQUIRE_DOCKER_SANDBOX") == "1"
needs_docker_sandbox = pytest.mark.skipif(
    not _REQUIRE_DOCKER and not _docker_image_ready(), reason="docker daemon or elevare-sandbox:latest image unavailable")


def _docker_runner() -> SandboxRunner:
    if _REQUIRE_DOCKER:
        assert _docker_image_ready(), "REQUIRE_DOCKER_SANDBOX=1 but the elevare-sandbox:latest image is not available"
    return SandboxRunner(DockerSandboxBackend(image="elevare-sandbox:latest"), SandboxLimits(timeout_seconds=20))


@needs_docker_sandbox
def test_docker_backend_isolation_probes():
    res = _docker_runner().run("self_test")
    assert res.ok, res.error_summary
    assert res.backend == "docker" and res.result["uid"] == 65534 and res.result["cwd_is_scratch"]
    for probe in ("network_blocked", "dns_blocked", "subprocess_blocked", "fork_blocked",
                  "write_outside_scratch_blocked", "read_etc_passwd_blocked", "import_ctypes_blocked",
                  "scratch_write_allowed"):
        assert res.result[probe] is True, probe
    # The host's secrets (CI sets all of these) never reach the container's environment.
    host_secrets = {"DATABASE_URL", "TEST_DATABASE_URL", "REDIS_URL", "JWT_SECRET_KEY", "SECRET_KEY", "LLM_API_KEY"}
    assert not host_secrets & set(res.result["env_keys"]), res.result["env_keys"]


@needs_docker_sandbox
def test_docker_backend_runs_pdf_extract_job():
    res = _docker_runner().run("pdf_extract", {"content_b64": base64.b64encode(make_pdf("Hello Docker Sandbox")).decode()})
    assert res.ok and res.backend == "docker", res.error_summary
    assert "Hello Docker Sandbox" in res.result["text"]


# =============================================================================
# SANDBOXED TOOLS + INGESTION
# =============================================================================


def test_unit_economics_tool_runs_in_sandbox():
    from services.agent_tools import run_unit_economics_model

    env = json.loads(asyncio.run(run_unit_economics_model.ainvoke(
        {k: v for k, v in UE.items() if k not in ("serviceable_pct", "obtainable_pct")})))
    assert env["ok"] and env["data"]["ltv_to_cac"] == 3.33 and env["data"]["sandbox_backend"] == "local"
    bad = json.loads(asyncio.run(run_unit_economics_model.ainvoke({**UE, "custom_metrics": {"x": "().__class__"}})))
    assert bad["ok"] is False and bad["error_code"] == "POLICY_DENIED" and "sandbox:POLICY_VIOLATION" in bad["error_summary"]


def test_extract_document_text_is_tenant_scoped(db_session, founder_auth, other_tenant_auth):
    from services.agent_tools import extract_document_text
    from services.artifact_store import ArtifactStore

    ref = ArtifactStore().put_pdf(db_session, tenant_id=founder_auth["tenant_id"], data=make_pdf("Board deck Q3"),
                                  filename="deck.pdf")
    own = json.loads(asyncio.run(extract_document_text.ainvoke(
        {"artifact_id": ref.artifact_id, "tenant_id": founder_auth["tenant_id"]})))
    assert own["ok"] and "Board deck Q3" in own["data"]["text_preview"]
    foreign = json.loads(asyncio.run(extract_document_text.ainvoke(
        {"artifact_id": ref.artifact_id, "tenant_id": other_tenant_auth["tenant_id"]})))
    assert foreign["ok"] is False and foreign["error_code"] == "NOT_FOUND"


def test_pdf_ingestion_parses_only_inside_sandbox(db_session, founder_auth):
    import io

    from fastapi import UploadFile

    import services.knowledge_base as kb_module
    from services.knowledge_base import KnowledgeBaseService

    assert not hasattr(kb_module, "PdfReader")  # no in-process PDF parser left in the API path

    class CountingRunner(SandboxRunner):
        jobs: list = []

        def run(self, job, payload=None, **kw):
            self.jobs.append(job)
            return super().run(job, payload, **kw)

    counting = CountingRunner(LocalSubprocessBackend(), SandboxLimits(timeout_seconds=10))
    set_sandbox_runner(counting)
    try:
        upload = UploadFile(filename="pricing.pdf", file=io.BytesIO(make_pdf("Annual plans convert better")))
        result = asyncio.run(KnowledgeBaseService(db_session).ingest_document(upload, founder_auth["tenant_id"]))
    finally:
        set_sandbox_runner(None)
    assert result.success, result.message
    assert counting.jobs == ["pdf_extract"]


def test_pdf_upload_endpoint(client, founder_auth):
    ok = client.post("/api/v1/agent/artifacts/pdf", headers=founder_auth["headers"],
                     files={"file": ("deck.pdf", make_pdf("Upload me"), "application/pdf")})
    assert ok.status_code == 201 and len(ok.json()["artifact_id"]) == 36
    bad = client.post("/api/v1/agent/artifacts/pdf", headers=founder_auth["headers"],
                      files={"file": ("x.pdf", b"MZ\x90\x00 not a pdf", "application/pdf")})
    assert bad.status_code == 422


def test_docker_socket_is_only_mounted_by_dev_only_profile():
    """The socket is root-equivalent: it may appear only in the opt-in `dev-sandbox` profile."""
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    services = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]
    for name, svc in services.items():
        mounts_socket = any("docker.sock" in str(v) for v in svc.get("volumes", []))
        if mounts_socket:
            assert svc.get("profiles") == ["dev-sandbox"], name
            env = svc.get("environment", [])
            assert "ENVIRONMENT=development" in [e.split("#")[0].strip() for e in env], name
    assert not any("docker.sock" in str(v) for v in services["worker"].get("volumes", []))
    dockerfile = (root / "Dockerfile").read_text().strip().splitlines()
    assert dockerfile[-1].startswith("FROM runtime AS production")  # default target has no docker CLI


def test_guest_memory_watchdog_ignores_parent_high_water_mark(tmp_path):
    """Linux keeps ru_maxrss across fork()+execve(): a guest spawned by a large parent must not
    report the parent's peak RSS and trip its own watchdog (regression for CI on ubuntu)."""
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    script = tmp_path / "big_parent.py"
    script.write_text(
        "import sys, json\n"
        f"sys.path.insert(0, {str(repo)!r})\n"
        "blob = bytearray(600 * 1024 * 1024)\n"
        "for i in range(0, len(blob), 4096):\n"
        "    blob[i] = 1  # touch every page so the parent's RSS really is ~600 MB\n"
        "from services.sandbox.runner import SandboxJob, SandboxLimits\n"
        "from services.sandbox.local_backend import LocalSubprocessBackend\n"
        "res = LocalSubprocessBackend().execute(SandboxJob(job='unit_economics', payload={'arpu_monthly': 50, "
        "'gross_margin_pct': 70, 'monthly_churn_pct': 3}), SandboxLimits(memory_mb=256))\n"
        "print(json.dumps({'ok': res.ok, 'code': res.error_code, 'rss': res.peak_rss_mb}))\n"
    )
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res["ok"] is True and res["code"] is None, res
    assert res["rss"] < 256, res


def test_vmhwm_parser():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "guest_entrypoint", Path(__file__).resolve().parents[1] / "sandbox" / "guest_entrypoint.py")
    src = spec.origin
    ns: dict = {}
    code = open(src).read()
    start = code.index("def _parse_vmhwm_mb")
    end = code.index("def _peak_rss_mb")
    exec(code[start:end], ns)  # noqa: S102 - pure function under test, no side effects
    parse = ns["_parse_vmhwm_mb"]
    assert parse("Name:\tpython\nVmPeak:\t 900000 kB\nVmHWM:\t   51200 kB\nVmRSS:\t 40000 kB\n") == 50.0
    assert parse("Name:\tpython\n") is None
