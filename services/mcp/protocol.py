"""
MCP wire protocol: JSON-RPC 2.0 framing + version negotiation (Sprint 6)
=======================================================================
Stateless Streamable HTTP: every POST carries exactly one JSON-RPC message, the server answers
with one `application/json` object (or 202 for notifications/responses), and no
`Mcp-Session-Id` is ever issued. Batches were removed in protocol 2025-06-18 and are rejected.
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any, Dict, Optional, Tuple, Union

from config import settings

JSONRPC_VERSION = "2.0"
SUPPORTED_PROTOCOL_VERSIONS: Tuple[str, ...] = ("2025-11-25", "2025-06-18", "2025-03-26")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
# Spec: a server that receives no MCP-Protocol-Version header SHOULD assume 2025-03-26.
DEFAULT_ASSUMED_PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "elevare-mcp"

RequestId = Union[str, int]


class JsonRpcErrorCode(IntEnum):
    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603


class McpProtocolError(Exception):
    """Protocol-level fault -> JSON-RPC error object (never used for tool outcomes)."""

    def __init__(self, code: JsonRpcErrorCode, message: str, data: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def error_response(request_id: Optional[RequestId], code: JsonRpcErrorCode, message: str,
                   data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": int(code), "message": message}
    if data:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


def result_response(request_id: RequestId, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def negotiate_protocol_version(requested: Any) -> str:
    """Echo a supported client version; otherwise offer our latest (client may then disconnect)."""
    return requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION


def resolve_header_protocol_version(header: Optional[str], *, strict: Optional[bool] = None) -> str:
    """Validate `MCP-Protocol-Version` on post-initialize requests.

    Unsupported -> always an error. Missing -> 2025-03-26 (spec) unless strict mode is enabled.
    """
    strict = settings.MCP_STRICT_PROTOCOL_HEADER if strict is None else strict
    if header is None or not header.strip():
        if strict:
            raise McpProtocolError(
                JsonRpcErrorCode.INVALID_REQUEST,
                "MCP-Protocol-Version header is required (MCP_STRICT_PROTOCOL_HEADER=true)",
                {"supported": list(SUPPORTED_PROTOCOL_VERSIONS)},
            )
        return DEFAULT_ASSUMED_PROTOCOL_VERSION
    value = header.strip()
    if value not in SUPPORTED_PROTOCOL_VERSIONS:
        raise McpProtocolError(
            JsonRpcErrorCode.INVALID_REQUEST,
            f"Unsupported MCP-Protocol-Version {value[:40]!r}",
            {"supported": list(SUPPORTED_PROTOCOL_VERSIONS)},
        )
    return value


def classify_message(msg: Any) -> str:
    """Return 'request' | 'notification' | 'response'; raise INVALID_REQUEST otherwise."""
    if isinstance(msg, list):
        raise McpProtocolError(JsonRpcErrorCode.INVALID_REQUEST,
                               "JSON-RPC batching is not supported (removed in MCP 2025-06-18)")
    if not isinstance(msg, dict) or msg.get("jsonrpc") != JSONRPC_VERSION:
        raise McpProtocolError(JsonRpcErrorCode.INVALID_REQUEST, "expected a single JSON-RPC 2.0 object")
    if "method" in msg:
        if not isinstance(msg["method"], str) or not msg["method"]:
            raise McpProtocolError(JsonRpcErrorCode.INVALID_REQUEST, "method must be a non-empty string")
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            raise McpProtocolError(JsonRpcErrorCode.INVALID_REQUEST, "params must be an object")
        extra = set(msg) - {"jsonrpc", "id", "method", "params"}
        if extra:
            raise McpProtocolError(JsonRpcErrorCode.INVALID_REQUEST, f"unexpected members: {sorted(extra)}")
        if "id" not in msg:
            return "notification"
        rid = msg["id"]
        # MCP: request ids MUST be string or integer and MUST NOT be null.
        if isinstance(rid, bool) or not isinstance(rid, (str, int)):
            raise McpProtocolError(JsonRpcErrorCode.INVALID_REQUEST, "id must be a string or integer")
        return "request"
    if "id" in msg and ("result" in msg or "error" in msg):
        return "response"
    raise McpProtocolError(JsonRpcErrorCode.INVALID_REQUEST, "not a JSON-RPC request, notification or response")


def server_info() -> Dict[str, Any]:
    return {"name": SERVER_NAME, "title": "Elevare startup toolkit", "version": settings.APP_VERSION}


SERVER_INSTRUCTIONS = (
    "Elevare tools for startup founders. Every call is authorized by a deterministic policy and "
    "audited. Tier-2 tools (tool _meta io.elevare/requires_hitl = true) need human approval: send params._meta.run_id "
    "(UUID) and params._meta.idempotency_key='<run_id>:<tool_name>'. The first call returns "
    "isError=true with code APPROVAL_REQUIRED and an approval_id; after a human approves it via "
    "POST /api/v1/agent/approvals/{approval_id}/decision, repeat the IDENTICAL call to execute it "
    "exactly once."
)
