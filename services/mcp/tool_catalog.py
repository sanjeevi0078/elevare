"""
`tools/list` built from `contracts.tools.TOOL_REGISTRY` (single source of truth, Sprint 6)
==========================================================================================
Nothing here is hand-maintained: names, descriptions (with use_when / do_not_use_when),
input/output JSON Schemas and MCP annotations all come from the Pydantic contracts. Discovery
is filtered by the policy (role + `mcp_gateway` node). Filtering is a UX/least-knowledge
measure only; `tools/call` is still fully authorized by the interceptor.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

from contracts.tools import TOOL_REGISTRY, ToolSpec
from services.policy_engine import PolicyEngine

MCP_NODE = "mcp_gateway"
META_PREFIX = "io.elevare/"


def _title(name: str) -> str:
    return name.replace("_", " ").strip().capitalize()


def envelope_output_schema(spec: ToolSpec) -> Dict[str, Any]:
    """JSON Schema of `structuredContent` for this tool (success data + error/approval shape)."""
    data_schema = copy.deepcopy(spec.output_model.model_json_schema())
    defs = data_schema.pop("$defs", {})
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "tool_name": {"type": "string", "const": spec.name},
            "code": {"type": ["string", "null"],
                     "description": "null on success; POLICY_DENIED, APPROVAL_REQUIRED, IDEMPOTENCY_CONFLICT, "
                                    "VALIDATION_ERROR, RATE_LIMITED, NOT_FOUND, TIMEOUT, ..."},
            "message": {"type": ["string", "null"]},
            "retryable": {"type": "boolean"},
            "data": {"anyOf": [data_schema, {"type": "null"}]},
            "idempotency_key": {"type": ["string", "null"]},
            "replayed": {"type": "boolean"},
            "latency_ms": {"type": "number"},
            "policy": {
                "type": "object",
                "properties": {
                    "decision_id": {"type": ["string", "null"]},
                    "rule_id": {"type": "string"},
                    "effect": {"type": "string", "enum": ["allow", "deny", "require_approval"]},
                    "version": {"type": "string"},
                    "replayed": {"type": "boolean"},
                },
                "required": ["rule_id", "effect", "version"],
            },
            "approval": {
                "anyOf": [
                    {
                        "type": "object",
                        "properties": {
                            "approval_id": {"type": "string"},
                            "status": {"type": "string", "enum": ["PENDING", "APPROVED", "REJECTED", "EXPIRED"]},
                            "decision_endpoint": {"type": "string"},
                            "resume": {"type": "string"},
                        },
                        "required": ["approval_id", "status"],
                    },
                    {"type": "null"},
                ]
            },
        },
        "required": ["ok", "tool_name", "code", "data", "policy"],
    }
    if defs:
        schema["$defs"] = defs
    return schema


def mcp_tool_definition(spec: ToolSpec) -> Dict[str, Any]:
    exported = spec.export_schema()
    ann = spec.annotations
    return {
        "name": spec.name,
        "title": _title(spec.name),
        "description": (
            f"{spec.description}\nUse when: {ann.use_when}\nDo not use when: {ann.do_not_use_when}"
            + ("\nRequires human approval (HITL): see server instructions." if ann.requires_hitl else "")
        ),
        "inputSchema": exported["input_schema"],
        "outputSchema": envelope_output_schema(spec),
        "annotations": {
            "title": _title(spec.name),
            "readOnlyHint": ann.read_only_hint,
            "destructiveHint": ann.destructive_hint,
            "idempotentHint": ann.idempotent_hint,
            "openWorldHint": ann.open_world_hint,
        },
        "_meta": {
            f"{META_PREFIX}risk_tier": ann.risk_tier.value,
            f"{META_PREFIX}requires_hitl": ann.requires_hitl,
            f"{META_PREFIX}version": spec.version,
            f"{META_PREFIX}timeout_seconds": ann.timeout_seconds,
        },
    }


def list_tools_for(engine: PolicyEngine, role: str) -> List[Dict[str, Any]]:
    return [mcp_tool_definition(TOOL_REGISTRY[name]) for name in engine.advertised_tools(role, MCP_NODE)]
