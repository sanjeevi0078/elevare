"""
SandboxRunner interface (host side)
===================================
Callers (tools, ingestion, workers) depend ONLY on `SandboxRunner`; the backend is chosen by
`SANDBOX_BACKEND` and is swappable without touching callers:

- `docker`  : ephemeral container per job (`--network=none --read-only --cap-drop=ALL ...`),
              optionally under gVisor (`SANDBOX_DOCKER_RUNTIME=runsc`).
- `local`   : dev/test-only subprocess with rlimits + the guest's audit hook. Refused in production.
- `remote`  : client for the separate Sandbox Runner service (`SANDBOX_REMOTE_URL` + `SANDBOX_REMOTE_TOKEN`),
              see services/sandbox/remote_backend.py. Fails closed on timeout, 5xx and malformed replies.
- `disabled`: every job fails closed with SANDBOX_UNAVAILABLE.

Production target (docs/SECURITY_POLICY.md): a separate Sandbox Runner microservice owning the
container runtime; the worker talks to it over an authenticated RPC and never holds the Docker
socket. Its client is the `remote` backend.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Literal, Optional, Protocol

from pydantic import BaseModel, ConfigDict, Field

from contracts.tools import ToolErrorCode, sanitize_error_summary

GUEST_PATH = Path(__file__).resolve().parents[2] / "sandbox" / "guest_entrypoint.py"

SandboxJobName = Literal["unit_economics", "pdf_extract", "python", "self_test"]
SandboxErrorCode = Literal[
    "TIMEOUT",
    "MEMORY_LIMIT",
    "OUTPUT_LIMIT",
    "POLICY_VIOLATION",
    "JOB_ERROR",
    "INVALID_JOB",
    "SANDBOX_UNAVAILABLE",
    "SANDBOX_CRASHED",
]

SANDBOX_TO_TOOL_ERROR: Dict[str, ToolErrorCode] = {
    "TIMEOUT": ToolErrorCode.TIMEOUT,
    "MEMORY_LIMIT": ToolErrorCode.BUDGET_EXCEEDED,
    "OUTPUT_LIMIT": ToolErrorCode.BUDGET_EXCEEDED,
    "POLICY_VIOLATION": ToolErrorCode.POLICY_DENIED,
    "JOB_ERROR": ToolErrorCode.VALIDATION_ERROR,
    "INVALID_JOB": ToolErrorCode.VALIDATION_ERROR,
    "SANDBOX_UNAVAILABLE": ToolErrorCode.UPSTREAM_ERROR,
    "SANDBOX_CRASHED": ToolErrorCode.INTERNAL_ERROR,
}


class SandboxConfigurationError(RuntimeError):
    """Raised at startup / construction for an unsafe or unavailable sandbox configuration."""


class SandboxLimits(BaseModel):
    timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    memory_mb: int = Field(default=256, ge=64, le=4096)
    cpus: float = Field(default=0.5, gt=0.0, le=4.0)
    pids_limit: int = Field(default=64, ge=8, le=1024)
    max_output_bytes: int = Field(default=2_000_000, ge=1024, le=32_000_000)
    model_config = ConfigDict(frozen=True, extra="forbid")


class SandboxJob(BaseModel):
    job: SandboxJobName
    payload: Dict[str, Any] = Field(default_factory=dict)
    model_config = ConfigDict(extra="forbid")


class SandboxResult(BaseModel):
    ok: bool
    job: str
    backend: str
    result: Optional[Dict[str, Any]] = None
    error_code: Optional[SandboxErrorCode] = None
    error_summary: Optional[str] = Field(default=None, max_length=500)
    exit_code: Optional[int] = None
    elapsed_ms: float = 0.0
    peak_rss_mb: float = 0.0
    model_config = ConfigDict(extra="forbid")

    @property
    def tool_error_code(self) -> ToolErrorCode:
        return SANDBOX_TO_TOOL_ERROR.get(self.error_code or "", ToolErrorCode.INTERNAL_ERROR)


class SandboxBackend(Protocol):
    name: str

    def execute(self, job: SandboxJob, limits: SandboxLimits) -> SandboxResult: ...


_HOME = str(Path.home())


def sanitize_sandbox_stderr(text: str, *, scratch: Optional[str] = None) -> str:
    """Redact host paths and keep the actionable tail (<=500 chars, single line)."""
    cleaned = text or ""
    replacements = [(scratch, "<scratch>")] if scratch else []
    replacements += [
        (str(GUEST_PATH.parent), "<guest>"),
        (sys.prefix, "<python>"),
        (sys.base_prefix, "<python>"),
        (str(Path(__file__).resolve().parents[2]), "<app>"),
        (_HOME, "<home>"),
    ]
    for needle, repl in replacements:
        if needle:
            cleaned = cleaned.replace(needle, repl)
    cleaned = re.sub(r"/(?:private/)?(?:var|tmp)/[^\s'\"]+", "<tmp>", cleaned)
    cleaned = " ".join(cleaned.split())
    return sanitize_error_summary(cleaned[-500:]) if cleaned else ""


def parse_guest_output(
    stdout: bytes,
    *,
    job: SandboxJob,
    backend: str,
    exit_code: Optional[int],
    stderr: bytes,
    limits: SandboxLimits,
    scratch: Optional[str] = None,
    elapsed_ms: float = 0.0,
) -> SandboxResult:
    import json

    if len(stdout) > limits.max_output_bytes:
        return SandboxResult(
            ok=False, job=job.job, backend=backend, error_code="OUTPUT_LIMIT", exit_code=exit_code,
            error_summary=f"sandbox output exceeded {limits.max_output_bytes} bytes", elapsed_ms=elapsed_ms,
        )
    try:
        doc = json.loads(stdout.decode("utf-8")) if stdout.strip() else None
    except (UnicodeDecodeError, ValueError):
        doc = None
    if not isinstance(doc, dict):
        code = "MEMORY_LIMIT" if exit_code in (137, -9) else "SANDBOX_CRASHED"
        summary = sanitize_sandbox_stderr(stderr.decode("utf-8", "replace"), scratch=scratch) or (
            f"sandbox exited with code {exit_code} without a result"
        )
        return SandboxResult(ok=False, job=job.job, backend=backend, error_code=code, exit_code=exit_code,
                             error_summary=summary, elapsed_ms=elapsed_ms)
    stats = doc.get("stats") or {}
    error = doc.get("error")
    return SandboxResult(
        ok=bool(doc.get("ok")),
        job=job.job,
        backend=backend,
        result=doc.get("result") if doc.get("ok") else None,
        error_code=None if doc.get("ok") else (doc.get("error_code") or "JOB_ERROR"),
        error_summary=sanitize_sandbox_stderr(str(error), scratch=scratch) if error else None,
        exit_code=exit_code,
        elapsed_ms=elapsed_ms,
        peak_rss_mb=float(stats.get("peak_rss_mb") or 0.0),
    )


class DisabledBackend:
    name = "disabled"

    def execute(self, job: SandboxJob, limits: SandboxLimits) -> SandboxResult:
        return SandboxResult(ok=False, job=job.job, backend=self.name, error_code="SANDBOX_UNAVAILABLE",
                             error_summary="Code execution sandbox is disabled (SANDBOX_BACKEND=disabled).")


class SandboxRunner:
    """The only entry point callers use. Validates jobs, applies limits, never raises on job failure."""

    def __init__(self, backend: SandboxBackend, limits: Optional[SandboxLimits] = None) -> None:
        self.backend = backend
        self.limits = limits or SandboxLimits()

    @property
    def backend_name(self) -> str:
        return self.backend.name

    def run(self, job: str, payload: Optional[Dict[str, Any]] = None, *, timeout_seconds: Optional[float] = None) -> SandboxResult:
        try:
            spec = SandboxJob(job=job, payload=payload or {})  # type: ignore[arg-type]
        except Exception as exc:
            return SandboxResult(ok=False, job=str(job), backend=self.backend.name, error_code="INVALID_JOB",
                                 error_summary=sanitize_error_summary(str(exc)))
        limits = self.limits
        if timeout_seconds is not None:
            limits = limits.model_copy(update={"timeout_seconds": min(timeout_seconds, limits.timeout_seconds)})
        return self.backend.execute(spec, limits)

    async def run_async(self, job: str, payload: Optional[Dict[str, Any]] = None, *, timeout_seconds: Optional[float] = None) -> SandboxResult:
        return await asyncio.to_thread(self.run, job, payload, timeout_seconds=timeout_seconds)


def resolve_backend_name(settings: Any) -> str:
    choice = getattr(settings, "SANDBOX_BACKEND", "auto")
    if choice == "auto":
        return "docker" if settings.is_production else "local"
    return choice


def build_sandbox_runner(settings: Any = None) -> SandboxRunner:
    """Construct the runner for `settings`; fails closed on unsafe production configuration."""
    if settings is None:
        from config import settings as app_settings

        settings = app_settings
    name = resolve_backend_name(settings)
    limits = SandboxLimits(
        timeout_seconds=settings.SANDBOX_TIMEOUT_SECONDS,
        memory_mb=settings.SANDBOX_MEMORY_MB,
        cpus=settings.SANDBOX_CPUS,
        pids_limit=settings.SANDBOX_PIDS_LIMIT,
        max_output_bytes=settings.SANDBOX_MAX_OUTPUT_BYTES,
    )
    if name == "local":
        if settings.is_production or os.getenv("ENVIRONMENT", "").lower() == "production":
            raise SandboxConfigurationError("local sandbox backend is dev/test only and is refused in production")
        from services.sandbox.local_backend import LocalSubprocessBackend

        return SandboxRunner(LocalSubprocessBackend(), limits)
    if name == "docker":
        from services.sandbox.docker_backend import DockerSandboxBackend

        return SandboxRunner(
            DockerSandboxBackend(image=settings.SANDBOX_IMAGE, runtime=settings.SANDBOX_DOCKER_RUNTIME), limits
        )
    if name == "remote":
        from services.sandbox.remote_backend import RemoteSandboxRunner

        if not settings.SANDBOX_REMOTE_URL:
            raise SandboxConfigurationError("SANDBOX_BACKEND=remote requires SANDBOX_REMOTE_URL")
        return SandboxRunner(RemoteSandboxRunner(settings.SANDBOX_REMOTE_URL, settings.SANDBOX_REMOTE_TOKEN), limits)
    if name == "disabled":
        return SandboxRunner(DisabledBackend(), limits)
    raise SandboxConfigurationError(f"unknown SANDBOX_BACKEND {name!r}")


_RUNNER: Optional[SandboxRunner] = None


def get_sandbox_runner() -> SandboxRunner:
    global _RUNNER
    if _RUNNER is None:
        _RUNNER = build_sandbox_runner()
    return _RUNNER


def set_sandbox_runner(runner: Optional[SandboxRunner]) -> None:
    """Test hook: install (or clear with None) the process-wide runner."""
    global _RUNNER
    _RUNNER = runner
