"""
Local subprocess sandbox backend: DEV / TEST ONLY
=================================================
Runs the guest with `python -I` in a fresh scratch directory, an allowlisted environment
(no secrets inherited), its own session/process group (killed as a group on timeout), and
POSIX rlimits (CPU, file size, open files; address space where the OS honours it).

This is defense in depth, NOT an isolation boundary: the guest shares the host kernel,
user, and network namespace, and relies on the in-guest audit hook to deny network,
process creation, and out-of-scratch file access. `build_sandbox_runner` refuses this
backend when ENVIRONMENT=production.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from services.sandbox.runner import (
    GUEST_PATH,
    SandboxJob,
    SandboxLimits,
    SandboxResult,
    parse_guest_output,
)

SAFE_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1"}


def _preexec(limits: SandboxLimits):  # pragma: no cover - runs in the child
    def apply() -> None:
        import resource

        cpu = int(limits.timeout_seconds) + 1
        for res, value in (
            (resource.RLIMIT_CPU, (cpu, cpu)),
            (resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024)),
            (resource.RLIMIT_NOFILE, (64, 64)),
            (resource.RLIMIT_CORE, (0, 0)),
        ):
            try:
                resource.setrlimit(res, value)
            except (ValueError, OSError):
                pass

    return apply


class LocalSubprocessBackend:
    name = "local"

    def __init__(self, python_executable: str | None = None) -> None:
        self.python = python_executable or sys.executable

    def execute(self, job: SandboxJob, limits: SandboxLimits) -> SandboxResult:
        scratch = os.path.realpath(tempfile.mkdtemp(prefix="elevare-sbx-"))
        doc = json.dumps({"job": job.job, "payload": job.payload, "limits": {"memory_mb": limits.memory_mb}})
        started = time.perf_counter()
        try:
            proc = subprocess.Popen(
                [self.python, "-I", "-B", str(GUEST_PATH)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=scratch,
                env=dict(SAFE_ENV),
                start_new_session=True,
                preexec_fn=_preexec(limits) if os.name == "posix" else None,
                close_fds=True,
            )
            try:
                stdout, stderr = proc.communicate(doc.encode("utf-8"), timeout=limits.timeout_seconds)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
                return SandboxResult(
                    ok=False, job=job.job, backend=self.name, error_code="TIMEOUT", exit_code=proc.returncode,
                    error_summary=f"sandbox job exceeded {limits.timeout_seconds:g}s wall-clock limit and was killed",
                    elapsed_ms=round((time.perf_counter() - started) * 1000.0, 2),
                )
            return parse_guest_output(
                stdout, job=job, backend=self.name, exit_code=proc.returncode, stderr=stderr, limits=limits,
                scratch=scratch, elapsed_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
        except OSError as exc:
            return SandboxResult(ok=False, job=job.job, backend=self.name, error_code="SANDBOX_UNAVAILABLE",
                                 error_summary=f"could not start sandbox process: {exc.strerror}")
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
