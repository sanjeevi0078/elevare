"""
Remote Stateless Streamable HTTP MCP endpoint: `POST /mcp` (Sprint 6)
=====================================================================
Request pipeline (first failure wins, nothing reaches a tool before step 7):

  1. Origin allowlist (DNS-rebinding defense)            -> 403   (before auth: no auth oracle)
  2. Bearer access JWT via get_current_principal           -> 401 + WWW-Authenticate (refresh tokens too)
  3. Content-Type: application/json                        -> 415
  4. Accept must allow application/json                    -> 406
  5. Body <= MCP_MAX_BODY_BYTES                            -> 413
  6. JSON-RPC framing (no batches) + MCP-Protocol-Version  -> 400 with a JSON-RPC error body
  7. Notification/response -> 202; request -> McpDispatcher -> 200 application/json

Stateless: no Mcp-Session-Id is issued or required, so any replica can serve any request.
GET (server-initiated SSE stream) and DELETE (session termination) are not offered -> 405.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from config import settings
from db.database import get_sync_db
from exceptions import AuthenticationError, AuthorizationError
from security import Principal, get_current_principal
from security.auth import oauth2_scheme
from services.mcp.dispatcher import McpDispatcher
from services.mcp.protocol import (
    JsonRpcErrorCode,
    McpProtocolError,
    classify_message,
    error_response,
    resolve_header_protocol_version,
)

router = APIRouter(tags=["MCP"])

WWW_AUTHENTICATE = 'Bearer realm="elevare-mcp"'
_dispatcher: Optional[McpDispatcher] = None


def get_mcp_dispatcher() -> McpDispatcher:
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = McpDispatcher()
    return _dispatcher


def _normalize_origin(value: str) -> str:
    return value.strip().rstrip("/").lower()


def require_allowed_origin(request: Request) -> None:
    """Reject browser requests from origins we do not serve (DNS rebinding / CSRF to localhost)."""
    origin = request.headers.get("origin")
    if origin is None:
        return  # non-browser MCP clients do not send Origin
    if _normalize_origin(origin) not in settings.mcp_allowed_origins:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origin not allowed for /mcp")


def mcp_principal(token: Optional[str] = Depends(oauth2_scheme), db: Session = Depends(get_sync_db)) -> Principal:
    """get_current_principal with MCP-friendly 401s (RFC 6750 WWW-Authenticate)."""
    try:
        return get_current_principal(token=token, db=db)
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=exc.message) from None
    except AuthenticationError as exc:
        challenge = WWW_AUTHENTICATE + (', error="invalid_token"' if token else "")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=exc.message,
                            headers={"WWW-Authenticate": challenge}) from None


def _protocol_error(exc: McpProtocolError, request_id: Any = None, http_status: int = 400) -> JSONResponse:
    return JSONResponse(error_response(request_id, exc.code, exc.message, exc.data), status_code=http_status)


def _accepts_json(accept: Optional[str]) -> bool:
    if not accept:
        return True
    types = {part.split(";", 1)[0].strip().lower() for part in accept.split(",")}
    return bool(types & {"application/json", "application/*", "*/*"})


@router.post("/mcp", dependencies=[Depends(require_allowed_origin)])
async def mcp_post(request: Request, principal: Principal = Depends(mcp_principal)) -> Response:
    if not settings.MCP_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP endpoint disabled")
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                            detail="Content-Type must be application/json")
    if not _accepts_json(request.headers.get("accept")):
        raise HTTPException(status_code=status.HTTP_406_NOT_ACCEPTABLE, detail="Accept must allow application/json")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > settings.MCP_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="MCP request too large")
    body = await request.body()
    if len(body) > settings.MCP_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="MCP request too large")

    try:
        msg = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _protocol_error(McpProtocolError(JsonRpcErrorCode.PARSE_ERROR, "invalid JSON"))
    try:
        kind = classify_message(msg)
    except McpProtocolError as exc:
        rid = msg.get("id") if isinstance(msg, dict) and isinstance(msg.get("id"), (str, int)) else None
        return _protocol_error(exc, rid)

    is_initialize = kind == "request" and msg["method"] == "initialize"
    if is_initialize:
        protocol_version = "negotiating"
    else:
        try:
            protocol_version = resolve_header_protocol_version(request.headers.get("mcp-protocol-version"))
        except McpProtocolError as exc:
            return _protocol_error(exc, msg.get("id") if kind == "request" else None)

    if kind != "request":
        # notifications/initialized, notifications/cancelled, or a stray client response:
        # nothing to do for a stateless server.
        return Response(status_code=status.HTTP_202_ACCEPTED)

    payload: Dict[str, Any] = await get_mcp_dispatcher().handle_request(
        msg, principal, protocol_version=protocol_version, http_traceparent=request.headers.get("traceparent"),
    )
    return JSONResponse(payload, status_code=200)


@router.get("/mcp")
@router.delete("/mcp")
async def mcp_method_not_allowed() -> Response:
    return JSONResponse(
        {"detail": "This stateless MCP server only accepts POST /mcp (no SSE stream, no sessions)."},
        status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
        headers={"Allow": "POST"},
    )
