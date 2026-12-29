#!/usr/bin/env python3
"""
DEPRECATED dev-only stdio shim for the Elevare MCP server
=========================================================
Production MCP is the remote stateless Streamable HTTP endpoint `POST /mcp` (api/mcp.py,
docs/MCP_SERVER.md). This shim exists only so local desktop clients that speak stdio can
reach the SAME dispatcher during development:

- refuses to start when ENVIRONMENT=production;
- requires ELEVARE_MCP_TOKEN (an Elevare access JWT) and resolves it exactly like the HTTP
  endpoint (tenant + role from the verified token and database, never from the client);
- forwards every newline-delimited JSON-RPC message to `services.mcp.McpDispatcher`, so every
  `tools/call` still goes through the policy interceptor, audit log, HITL and ledger.

    ELEVARE_MCP_TOKEN=<access jwt> python mcp_server.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, Dict, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

EXIT_REFUSED = 2


def _write(payload: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


async def handle_line(line: str, principal: Any, dispatcher: Any, state: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """Process one stdio message; returns the response object (None for notifications)."""
    from services.mcp.protocol import (
        JsonRpcErrorCode,
        McpProtocolError,
        classify_message,
        error_response,
    )

    try:
        msg = json.loads(line)
    except ValueError:
        return error_response(None, JsonRpcErrorCode.PARSE_ERROR, "invalid JSON")
    try:
        kind = classify_message(msg)
    except McpProtocolError as exc:
        return error_response(None, exc.code, exc.message, exc.data)
    if kind != "request":
        return None
    response = await dispatcher.handle_request(msg, principal, protocol_version=state.get("version", "negotiating"))
    if msg["method"] == "initialize" and "result" in response:
        state["version"] = response["result"]["protocolVersion"]
    return response


def resolve_principal_from_env() -> Any:
    from db.database import SessionLocal
    from security.auth import _resolve_principal_from_token

    token = os.environ.get("ELEVARE_MCP_TOKEN", "").strip()
    if not token:
        raise SystemExit("ELEVARE_MCP_TOKEN (an Elevare access JWT) is required; the stdio shim never runs unauthenticated")
    with SessionLocal() as db:
        return _resolve_principal_from_token(token, db)


async def serve() -> None:
    from services.mcp import McpDispatcher

    principal = resolve_principal_from_env()
    dispatcher = McpDispatcher()
    state: Dict[str, str] = {}
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return
        if not line.strip():
            continue
        response = await handle_line(line, principal, dispatcher, state)
        if response is not None:
            _write(response)


def main() -> int:
    from config import settings

    if settings.is_production:
        print("mcp_server.py is a dev-only stdio shim and refuses to run with ENVIRONMENT=production; "
              "use the remote Streamable HTTP endpoint POST /mcp.", file=sys.stderr)
        return EXIT_REFUSED
    print("WARNING: mcp_server.py (stdio) is deprecated and dev-only; production uses POST /mcp.", file=sys.stderr)
    asyncio.run(serve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
