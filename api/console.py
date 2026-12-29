"""
Operator Console (Sprint 8)
===========================
A single static page (console/index.html + console.js + console.css, no build step, no CDN)
over the real JWT-authenticated APIs:

  Runs & live trace   POST /api/v1/agent/runs, GET /api/v1/agent/runs/{id}[/stream],
                      GET /api/v1/agent/artifacts/{id}
  HITL approvals      GET /api/v1/agent/approvals, POST /api/v1/agent/approvals/{id}/decision
  Citations & memory  POST /api/v1/agent/citations/verify, GET /api/v1/agent/memory,
                      GET /api/v1/admin/chunks (admin)
  Policy & audit      GET /api/v1/admin/policy, GET /api/v1/admin/policy/decisions (admin)

The page itself is public (it holds no data); every data call carries a Bearer token that the
page keeps in sessionStorage. The console sets a strict same-origin CSP in every environment.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

CONSOLE_DIR = Path(__file__).resolve().parents[1] / "console"
ASSETS = {"console.js": "text/javascript", "console.css": "text/css"}
CONSOLE_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
HEADERS = {"Content-Security-Policy": CONSOLE_CSP, "Cache-Control": "no-cache", "X-Frame-Options": "DENY"}

router = APIRouter(tags=["Operator Console"], include_in_schema=False)


@router.get("/console")
@router.get("/console/")
async def console_page() -> FileResponse:
    return FileResponse(CONSOLE_DIR / "index.html", media_type="text/html", headers=HEADERS)


@router.get("/console/assets/{name}")
async def console_asset(name: str) -> FileResponse:
    # Fixed allowlist: no path parameters reach the filesystem.
    if name not in ASSETS:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(CONSOLE_DIR / name, media_type=ASSETS[name], headers=HEADERS)
