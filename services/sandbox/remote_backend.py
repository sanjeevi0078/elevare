"""
Remote Sandbox Runner client (`SANDBOX_BACKEND=remote`)
=======================================================
The production target in docs/SECURITY_POLICY.md: a separate Sandbox Runner service owns the container
runtime (Docker + gVisor `runsc`), and workers reach it over an authenticated internal RPC. A worker then
never holds the Docker socket. This module is the worker-side client. It plugs in behind `SandboxRunner`
as one more `SandboxBackend`, so callers do not change.

Wire contract (v1), one job per request:

    POST {SANDBOX_REMOTE_URL}/v1/jobs
    Authorization: Bearer <SANDBOX_REMOTE_TOKEN>
    {"job": "...", "payload": {...}, "limits": {timeout_seconds, memory_mb, cpus, pids_limit, max_output_bytes}}

    200 -> {"ok": bool, "job": "...", "result": {...} | null, "error_code": ... | null, "error_summary": ...,
            "exit_code": int | null, "elapsed_ms": float, "peak_rss_mb": float}

Fail-closed rules: this backend never raises and never returns ok=True unless the service returned a
well-formed ok=True result for the same job.
- The URL must pass the same air-gap guard as the model gateway, with public hosts never allowed: only
  loopback, RFC1918, Tailscale, or single-label internal hostnames, and never embedded credentials.
- Read timeout = job timeout + grace -> TIMEOUT. Connect/transport error, 5xx, 401/403 -> SANDBOX_UNAVAILABLE.
- 400/422 -> INVALID_JOB. Oversized, non-JSON, wrong-job or schema-invalid bodies -> SANDBOX_CRASHED.
- Redirects are never followed, and no host secret other than the bearer token leaves the worker.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, get_args

import httpx

from services.sandbox.runner import (
    SandboxConfigurationError,
    SandboxErrorCode,
    SandboxJob,
    SandboxLimits,
    SandboxResult,
    sanitize_sandbox_stderr,
)

REMOTE_TIMEOUT_GRACE_SECONDS = 5.0
CONNECT_TIMEOUT_SECONDS = 3.0
RESPONSE_ENVELOPE_BYTES = 64 * 1024  # JSON overhead allowed on top of the job's max_output_bytes
_ERROR_CODES = set(get_args(SandboxErrorCode))


class RemoteSandboxRunner:
    """`SandboxBackend` that executes jobs on the remote Sandbox Runner service."""

    name = "remote"

    def __init__(self, base_url: str, token: str, *, transport: Optional[httpx.BaseTransport] = None) -> None:
        from exceptions import RemoteLLMDisallowedError
        from services.model_gateway import validate_llm_base_url

        try:
            self.base_url = validate_llm_base_url(base_url, allow_remote_public=False)
        except RemoteLLMDisallowedError as exc:
            raise SandboxConfigurationError(f"SANDBOX_REMOTE_URL rejected by the air-gap guard: {exc.message}") from exc
        if not token:
            raise SandboxConfigurationError("SANDBOX_REMOTE_TOKEN is required for SANDBOX_BACKEND=remote")
        self._token = token
        self._transport = transport  # tests inject httpx.MockTransport

    def _fail(self, job: SandboxJob, code: SandboxErrorCode, summary: str, *, started: float,
              exit_code: Optional[int] = None) -> SandboxResult:
        return SandboxResult(ok=False, job=job.job, backend=self.name, error_code=code, exit_code=exit_code,
                             error_summary=sanitize_sandbox_stderr(summary)[:500] or code,
                             elapsed_ms=round((time.perf_counter() - started) * 1000.0, 2))

    def execute(self, job: SandboxJob, limits: SandboxLimits) -> SandboxResult:
        started = time.perf_counter()
        body = {"job": job.job, "payload": job.payload, "limits": limits.model_dump()}
        timeout = httpx.Timeout(limits.timeout_seconds + REMOTE_TIMEOUT_GRACE_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
        try:
            with httpx.Client(timeout=timeout, follow_redirects=False, transport=self._transport) as client:
                resp = client.post(f"{self.base_url}/v1/jobs", json=body,
                                   headers={"Authorization": f"Bearer {self._token}"})
        except httpx.TimeoutException:
            return self._fail(job, "TIMEOUT", f"remote sandbox did not answer within "
                              f"{limits.timeout_seconds + REMOTE_TIMEOUT_GRACE_SECONDS:g}s", started=started)
        except httpx.HTTPError as exc:
            return self._fail(job, "SANDBOX_UNAVAILABLE", f"remote sandbox unreachable: {type(exc).__name__}",
                              started=started)

        status = resp.status_code
        if status >= 500:
            return self._fail(job, "SANDBOX_UNAVAILABLE", f"remote sandbox returned HTTP {status}", started=started)
        if status in (401, 403):
            return self._fail(job, "SANDBOX_UNAVAILABLE", f"remote sandbox rejected credentials (HTTP {status})",
                              started=started)
        if status in (400, 422):
            return self._fail(job, "INVALID_JOB", f"remote sandbox rejected the job (HTTP {status})", started=started)
        if status != 200:
            return self._fail(job, "SANDBOX_CRASHED", f"unexpected HTTP {status} from remote sandbox", started=started)
        if len(resp.content) > limits.max_output_bytes + RESPONSE_ENVELOPE_BYTES:
            return self._fail(job, "OUTPUT_LIMIT", f"remote sandbox output exceeded {limits.max_output_bytes} bytes",
                              started=started)
        return self._parse(job, resp, started)

    def _parse(self, job: SandboxJob, resp: httpx.Response, started: float) -> SandboxResult:
        try:
            doc: Any = resp.json()
        except ValueError:
            return self._fail(job, "SANDBOX_CRASHED", "remote sandbox returned a non-JSON body", started=started)
        if not isinstance(doc, dict) or doc.get("job") != job.job or not isinstance(doc.get("ok"), bool):
            return self._fail(job, "SANDBOX_CRASHED", "remote sandbox returned a malformed or mismatched result",
                              started=started)
        ok = doc["ok"]
        result = doc.get("result")
        if ok and not isinstance(result, dict):
            return self._fail(job, "SANDBOX_CRASHED", "remote sandbox reported ok without a result object",
                              started=started)
        code = doc.get("error_code")
        if not ok and code not in _ERROR_CODES:
            code = "SANDBOX_CRASHED"
        fields: Dict[str, Any] = {
            "ok": ok, "job": job.job, "backend": self.name,
            "result": result if ok else None,
            "error_code": None if ok else code,
            "error_summary": sanitize_sandbox_stderr(str(doc.get("error_summary") or ""))[:500] or None,
            "exit_code": doc.get("exit_code") if isinstance(doc.get("exit_code"), int) else None,
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
            "peak_rss_mb": float(doc.get("peak_rss_mb") or 0.0) if isinstance(doc.get("peak_rss_mb"), (int, float))
            else 0.0,
        }
        try:
            return SandboxResult(**fields)
        except Exception:
            return self._fail(job, "SANDBOX_CRASHED", "remote sandbox result failed validation", started=started)
