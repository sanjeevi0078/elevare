#!/usr/bin/env python3
"""
Elevare sandbox guest (runs INSIDE the isolation boundary)
==========================================================
Standalone: stdlib only (+ `pypdf` for the `pdf_extract` job). It never imports Elevare code.

Protocol: one JSON object on stdin -> one JSON object on stdout (fd 1, written once).
    in : {"job": "<name>", "payload": {...}, "limits": {"memory_mb": 256}}
    out: {"ok": bool, "result": {...}|null, "error_code": str|null, "error": str|null,
          "stats": {"elapsed_ms": float, "peak_rss_mb": float}}

Defense in depth (the container / gVisor boundary is the real isolation; these layers make
the local dev backend fail closed too and catch escapes the boundary would also stop):
1. Job modules are imported BEFORE hardening; afterwards a PEP 578 audit hook denies
   network (socket.*), process creation (subprocess/os.exec*/os.fork/os.posix_spawn/os.system),
   native code loading (ctypes.*), file writes outside the scratch dir, file reads outside the
   Python installation + scratch dir, and imports of dangerous modules.
2. User-supplied code (`python`, `unit_economics.custom_metrics`) is AST-checked against an
   allowlist (no dunder access, no reflection builtins, allowlisted imports only) and runs with
   restricted builtins.
3. A watchdog thread enforces the memory limit where RLIMIT_AS is unavailable (macOS).
"""

from __future__ import annotations

import ast
import base64
import io
import json
import math
import os
import sys
import threading
import time

try:  # bound BEFORE hardening: `resource` is a blocked import afterwards
    import resource as _resource
except ImportError:  # pragma: no cover - non-POSIX
    _resource = None

MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_CAPTURED_STDOUT = 10_000
MEMORY_EXIT_CODE = 137

_REAL_STDOUT_FD = 1
_WRITE_LOCK = threading.Lock()
_EMITTED = False
_STARTED = time.perf_counter()


class SandboxPolicyViolation(PermissionError):
    """Raised by the audit hook / AST guard when the guest attempts a forbidden action."""


# =============================================================================
# OUTPUT
# =============================================================================


# Linux keeps ru_maxrss across fork()+execve(), so a guest spawned by a large parent (e.g. a
# 550 MB pytest or API worker) would report the PARENT's high-water mark and trip its own memory
# watchdog at start-up. VmHWM in /proc/self/status belongs to this process's address space, which
# execve() creates fresh. The file is opened once BEFORE the audit-hook hardening is installed and
# then re-read with os.pread (reading an already-open fd raises no `open` audit event).
_STATUS_FD = None


def _open_rss_probe() -> None:
    global _STATUS_FD
    if sys.platform.startswith("linux") and _STATUS_FD is None:
        try:
            _STATUS_FD = os.open("/proc/self/status", os.O_RDONLY)
        except OSError:
            _STATUS_FD = None


def _parse_vmhwm_mb(status_text: str):
    for line in status_text.splitlines():
        if line.startswith("VmHWM:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return round(int(parts[1]) / 1024, 1)  # kB -> MB
    return None


def _peak_rss_mb() -> float:
    if _STATUS_FD is not None:
        try:
            mb = _parse_vmhwm_mb(os.pread(_STATUS_FD, 8192, 0).decode("ascii", "replace"))
            if mb is not None:
                return mb
        except OSError:
            pass
    if _resource is None:
        return 0.0
    try:
        peak = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss
        return round(peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024, 1)
    except Exception:
        return 0.0


def _emit(ok: bool, result=None, error_code=None, error=None) -> None:
    global _EMITTED
    with _WRITE_LOCK:
        if _EMITTED:
            return
        _EMITTED = True
        doc = {
            "ok": ok,
            "result": result,
            "error_code": error_code,
            "error": (str(error)[:500] if error is not None else None),
            "stats": {
                "elapsed_ms": round((time.perf_counter() - _STARTED) * 1000.0, 2),
                "peak_rss_mb": _peak_rss_mb(),
            },
        }
        data = json.dumps(doc, ensure_ascii=False, allow_nan=False, default=str).encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(_REAL_STDOUT_FD, view)
            view = view[written:]


# =============================================================================
# MEMORY WATCHDOG
# =============================================================================


def _apply_memory_limit(memory_mb: int) -> None:
    limit = int(memory_mb) * 1024 * 1024
    try:
        _resource.setrlimit(_resource.RLIMIT_AS, (limit * 4, limit * 4))  # address space >> RSS
    except Exception:
        pass  # macOS: RLIMIT_AS not settable; the watchdog below still enforces RSS

    def _watch() -> None:
        while True:
            if _peak_rss_mb() > memory_mb:
                _emit(False, error_code="MEMORY_LIMIT", error=f"memory limit of {memory_mb} MB exceeded")
                os._exit(MEMORY_EXIT_CODE)
            time.sleep(0.01)

    threading.Thread(target=_watch, name="sandbox-memory-watchdog", daemon=True).start()


# =============================================================================
# AUDIT HOOK (PEP 578)
# =============================================================================

BLOCKED_EVENT_PREFIXES = (
    "socket.",
    "subprocess.",
    "os.exec",
    "os.spawn",
    "os.posix_spawn",
    "os.fork",
    "os.forkpty",
    "os.system",
    "os.kill",
    "os.killpg",
    "os.chdir",
    "ctypes.",
    "urllib.",
    "http.client.",
    "ftplib.",
    "smtplib.",
    "poplib.",
    "imaplib.",
    "nntplib.",
    "telnetlib.",
    "webbrowser.",
    "pty.",
    "winreg.",
    "_winapi.",
)
BLOCKED_IMPORTS = {
    "socket", "_socket", "ssl", "_ssl", "select", "selectors", "subprocess", "_posixsubprocess",
    "multiprocessing", "_multiprocessing", "ctypes", "_ctypes", "pty", "fcntl", "termios",
    "urllib", "http", "ftplib", "smtplib", "asyncio", "signal", "mmap", "resource", "pickle",
    "shutil", "tempfile", "importlib", "runpy", "code", "codeop", "gc", "inspect",
}
PATH_MUTATION_EVENTS = {
    "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.symlink",
    "os.link", "os.truncate", "os.utime", "os.chflags", "os.lchflags", "os.mkfifo", "os.mknod",
    "shutil.rmtree", "shutil.move", "shutil.copyfile",
}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


class _Hardening:
    def __init__(self, scratch_dir: str) -> None:
        self.scratch = os.path.realpath(scratch_dir)
        roots = {sys.prefix, sys.base_prefix, sys.exec_prefix}
        roots.update(p for p in sys.path if p and os.path.isdir(p))
        self.read_roots = tuple(sorted({os.path.realpath(r) for r in roots}))
        self.active = False
        self._guard = threading.local()

    @staticmethod
    def _within(path: str, root: str) -> bool:
        return path == root or path.startswith(root.rstrip(os.sep) + os.sep)

    def _deny(self, what: str) -> None:
        raise SandboxPolicyViolation(f"sandbox policy violation: {what}")

    def hook(self, event: str, args) -> None:
        if not self.active or getattr(self._guard, "busy", False):
            return
        self._guard.busy = True
        try:
            if event.startswith(BLOCKED_EVENT_PREFIXES):
                self._deny(event)
            if event == "import":
                top = str(args[0]).split(".", 1)[0]
                if top in BLOCKED_IMPORTS:
                    self._deny(f"import {args[0]}")
            elif event == "open":
                self._check_open(args)
            elif event in PATH_MUTATION_EVENTS:
                target = args[0] if args else None
                if not isinstance(target, str) or not self._within(os.path.realpath(target), self.scratch):
                    self._deny(f"{event} outside scratch")
        finally:
            self._guard.busy = False

    def _check_open(self, args) -> None:
        path, mode, flags = (list(args) + [None, None, None])[:3]
        if isinstance(path, int):
            return  # already-open descriptor; creating new ones is what we police
        if isinstance(path, bytes):
            path = path.decode("utf-8", "replace")
        if not isinstance(path, str):
            self._deny("open of non-path object")
        real = os.path.realpath(path)
        writing = False
        if isinstance(mode, str):
            writing = any(c in mode for c in "wax+")
        if isinstance(flags, int) and flags & _WRITE_FLAGS:
            writing = True
        if self._within(real, self.scratch):
            return
        if writing:
            self._deny("write outside scratch")
        if not any(self._within(real, root) for root in self.read_roots):
            self._deny("read outside sandbox roots")


# =============================================================================
# AST GUARD + RESTRICTED EXECUTION
# =============================================================================

PYTHON_IMPORT_ALLOWLIST = {"math", "statistics", "json", "decimal", "fractions", "itertools", "functools", "re", "datetime"}
FORBIDDEN_NAMES = {
    "eval", "exec", "compile", "open", "__import__", "globals", "locals", "vars", "getattr",
    "setattr", "delattr", "input", "breakpoint", "memoryview", "type", "object", "help", "exit",
    "quit", "classmethod", "staticmethod", "property", "super", "__builtins__", "__loader__", "__spec__",
}
SAFE_BUILTIN_NAMES = (
    "abs", "all", "any", "bool", "dict", "divmod", "enumerate", "filter", "float", "frozenset",
    "int", "isinstance", "len", "list", "map", "max", "min", "pow", "print", "range", "reversed",
    "round", "set", "sorted", "str", "sum", "tuple", "zip", "True", "False", "None",
    "ArithmeticError", "Exception", "KeyError", "IndexError", "OverflowError", "TypeError",
    "ValueError", "ZeroDivisionError", "StopIteration",
)
EXPR_FUNCS = {"min": min, "max": max, "abs": abs, "round": round, "sqrt": math.sqrt, "log": math.log, "exp": math.exp}
EXPR_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call, ast.Name,
    ast.Load, ast.Constant, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.USub, ast.UAdd, ast.And, ast.Or, ast.Not, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq,
)


def _ast_reject(why: str) -> None:
    raise SandboxPolicyViolation(f"code rejected: {why}")


def check_python_source(source: str) -> ast.Module:
    tree = ast.parse(source, mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for mod in mods:
                if mod.split(".", 1)[0] not in PYTHON_IMPORT_ALLOWLIST:
                    _ast_reject(f"import of {mod!r} is not allowed")
            if isinstance(node, ast.ImportFrom) and node.level:
                _ast_reject("relative import")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            _ast_reject(f"access to private attribute {node.attr!r}")
        elif isinstance(node, ast.Name) and (node.id in FORBIDDEN_NAMES or node.id.startswith("__")):
            _ast_reject(f"use of {node.id!r}")
        elif isinstance(node, (ast.Global, ast.Nonlocal, ast.AsyncFunctionDef, ast.Await)):
            _ast_reject(type(node).__name__)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value:
            _ast_reject("dunder string literal")
    return tree


def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name.split(".", 1)[0] not in PYTHON_IMPORT_ALLOWLIST:
        raise SandboxPolicyViolation(f"import {name}")
    return __import__(name, globals, locals, fromlist, level)


def _safe_builtins() -> dict:
    import builtins

    safe = {n: getattr(builtins, n) for n in SAFE_BUILTIN_NAMES if hasattr(builtins, n)}
    safe["__import__"] = _guarded_import
    return safe


def eval_expression(expr: str, variables: dict) -> float:
    if len(expr) > 200:
        _ast_reject("expression longer than 200 characters")
    tree = ast.parse(expr, mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, EXPR_NODES):
            _ast_reject(f"{type(node).__name__} is not allowed in formulas")
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id in EXPR_FUNCS):
            _ast_reject("only min/max/abs/round/sqrt/log/exp calls are allowed")
        if isinstance(node, ast.Name) and node.id not in variables and node.id not in EXPR_FUNCS:
            _ast_reject(f"unknown variable {node.id!r}")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            _ast_reject("only numeric constants are allowed")
    env = {"__builtins__": {}}
    env.update(EXPR_FUNCS)
    env.update({k: v for k, v in variables.items() if v is not None})
    value = eval(compile(tree, "<formula>", "eval"), env, {})
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("formula must evaluate to a finite number")
    return round(float(value), 4)


# =============================================================================
# JOBS
# =============================================================================


def _num(payload: dict, key: str, default=None):
    value = payload.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    return float(value)


def job_unit_economics(payload: dict) -> dict:
    arpu = _num(payload, "arpu_monthly")
    gm = _num(payload, "gross_margin_pct") / 100.0
    churn = _num(payload, "monthly_churn_pct") / 100.0
    cac = _num(payload, "cac", 0.0)
    cash = _num(payload, "cash_on_hand", 0.0)
    burn = _num(payload, "monthly_net_burn", 0.0)
    customers = _num(payload, "total_addressable_customers")
    sam_pct = _num(payload, "serviceable_pct", 100.0)
    som_pct = _num(payload, "obtainable_pct", 1.0)

    lifetime = min(120.0, 1.0 / churn)
    contribution = arpu * gm
    ltv = contribution * lifetime
    ltv_to_cac = ltv / cac if cac > 0 else None
    payback = cac / contribution if contribution > 0 and cac > 0 else (0.0 if cac == 0 else None)
    runway = cash / burn if burn > 0 else None
    tam = customers * arpu * 12.0 if customers else None
    sam = tam * sam_pct / 100.0 if tam is not None else None
    som = sam * som_pct / 100.0 if sam is not None else None

    flags = []
    if ltv_to_cac is not None and ltv_to_cac < 3.0:
        flags.append("ltv_to_cac_below_3")
    if payback is not None and payback > 12.0:
        flags.append("cac_payback_over_12_months")
    if runway is not None and runway < 6.0:
        flags.append("runway_under_6_months")
    elif runway is not None and runway < 12.0:
        flags.append("runway_under_12_months")
    if churn > 0.05:
        flags.append("monthly_churn_over_5pct")
    if gm < 0.5:
        flags.append("gross_margin_under_50pct")

    r2 = lambda v: None if v is None else round(v, 2)
    metrics = {
        "customer_lifetime_months": r2(lifetime),
        "monthly_contribution_per_customer": r2(contribution),
        "ltv": r2(ltv),
        "ltv_to_cac": r2(ltv_to_cac),
        "cac_payback_months": r2(payback),
        "runway_months": r2(runway),
        "tam_annual_revenue": r2(tam),
        "sam_annual_revenue": r2(sam),
        "som_annual_revenue": r2(som),
    }
    custom = {}
    variables = {**metrics, "arpu_monthly": arpu, "gross_margin": gm, "monthly_churn": churn, "cac": cac,
                 "cash_on_hand": cash, "monthly_net_burn": burn}
    formulas = payload.get("custom_metrics") or {}
    if not isinstance(formulas, dict) or len(formulas) > 5:
        raise ValueError("custom_metrics must be an object with at most 5 formulas")
    for name, expr in formulas.items():
        if not isinstance(name, str) or not name.isidentifier() or not isinstance(expr, str):
            raise ValueError("custom metric names must be identifiers and formulas strings")
        custom[name] = eval_expression(expr, variables)
    return {**metrics, "custom_metrics": custom, "health_flags": flags}


def job_pdf_extract(payload: dict, scratch: str) -> dict:
    from pypdf import PdfReader  # pre-imported before hardening

    data = base64.b64decode(payload["content_b64"], validate=True)
    max_pages = int(payload.get("max_pages", 200))
    max_chars = int(payload.get("max_chars", 1_000_000))
    reader = PdfReader(io.BytesIO(data))
    total = len(reader.pages)
    parts, used, truncated = [], 0, total > max_pages
    for page_num, page in enumerate(reader.pages[:max_pages]):
        text = page.extract_text() or ""
        if not text:
            continue
        block = f"[Page {page_num + 1}]\n{text}"
        if used + len(block) > max_chars:
            parts.append(block[: max(0, max_chars - used)])
            truncated = True
            break
        parts.append(block)
        used += len(block) + 2
    return {"page_count": total, "pages_extracted": min(total, max_pages), "text": "\n\n".join(parts), "truncated": truncated}


def job_python(payload: dict) -> dict:
    source = payload.get("source")
    if not isinstance(source, str) or len(source) > 20_000:
        raise ValueError("source must be a string of at most 20000 characters")
    tree = check_python_source(source)
    env = {"__builtins__": _safe_builtins(), "inputs": payload.get("inputs") or {}}
    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        exec(compile(tree, "<sandbox>", "exec"), env, env)
    finally:
        sys.stdout = real_stdout
    result = env.get("result")
    json.dumps(result, allow_nan=False)  # must be JSON-serialisable
    return {"result": result, "stdout": captured.getvalue()[:MAX_CAPTURED_STDOUT]}


def job_self_test(scratch: str) -> dict:
    """Probe each isolation layer from inside the boundary; True means the attempt was blocked."""
    import socket

    def blocked(fn) -> bool:
        try:
            fn()
            return False
        except PermissionError:
            return True
        except OSError:
            return True  # e.g. --network=none: no route; still blocked

    outside = os.path.join(os.path.dirname(scratch.rstrip(os.sep)) or "/", "elevare_sandbox_escape_probe")
    return {
        "env_keys": sorted(os.environ),
        "cwd_is_scratch": os.path.realpath(os.getcwd()) == os.path.realpath(scratch),
        "uid": os.getuid() if hasattr(os, "getuid") else None,
        "network_blocked": blocked(lambda: socket.create_connection(("1.1.1.1", 53), timeout=1)),
        "dns_blocked": blocked(lambda: socket.getaddrinfo("example.com", 443)),
        "subprocess_blocked": blocked(lambda: os.system("true")),
        "fork_blocked": blocked(lambda: os.fork()),
        "write_outside_scratch_blocked": blocked(lambda: open(outside, "w").close()),
        "read_etc_passwd_blocked": blocked(lambda: open("/etc/passwd").read(1)),
        "import_ctypes_blocked": blocked(lambda: __import__("ctypes")),
        "scratch_write_allowed": not blocked(lambda: open(os.path.join(scratch, "ok.txt"), "w").write("ok")),
    }


PREIMPORTS = {"pdf_extract": ("pypdf", "pypdf.filters"), "self_test": ("socket",)}

# One-page PDF parsed BEFORE hardening so pypdf's lazy imports (pypdf.filters pulls in
# `subprocess` at module level for its optional JBIG2 decoder) load while imports are still
# allowed. Loading the module is harmless: every process spawn is still denied by the
# subprocess./os.exec/os.posix_spawn audit events once hardening is active.
_WARMUP_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 10 10]/Contents 4 0 R"
    b"/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
    b"4 0 obj<</Length 24>>stream\nBT /F1 1 Tf (w) Tj ET\nendstream endobj\n"
    b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)


def _warm_up(job: str) -> None:
    if job == "pdf_extract":
        import logging

        from pypdf import PdfReader

        logging.getLogger("pypdf").setLevel(logging.CRITICAL)  # warm-up PDF has no xref table
        for page in PdfReader(io.BytesIO(_WARMUP_PDF), strict=False).pages:
            page.extract_text()
JOBS = {"unit_economics", "pdf_extract", "python", "self_test"}


def main() -> int:
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        _emit(False, error_code="INVALID_JOB", error="job payload too large")
        return 2
    try:
        doc = json.loads(raw.decode("utf-8"))
        job = doc["job"]
        payload = doc.get("payload") or {}
        limits = doc.get("limits") or {}
        if job not in JOBS or not isinstance(payload, dict):
            raise ValueError(f"unknown job {job!r}")
    except Exception as exc:
        _emit(False, error_code="INVALID_JOB", error=f"invalid job document: {exc}")
        return 2

    scratch = os.getcwd()
    _open_rss_probe()
    if limits.get("memory_mb"):
        _apply_memory_limit(int(limits["memory_mb"]))
    for mod in PREIMPORTS.get(job, ()):
        try:
            __import__(mod)
        except ImportError as exc:
            _emit(False, error_code="JOB_ERROR", error=f"dependency unavailable in sandbox image: {exc}")
            return 2
    try:
        _warm_up(job)
    except Exception as exc:
        print(f"warm-up failed: {type(exc).__name__}", file=sys.stderr)

    hardening = _Hardening(scratch)
    sys.addaudithook(hardening.hook)
    hardening.active = True

    try:
        if job == "unit_economics":
            result = job_unit_economics(payload)
        elif job == "pdf_extract":
            result = job_pdf_extract(payload, scratch)
        elif job == "python":
            result = job_python(payload)
        else:
            result = job_self_test(scratch)
        _emit(True, result=result)
        return 0
    except SandboxPolicyViolation as exc:
        _emit(False, error_code="POLICY_VIOLATION", error=str(exc))
        return 3
    except RecursionError:
        _emit(False, error_code="JOB_ERROR", error="recursion limit exceeded")
        return 4
    except MemoryError:
        _emit(False, error_code="MEMORY_LIMIT", error="memory limit exceeded")
        return MEMORY_EXIT_CODE
    except Exception as exc:
        _emit(False, error_code="JOB_ERROR", error=f"{type(exc).__name__}: {exc}")
        return 4


if __name__ == "__main__":
    sys.exit(main())
