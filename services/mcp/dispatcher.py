"""
MCP method dispatcher (Sprint 6)
================================
Transport-agnostic: `api/mcp.py` (production Streamable HTTP) and `mcp_server.py` (dev-only
stdio shim) both call `McpDispatcher.handle_request`. Callers have ALREADY authenticated the
principal; this layer never trusts identity from the message.

`tools/call` has exactly one execution path:
    _meta parsing -> CallerContext(node="mcp_gateway") -> services.tool_interceptor.guarded_tool_call
    (PolicyEngine + append-only policy_decisions + McpApprovalBridge HITL + IdempotencyLedger)
Raw tool functions are never invoked from here.

Tool outcomes (denials included) are `CallToolResult`s with `isError`, so every attempt is
audited and visible to the model; JSON-RPC errors are reserved for protocol faults.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any, Callable, Dict, Optional

from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from sqlalchemy.orm import Session

from contracts.policy import PolicyDecision, PolicyRequest
from contracts.tools import (
    TOOL_REGISTRY,
    ToolErrorCode,
    ToolRiskTier,
    sanitize_error_summary,
)
from observability.telemetry import get_telemetry
from security import Principal
from services.mcp.approval_bridge import (
    DECISION_ENDPOINT,
    McpApprovalBridge,
    McpApprovalConflict,
    McpApprovalPending,
)
from services.mcp.protocol import (
    SERVER_INSTRUCTIONS,
    JsonRpcErrorCode,
    McpProtocolError,
    RequestId,
    error_response,
    negotiate_protocol_version,
    result_response,
    server_info,
)
from services.mcp.tool_catalog import MCP_NODE, list_tools_for
from services.policy_engine import (
    PolicyConfigurationError,
    PolicyEngine,
    args_sha256,
    get_policy_engine,
)
from services.tool_interceptor import (
    CallerContext,
    Executor,
    InterceptedCall,
    PolicyAuditStore,
    guarded_tool_call,
)

logger = logging.getLogger(__name__)

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
CONFLICT_RULES = {"idempotency_conflict", "approval_hash_mismatch", "ledger_conflict"}
ExecutorFactory = Callable[[str, CallerContext], Executor]


def _parse_meta(params: Dict[str, Any]) -> Dict[str, Optional[str]]:
    meta = params.get("_meta")
    if meta is None:
        return {"run_id": None, "idempotency_key": None, "traceparent": None}
    if not isinstance(meta, dict):
        raise McpProtocolError(JsonRpcErrorCode.INVALID_PARAMS, "_meta must be an object")
    out: Dict[str, Optional[str]] = {}
    for field, limit in (("run_id", 64), ("idempotency_key", 128), ("traceparent", 128)):
        value = meta.get(field)
        if value is not None and (not isinstance(value, str) or not value or len(value) > limit):
            raise McpProtocolError(JsonRpcErrorCode.INVALID_PARAMS, f"_meta.{field} must be a non-empty string")
        out[field] = value
    if out["run_id"] is not None and not UUID_RE.match(out["run_id"]):
        raise McpProtocolError(JsonRpcErrorCode.INVALID_PARAMS, "_meta.run_id must be a UUID")
    return out


def _trace_context(traceparent: Optional[str]):
    if not traceparent:
        return None
    return TraceContextTextMapPropagator().extract({"traceparent": traceparent})  # malformed -> empty ctx


class McpDispatcher:
    def __init__(self, *, engine: Optional[PolicyEngine] = None,
                 session_factory: Optional[Callable[[], Session]] = None,
                 executor_factory: Optional[ExecutorFactory] = None) -> None:
        self._engine = engine
        if session_factory is None:
            from db.database import SessionLocal

            session_factory = SessionLocal
        self.session_factory = session_factory
        self.executor_factory = executor_factory

    @property
    def engine(self) -> PolicyEngine:
        return self._engine or get_policy_engine()

    # ------------------------------------------------------------------ entry point

    async def handle_request(self, msg: Dict[str, Any], principal: Principal, *, protocol_version: str,
                             http_traceparent: Optional[str] = None) -> Dict[str, Any]:
        rid: RequestId = msg["id"]
        method: str = msg["method"]
        params: Dict[str, Any] = msg.get("params") or {}
        meta_tp = params.get("_meta", {}).get("traceparent") if isinstance(params.get("_meta"), dict) else None
        parent = _trace_context(meta_tp if isinstance(meta_tp, str) else http_traceparent)
        tracer = get_telemetry().tracer
        with tracer.start_as_current_span(f"mcp.{method}", context=parent, kind=SpanKind.SERVER) as span:
            span.set_attribute("rpc.system", "jsonrpc")
            span.set_attribute("rpc.method", method)
            span.set_attribute("jsonrpc.request.id", str(rid))
            span.set_attribute("mcp.protocol_version", protocol_version)
            span.set_attribute("tenant_id", principal.tenant_id)
            span.set_attribute("enduser.role", principal.role)
            try:
                if method == "initialize":
                    result = self._initialize(params)
                elif method == "ping":
                    result = {}
                elif method == "tools/list":
                    result = self._tools_list(principal)
                elif method == "tools/call":
                    result = await self._tools_call(params, principal, span)
                else:
                    raise McpProtocolError(JsonRpcErrorCode.METHOD_NOT_FOUND, f"method {method!r} is not supported")
                return result_response(rid, result)
            except McpProtocolError as exc:
                span.set_status(Status(StatusCode.ERROR, exc.message))
                span.set_attribute("mcp.error_code", int(exc.code))
                return error_response(rid, exc.code, exc.message, exc.data)
            except PolicyConfigurationError as exc:
                span.set_status(Status(StatusCode.ERROR, "policy unavailable"))
                logger.error("MCP: policy unavailable: %s", exc)
                return error_response(rid, JsonRpcErrorCode.INTERNAL_ERROR, "tool policy unavailable (fail closed)")
            except Exception as exc:  # never leak internals over the wire
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                logger.exception("MCP %s failed", method)
                return error_response(rid, JsonRpcErrorCode.INTERNAL_ERROR, "internal error")

    # ------------------------------------------------------------------ methods

    @staticmethod
    def _initialize(params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": server_info(),
            "instructions": SERVER_INSTRUCTIONS,
        }

    def _tools_list(self, principal: Principal) -> Dict[str, Any]:
        return {"tools": list_tools_for(self.engine, principal.role)}

    async def _tools_call(self, params: Dict[str, Any], principal: Principal, span: Any) -> Dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name or len(name) > 100:
            raise McpProtocolError(JsonRpcErrorCode.INVALID_PARAMS, "params.name must be a tool name")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise McpProtocolError(JsonRpcErrorCode.INVALID_PARAMS, "params.arguments must be an object")
        meta = _parse_meta(params)
        span.set_attribute("mcp.tool.name", name)

        spec = TOOL_REGISTRY.get(name)
        tier2 = spec is not None and spec.annotations.risk_tier == ToolRiskTier.EXTERNAL_MUTATING
        run_id = meta["run_id"] or (None if tier2 else str(uuid.uuid4()))
        ctx = CallerContext(tenant_id=principal.tenant_id, actor_role=principal.role, actor_id=principal.user_id,
                            run_id=run_id, node=MCP_NODE, hitl_enabled=True)
        args = dict(arguments)
        if tier2 and meta["idempotency_key"] is not None:
            supplied = args.get("idempotency_key")
            if supplied is None:
                args["idempotency_key"] = meta["idempotency_key"]
            elif supplied != meta["idempotency_key"]:
                decision = self._audit_gateway_denial(
                    ctx, name, args, "meta_key_mismatch",
                    "arguments.idempotency_key differs from _meta.idempotency_key",
                )
                return self._result(name, ok=False, code="POLICY_DENIED", message=decision.summary(),
                                    decision=decision, idempotency_key=supplied, span=span)

        bridge = McpApprovalBridge(tenant_id=principal.tenant_id, actor_id=principal.user_id,
                                   mcp_run_id=run_id or "", session_factory=self.session_factory)
        executor = self.executor_factory(name, ctx) if self.executor_factory else None
        started = time.perf_counter()
        try:
            call = await guarded_tool_call(ctx, name, args, executor, engine=self._engine,
                                           session_factory=self.session_factory, interrupt_fn=bridge)
        except McpApprovalPending as pending:
            decision = self._keyed_decision(ctx, name, args)
            return self._result(
                name, ok=False, code="APPROVAL_REQUIRED",
                message=f"{name} needs human approval before it can run. Ask a workspace member to approve "
                        f"{pending.approval_id}, then repeat this exact call (same arguments and _meta).",
                decision=decision, idempotency_key=args.get("idempotency_key"), span=span,
                approval={"approval_id": pending.approval_id, "status": pending.status,
                          "decision_endpoint": DECISION_ENDPOINT.format(approval_id=pending.approval_id),
                          "resume": "repeat the identical tools/call with the same _meta.run_id and "
                                    "_meta.idempotency_key once the approval is APPROVED"},
            )
        except McpApprovalConflict as conflict:
            decision = self._audit_gateway_denial(
                ctx, name, args, "approval_hash_mismatch",
                f"arguments differ from those approved in {conflict.approval_id} (bait-and-switch blocked)",
            )
            return self._result(name, ok=False, code="IDEMPOTENCY_CONFLICT", message=decision.summary(),
                                decision=decision, idempotency_key=args.get("idempotency_key"), span=span,
                                approval={"approval_id": conflict.approval_id, "status": "APPROVED"})
        except Exception as exc:
            from exceptions import ConflictError

            if not isinstance(exc, ConflictError):
                raise
            decision = self._audit_gateway_denial(ctx, name, args, "ledger_conflict",
                                                  sanitize_error_summary(str(exc), 200))
            return self._result(name, ok=False, code="IDEMPOTENCY_CONFLICT", message=decision.summary(),
                                decision=decision, idempotency_key=args.get("idempotency_key"), span=span,
                                retryable=True)
        return self._from_intercepted(name, call, span, latency_ms=(time.perf_counter() - started) * 1000.0,
                                      approval_id=bridge.approval_id)

    # ------------------------------------------------------------------ audit helpers

    def _audit_gateway_denial(self, ctx: CallerContext, tool: str, args: Dict[str, Any], rule_id: str,
                              reason: str) -> PolicyDecision:
        """Append an (unkeyed, non-counting) deny row for gateway-level refusals."""
        engine = self.engine
        req = PolicyRequest(tenant_id=ctx.tenant_id, actor_id=ctx.actor_id, actor_role=ctx.actor_role, tool_name=tool,
                            args=args, run_id=ctx.run_id, node=ctx.node, hitl_available=ctx.hitl_enabled)
        decision = engine._deny(req, rule_id, reason)
        with self.session_factory() as db:
            did = PolicyAuditStore.insert(db, req=req, decision=decision, idempotency_key=None,
                                          digest=args_sha256(args), counts=False)
            db.commit()
        return decision.model_copy(update={"decision_id": did})

    def _keyed_decision(self, ctx: CallerContext, tool: str, args: Dict[str, Any]) -> PolicyDecision:
        key = str(args.get("idempotency_key") or "")
        with self.session_factory() as db:
            row = PolicyAuditStore.find_keyed(db, tenant_id=ctx.tenant_id, run_id=ctx.run_id or "", idempotency_key=key)
        if row is None:  # unreachable: the interceptor persisted it before calling the bridge
            return PolicyDecision(effect="require_approval", rule_id="approval_required", reasons=[],
                                  policy_version=self.engine.version, tool_name=tool)
        return PolicyDecision(effect=row["effect"], rule_id=row["rule_id"], reasons=list(row["reasons"] or []),
                              policy_version=row["policy_version"], tool_name=tool, decision_id=str(row["id"]))

    # ------------------------------------------------------------------ result shaping

    def _from_intercepted(self, name: str, call: InterceptedCall, span: Any, *, latency_ms: float,
                          approval_id: Optional[str]) -> Dict[str, Any]:
        env = call.envelope
        ok = call.ok
        code = None if ok else (env.get("error_code") or ToolErrorCode.INTERNAL_ERROR.value)
        if call.decision.rule_id in CONFLICT_RULES:
            code = "IDEMPOTENCY_CONFLICT"
        approval = None
        if approval_id is not None:
            approval = {"approval_id": approval_id, "status": "REJECTED" if call.status == "rejected" else "APPROVED"}
        return self._result(
            name, ok=ok, code=code, message=None if ok else env.get("error_summary"),
            data=env.get("data") if ok else None, decision=call.decision, span=span,
            idempotency_key=env.get("idempotency_key"), retryable=bool(env.get("retryable", False)),
            replayed=bool(env.get("replayed", False)) or call.decision.replayed, latency_ms=latency_ms,
            approval=approval,
        )

    @staticmethod
    def _result(name: str, *, ok: bool, code: Optional[str], message: Optional[str], decision: PolicyDecision,
                span: Any, data: Any = None, idempotency_key: Optional[str] = None, retryable: bool = False,
                replayed: bool = False, latency_ms: float = 0.0,
                approval: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        structured = {
            "ok": ok,
            "tool_name": name,
            "code": code,
            "message": message,
            "retryable": retryable,
            "data": data if ok else None,
            "idempotency_key": idempotency_key if isinstance(idempotency_key, str) else None,
            "replayed": replayed,
            "latency_ms": round(float(latency_ms), 2),
            "policy": {"decision_id": decision.decision_id, "rule_id": decision.rule_id, "effect": decision.effect,
                       "version": decision.policy_version, "replayed": decision.replayed},
            "approval": approval,
        }
        span.set_attribute("mcp.tool.is_error", not ok)
        span.set_attribute("mcp.tool.code", code or "OK")
        span.set_attribute("policy.rule_id", decision.rule_id)
        span.set_attribute("policy.version", decision.policy_version)
        if not ok:
            span.set_status(Status(StatusCode.ERROR, code or "error"))
        text = json.dumps(structured, default=str, separators=(",", ":"))
        return {"content": [{"type": "text", "text": text}], "structuredContent": structured, "isError": not ok}
