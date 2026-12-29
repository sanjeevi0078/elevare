"""
Docker sandbox backend: one ephemeral, locked-down container per job
====================================================================
Container flags (see `build_command`): no network, read-only rootfs, 16 MB noexec tmpfs as
the only writable path, all capabilities dropped, no-new-privileges, nobody:nogroup user,
memory == memory+swap (no swap), CPU quota, pids limit, fd/file-size ulimits, no logs.
Set `SANDBOX_DOCKER_RUNTIME=runsc` to run under gVisor (user-space kernel).

Access to the Docker daemon is itself root-equivalent; docker-compose mounts the socket
ONLY under the explicit `dev-sandbox` profile. Production runs this backend inside a
separate Sandbox Runner service (docs/SECURITY_POLICY.md), never in the agent worker.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from typing import List, Optional

from services.sandbox.runner import (
    SandboxJob,
    SandboxLimits,
    SandboxResult,
    parse_guest_output,
)

DOCKER_STARTUP_GRACE_SECONDS = 5.0


class DockerSandboxBackend:
    name = "docker"

    def __init__(self, image: str, runtime: Optional[str] = None, docker_bin: str = "docker") -> None:
        self.image = image
        self.runtime = runtime
        self.docker_bin = docker_bin

    def build_command(self, container_name: str, limits: SandboxLimits) -> List[str]:
        cmd = [
            self.docker_bin, "run", "--rm", "-i",
            "--name", container_name,
            "--network=none",
            "--read-only",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m",
            "--workdir=/tmp",
            f"--memory={limits.memory_mb}m",
            f"--memory-swap={limits.memory_mb}m",
            f"--cpus={limits.cpus:g}",
            f"--pids-limit={limits.pids_limit}",
            "--ulimit=nofile=64:64",
            "--ulimit=fsize=16777216:16777216",
            "--ulimit=core=0:0",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--ipc=none",
            "--log-driver=none",
            "--env=PYTHONHASHSEED=0",
        ]
        if self.runtime:
            cmd.append(f"--runtime={self.runtime}")
        cmd.append(self.image)
        return cmd

    def available(self) -> bool:
        try:
            out = subprocess.run(
                [self.docker_bin, "version", "--format", "{{.Server.Version}}"],
                capture_output=True, timeout=5, check=False,
            )
            return out.returncode == 0 and bool(out.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _kill(self, name: str) -> None:
        try:
            subprocess.run([self.docker_bin, "kill", name], capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def execute(self, job: SandboxJob, limits: SandboxLimits) -> SandboxResult:
        name = f"elevare-sbx-{uuid.uuid4().hex[:16]}"
        doc = json.dumps({"job": job.job, "payload": job.payload, "limits": {"memory_mb": limits.memory_mb}})
        started = time.perf_counter()
        try:
            proc = subprocess.Popen(
                self.build_command(name, limits),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
            )
        except OSError as exc:
            return SandboxResult(ok=False, job=job.job, backend=self.name, error_code="SANDBOX_UNAVAILABLE",
                                 error_summary=f"docker CLI unavailable: {exc.strerror}")
        try:
            stdout, stderr = proc.communicate(
                doc.encode("utf-8"), timeout=limits.timeout_seconds + DOCKER_STARTUP_GRACE_SECONDS
            )
        except subprocess.TimeoutExpired:
            self._kill(name)
            proc.kill()
            proc.communicate()
            return SandboxResult(
                ok=False, job=job.job, backend=self.name, error_code="TIMEOUT", exit_code=proc.returncode,
                error_summary=f"sandbox container exceeded {limits.timeout_seconds:g}s and was killed",
                elapsed_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
        if proc.returncode == 125 and not stdout:  # docker daemon / image error, not the guest
            return SandboxResult(ok=False, job=job.job, backend=self.name, error_code="SANDBOX_UNAVAILABLE",
                                 exit_code=125, error_summary="docker could not start the sandbox container")
        return parse_guest_output(
            stdout, job=job, backend=self.name, exit_code=proc.returncode, stderr=stderr, limits=limits,
            elapsed_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )
