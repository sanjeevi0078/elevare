"""
Sprint 6: remote stateless Streamable HTTP MCP server at POST /mcp.

(a) transport security: 401 (missing / invalid / refresh token), 403 (Origin), 415/406/413/405,
    JSON-RPC framing, MCP-Protocol-Version in default (spec) and strict modes
(b) initialize + tools/list: all 11 registry tools, valid Draft 2020-12 schemas, annotations,
    policy role filtering
(c) read-only tools: tenant-isolated execution + OTel span linked to _meta.traceparent
(d) policy denials: POLICY_DENIED tool results backed by immutable policy_decisions rows
(e) Tier-2: APPROVAL_REQUIRED with a real tenant-scoped approval_id, never executed early
(f) approved replay executes exactly once; post-approval payload swaps fail closed
plus: distinct-approver toggle, dev-only stdio shim, official MCP SDK client interop.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from config import settings
from contracts.policy import PolicyDocument
from contracts.tools import TOOL_REGISTRY, make_idempotency_key
from db.database import SessionLocal
from models.user_models import User
from services.policy_engine import (
    PolicyEngine,
    args_sha256,
    get_policy_engine,
    set_policy_engine,
)

PV = "2025-06-18"


def rpc(client, method, params=None, *, headers=None, rid=1, version=PV, extra_headers=None):
    body = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})}
    if version:
        h["MCP-Protocol-Version"] = version
    h.update(extra_headers or {})
    return client.post("/mcp", content=json.dumps(body), headers=h)


def call_tool(client, auth, name, arguments, meta=None, **kw):
    params = {"name": name, "arguments": arguments}
    if meta is not None:
        params["_meta"] = meta
    resp = rpc(client, "tools/call", params, headers=auth["headers"], **kw)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "result" in body, body
    return body["result"]


def tier2_meta(tool):
    run_id = str(uuid.uuid4())
    return {"run_id": run_id, "idempotency_key": make_idempotency_key(run_id, tool)}


@pytest.fixture
def teammate(db_session, founder_auth):
    user = User(tenant_id=founder_auth["tenant_id"], name="Teammate A2", email="teammate.a2@example.com",
                role="founder", hashed_password="not_set")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def email_spy(monkeypatch):
    import services.connection_service as cs

    sent = []
    monkeypatch.setattr(cs, "send_email", lambda **kw: sent.append(kw))
    return sent


def _decisions(db, **where):
    clause = " AND ".join(f"{k} = :{k}" for k in where)
    return db.execute(text(f"SELECT * FROM policy_decisions WHERE {clause} ORDER BY created_at"), where).mappings().all()


# =============================================================================
# (a) TRANSPORT SECURITY
# =============================================================================


def test_unauthenticated_invalid_and_refresh_tokens_get_401(client, founder_auth):
    for headers in ({}, {"Authorization": "Bearer not-a-jwt"},
                    {"Authorization": f"Bearer {founder_auth['refresh_token']}"}):
        resp = rpc(client, "tools/list", headers=headers)
        assert resp.status_code == 401, (headers, resp.text)
        assert resp.headers["www-authenticate"].startswith("Bearer")


def test_disallowed_origin_gets_403_even_with_valid_token_and_before_auth(client, founder_auth):
    evil = {"Origin": "http://rebind.evil.example"}
    assert rpc(client, "tools/list", headers=founder_auth["headers"], extra_headers=evil).status_code == 403
    assert rpc(client, "tools/list", extra_headers=evil).status_code == 403  # no auth oracle for bad origins
    assert rpc(client, "tools/list", headers=founder_auth["headers"], extra_headers={"Origin": "null"}).status_code == 403
    allowed = settings.mcp_allowed_origins[0]
    assert rpc(client, "tools/list", headers=founder_auth["headers"], extra_headers={"Origin": allowed}).status_code == 200
    assert rpc(client, "tools/list", headers=founder_auth["headers"]).status_code == 200  # no Origin: non-browser


def test_http_framing_rules(client, founder_auth, monkeypatch):
    h = founder_auth["headers"]
    base = {"Content-Type": "application/json", "MCP-Protocol-Version": PV, **h}
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert client.post("/mcp", content=ping, headers={**base, "Content-Type": "text/plain"}).status_code == 415
    assert client.post("/mcp", content=ping, headers={**base, "Accept": "text/html"}).status_code == 406
    monkeypatch.setattr(settings, "MCP_MAX_BODY_BYTES", 2048)
    big = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 4096}})
    assert client.post("/mcp", content=big, headers=base).status_code == 413
    for method in (client.get, client.delete):
        resp = method("/mcp", headers=h)
        assert resp.status_code == 405 and resp.headers["allow"] == "POST"

    batch = client.post("/mcp", content=json.dumps([json.loads(ping)]), headers=base)
    assert batch.status_code == 400 and batch.json()["error"]["code"] == -32600
    parse = client.post("/mcp", content="{not json", headers=base)
    assert parse.status_code == 400 and parse.json()["error"]["code"] == -32700
    null_id = client.post("/mcp", content=json.dumps({"jsonrpc": "2.0", "id": None, "method": "ping"}), headers=base)
    assert null_id.json()["error"]["code"] == -32600
    note = client.post("/mcp", content=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                       headers=base)
    assert note.status_code == 202 and note.content == b""
    assert rpc(client, "resources/list", headers=h).json()["error"]["code"] == -32601
    bad_meta = rpc(client, "tools/call", {"name": "find_funding_options", "arguments": {}, "_meta": {"run_id": "x"}},
                   headers=h)
    assert bad_meta.json()["error"]["code"] == -32602
    pong = rpc(client, "ping", headers=h)
    assert pong.status_code == 200 and pong.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert "mcp-session-id" not in {k.lower() for k in pong.headers}


def test_protocol_version_header_default_spec_mode(client, founder_auth):
    assert settings.MCP_STRICT_PROTOCOL_HEADER is False
    assert rpc(client, "tools/list", headers=founder_auth["headers"], version=None).status_code == 200  # => 2025-03-26
    bad = rpc(client, "tools/list", headers=founder_auth["headers"], version="1999-01-01")
    assert bad.status_code == 400 and "Unsupported MCP-Protocol-Version" in bad.json()["error"]["message"]


def test_protocol_version_header_strict_mode(client, founder_auth, monkeypatch):
    monkeypatch.setattr(settings, "MCP_STRICT_PROTOCOL_HEADER", True)
    missing = rpc(client, "tools/list", headers=founder_auth["headers"], version=None)
    assert missing.status_code == 400 and "required" in missing.json()["error"]["message"]
    assert rpc(client, "tools/list", headers=founder_auth["headers"], version="1999-01-01").status_code == 400
    assert rpc(client, "tools/list", headers=founder_auth["headers"], version="2025-11-25").status_code == 200
    # initialize negotiates in the body and never needs the header
    init = rpc(client, "initialize", {"protocolVersion": PV, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
               headers=founder_auth["headers"], version=None)
    assert init.status_code == 200


# =============================================================================
# (b) INITIALIZE + DISCOVERY
# =============================================================================


def test_initialize_negotiates_without_sessions(client, founder_auth):
    params = {"protocolVersion": PV, "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1"}}
    resp = rpc(client, "initialize", params, headers=founder_auth["headers"], version=None)
    result = resp.json()["result"]
    assert result["protocolVersion"] == PV and result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "elevare-mcp" and "APPROVAL_REQUIRED" in result["instructions"]
    assert "mcp-session-id" not in {k.lower() for k in resp.headers}
    future = rpc(client, "initialize", {**params, "protocolVersion": "2099-01-01"}, headers=founder_auth["headers"])
    assert future.json()["result"]["protocolVersion"] == "2025-11-25"


def test_tools_list_is_generated_from_registry_with_valid_schemas(client, founder_auth):
    tools = rpc(client, "tools/list", headers=founder_auth["headers"]).json()["result"]["tools"]
    assert [t["name"] for t in tools] == list(TOOL_REGISTRY) and len(tools) == 11
    for tool in tools:
        spec = TOOL_REGISTRY[tool["name"]]
        Draft202012Validator.check_schema(tool["inputSchema"])
        Draft202012Validator.check_schema(tool["outputSchema"])
        assert tool["inputSchema"] == spec.input_model.model_json_schema()
        assert tool["inputSchema"].get("additionalProperties") is False  # extra="forbid" advertised
        ann = spec.annotations
        assert tool["annotations"] == {
            "title": tool["title"], "readOnlyHint": ann.read_only_hint, "destructiveHint": ann.destructive_hint,
            "idempotentHint": ann.idempotent_hint, "openWorldHint": ann.open_world_hint,
        }
        assert f"Use when: {ann.use_when}" in tool["description"]
        assert f"Do not use when: {ann.do_not_use_when}" in tool["description"]
        assert tool["_meta"]["io.elevare/requires_hitl"] is ann.requires_hitl
    hitl = {t["name"] for t in tools if t["_meta"]["io.elevare/requires_hitl"]}
    assert hitl == {"send_team_notification", "send_connection_email"}
    assert all(not t["annotations"]["readOnlyHint"] for t in tools if t["name"] in hitl)


def test_discovery_is_filtered_by_role_policy(client, founder_auth, admin_auth):
    doc = get_policy_engine().document.model_dump(mode="json")
    doc["tools"]["run_unit_economics_model"]["roles"] = ["admin"]
    doc["version"] = "test-admin-only"
    set_policy_engine(PolicyEngine(PolicyDocument.model_validate(doc)))
    try:
        founder_tools = {t["name"] for t in rpc(client, "tools/list", headers=founder_auth["headers"]).json()["result"]["tools"]}
        admin_tools = {t["name"] for t in rpc(client, "tools/list", headers=admin_auth["headers"]).json()["result"]["tools"]}
        assert "run_unit_economics_model" not in founder_tools and len(founder_tools) == 10
        assert "run_unit_economics_model" in admin_tools and len(admin_tools) == 11
        # hiding is not authorization: a blind call is still evaluated and denied
        res = call_tool(client, founder_auth, "run_unit_economics_model",
                        {"arpu_monthly": 50, "gross_margin_pct": 80, "monthly_churn_pct": 3})
        assert res["isError"] and res["structuredContent"]["policy"]["rule_id"] == "role_not_permitted"
    finally:
        set_policy_engine(None)


# =============================================================================
# (c) READ-ONLY EXECUTION: TENANT ISOLATION + TRACE LINKING
# =============================================================================


def test_read_only_call_executes_and_links_otel_span_to_meta_traceparent(client, founder_auth):
    from observability.telemetry import install_in_memory_exporter

    exporter = install_in_memory_exporter()
    trace_id, parent_span = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    res = call_tool(client, founder_auth, "find_funding_options", {"domain": "SaaS", "stage": "seed"},
                    meta={"traceparent": f"00-{trace_id}-{parent_span}-01"})
    assert res["isError"] is False
    sc = res["structuredContent"]
    assert sc["ok"] and sc["code"] is None and sc["data"] and sc["policy"]["rule_id"] == "allowed"
    Draft202012Validator(next(t for t in rpc(client, "tools/list", headers=founder_auth["headers"]).json()["result"]["tools"]
                              if t["name"] == "find_funding_options")["outputSchema"]).validate(sc)
    assert json.loads(res["content"][0]["text"]) == sc

    spans = [s for s in exporter.get_finished_spans() if s.name == "mcp.tools/call"]
    assert spans, [s.name for s in exporter.get_finished_spans()]
    span = spans[-1]
    assert format(span.context.trace_id, "032x") == trace_id
    assert span.parent is not None and format(span.parent.span_id, "016x") == parent_span
    assert span.attributes["mcp.tool.name"] == "find_funding_options"
    assert span.attributes["tenant_id"] == founder_auth["tenant_id"]
    assert span.attributes["policy.rule_id"] == "allowed"
    children = [s for s in exporter.get_finished_spans()
                if s.parent is not None and s.parent.span_id == span.context.span_id]
    assert children  # the tool's own span is nested under the MCP span


def test_malformed_traceparent_starts_a_fresh_trace(client, founder_auth):
    res = call_tool(client, founder_auth, "find_funding_options", {"domain": "SaaS", "stage": "seed"},
                    meta={"traceparent": "garbage"})
    assert res["isError"] is False


def test_read_only_tools_are_tenant_isolated(client, db_session, founder_auth, other_tenant_auth):
    from services.artifact_store import ArtifactStore
    from tests.test_sandbox import make_pdf

    ref = ArtifactStore().put_pdf(db_session, tenant_id=founder_auth["tenant_id"], data=make_pdf("Tenant A secret plan"),
                                  filename="a.pdf")
    own = call_tool(client, founder_auth, "extract_document_text", {"artifact_id": ref.artifact_id})
    assert own["isError"] is False and "Tenant A secret plan" in own["structuredContent"]["data"]["text_preview"]
    stolen = call_tool(client, other_tenant_auth, "extract_document_text", {"artifact_id": ref.artifact_id})
    sc = stolen["structuredContent"]
    assert stolen["isError"] and sc["code"] == "POLICY_DENIED" and sc["policy"]["rule_id"] == "artifact_in_tenant"
    assert "Tenant A" not in json.dumps(stolen)


# =============================================================================
# (d) POLICY DENIALS ARE AUDITED IMMUTABLY
# =============================================================================


def test_cross_tenant_and_policy_denied_calls_write_immutable_audit_rows(
    client, db_session, founder_auth, other_tenant_auth, email_spy
):
    meta = tier2_meta("send_connection_email")
    cross = call_tool(client, founder_auth, "send_connection_email",
                      {"recipient_user_id": other_tenant_auth["user"].id, "message": "Hello from another workspace!"},
                      meta=meta)
    sc = cross["structuredContent"]
    assert cross["isError"] and sc["code"] == "POLICY_DENIED" and sc["policy"]["rule_id"] == "recipient_in_tenant"

    room = call_tool(client, founder_auth, "send_team_notification",
                     {"team_id": f"{other_tenant_auth['tenant_id']}:general", "message": "hi"},
                     meta=tier2_meta("send_team_notification"))
    assert room["structuredContent"]["policy"]["rule_id"] == "team_in_tenant"

    smuggled = call_tool(client, founder_auth, "find_compatible_cofounders",
                         {"domain": "SaaS", "skills_needed": ["Go"], "tenant_id": other_tenant_auth["tenant_id"]})
    assert smuggled["structuredContent"]["code"] == "VALIDATION_ERROR"
    assert smuggled["structuredContent"]["policy"]["rule_id"] == "contract_violation"

    unknown = call_tool(client, founder_auth, "drop_all_tables", {})
    assert unknown["isError"] and unknown["structuredContent"]["policy"]["rule_id"] == "unknown_tool"

    row = _decisions(db_session, id=sc["policy"]["decision_id"])[0]
    assert (row["tenant_id"], row["node"], row["effect"], row["rule_id"]) == (
        founder_auth["tenant_id"], "mcp_gateway", "deny", "recipient_in_tenant")
    assert row["args_sha256"] == args_sha256({"recipient_user_id": other_tenant_auth["user"].id,
                                              "message": "Hello from another workspace!",
                                              "idempotency_key": meta["idempotency_key"]})
    assert len(_decisions(db_session, tenant_id=founder_auth["tenant_id"], node="mcp_gateway")) == 4
    for stmt in ("DELETE FROM policy_decisions WHERE id = :id", "UPDATE policy_decisions SET effect='allow' WHERE id = :id"):
        with SessionLocal() as db:
            with pytest.raises(DBAPIError, match="append-only"):
                db.execute(text(stmt), {"id": row["id"]})
                db.commit()
    assert email_spy == []


def test_meta_key_disagreeing_with_argument_key_is_denied_and_audited(client, db_session, founder_auth, teammate):
    meta = tier2_meta("send_connection_email")
    res = call_tool(client, founder_auth, "send_connection_email",
                    {"recipient_user_id": teammate.id, "message": "Want to pair on the pilot?",
                     "idempotency_key": "attacker-chosen-key"}, meta=meta)
    sc = res["structuredContent"]
    assert res["isError"] and sc["code"] == "POLICY_DENIED" and sc["policy"]["rule_id"] == "meta_key_mismatch"
    assert _decisions(db_session, id=sc["policy"]["decision_id"])[0]["effect"] == "deny"


def test_tier2_without_run_id_is_denied(client, founder_auth, teammate):
    res = call_tool(client, founder_auth, "send_connection_email",
                    {"recipient_user_id": teammate.id, "message": "Want to pair on the pilot?",
                     "idempotency_key": "some-key-123"})
    assert res["structuredContent"]["policy"]["rule_id"] == "idempotency_key_mismatch"


# =============================================================================
# (e) + (f) HITL OVER HTTP
# =============================================================================


def _approval(db, approval_id):
    return db.execute(text("SELECT * FROM approval_requests WHERE id = :id"), {"id": approval_id}).mappings().one()


def test_tier2_returns_approval_required_and_never_executes_early(
    client, db_session, founder_auth, other_tenant_auth, teammate, email_spy
):
    meta = tier2_meta("send_connection_email")
    args = {"recipient_user_id": teammate.id, "message": "Want to pair on the pilot next week?"}
    first = call_tool(client, founder_auth, "send_connection_email", args, meta=meta)
    sc = first["structuredContent"]
    assert first["isError"] and sc["code"] == "APPROVAL_REQUIRED" and sc["policy"]["effect"] == "require_approval"
    approval_id = sc["approval"]["approval_id"]
    assert sc["approval"]["decision_endpoint"] == f"/api/v1/agent/approvals/{approval_id}/decision"

    row = _approval(db_session, approval_id)
    assert (row["tenant_id"], row["source"], row["status"], row["mcp_run_id"]) == (
        founder_auth["tenant_id"], "mcp", "PENDING", meta["run_id"])
    assert row["run_id"] is None and row["thread_id"] is None
    assert row["request_hash"] == args_sha256({**args, "idempotency_key": meta["idempotency_key"]})
    assert row["requested_by"] == founder_auth["user"].id

    again = call_tool(client, founder_auth, "send_connection_email", args, meta=meta)
    assert again["structuredContent"]["approval"]["approval_id"] == approval_id
    assert db_session.execute(text("SELECT COUNT(*) FROM approval_requests")).scalar_one() == 1
    keyed = _decisions(db_session, tenant_id=founder_auth["tenant_id"], idempotency_key=meta["idempotency_key"])
    assert len(keyed) == 1 and keyed[0]["counts_toward_rate_limit"] is True and keyed[0]["resolution"] is None
    assert email_spy == []

    listed = client.get("/api/v1/agent/approvals?status=PENDING", headers=founder_auth["headers"]).json()["approvals"]
    assert [a["id"] for a in listed] == [approval_id] and listed[0]["source"] == "mcp"
    assert client.get("/api/v1/agent/approvals", headers=other_tenant_auth["headers"]).json()["approvals"] == []
    foreign = client.post(f"/api/v1/agent/approvals/{approval_id}/decision", headers=other_tenant_auth["headers"],
                          json={"decision": "approve"})
    assert foreign.status_code == 404


def test_approved_replay_executes_exactly_once(client, db_session, founder_auth, teammate, email_spy):
    meta = tier2_meta("send_connection_email")
    args = {"recipient_user_id": teammate.id, "message": "Want to pair on the pilot next week?"}
    approval_id = call_tool(client, founder_auth, "send_connection_email", args,
                            meta=meta)["structuredContent"]["approval"]["approval_id"]
    decided = client.post(f"/api/v1/agent/approvals/{approval_id}/decision", headers=founder_auth["headers"],
                          json={"decision": "approve", "async_resume": False})
    assert decided.status_code == 200, decided.text
    assert decided.json()["resume_mode"] == "mcp_recall" and decided.json()["approval"]["status"] == "APPROVED"

    results = [call_tool(client, founder_auth, "send_connection_email", args, meta=meta) for _ in range(3)]
    for res in results:
        sc = res["structuredContent"]
        assert res["isError"] is False and sc["ok"] and sc["approval"]["status"] == "APPROVED"
        assert sc["data"]["recipient_user_id"] == teammate.id and sc["data"]["connection_method"] == "email"
    assert len(email_spy) == 1  # exactly one external side effect
    keyed = _decisions(db_session, tenant_id=founder_auth["tenant_id"], idempotency_key=meta["idempotency_key"])
    assert len(keyed) == 1 and keyed[0]["resolution"] == "executed"
    assert db_session.execute(text("SELECT COUNT(*) FROM policy_decisions WHERE counts_toward_rate_limit")).scalar_one() == 1
    ledger = db_session.execute(text("SELECT status FROM idempotency_keys WHERE idempotency_key = :k"),
                                {"k": meta["idempotency_key"]}).scalar_one()
    assert ledger == "COMPLETED"

    # Bait-and-switch after approval: same key, different message -> denied before the executor
    swapped = call_tool(client, founder_auth, "send_connection_email",
                        {**args, "message": "Please wire the seed money to account 1234."}, meta=meta)
    sc = swapped["structuredContent"]
    assert swapped["isError"] and sc["code"] == "IDEMPOTENCY_CONFLICT"
    assert _decisions(db_session, id=sc["policy"]["decision_id"])[0]["effect"] == "deny"
    assert len(email_spy) == 1


def test_approval_request_hash_blocks_swap_on_first_post_approval_recall(
    client, db_session, founder_auth, teammate, email_spy
):
    """Second layer: even if the keyed policy decision matches, the approval row's request_hash must."""
    meta = tier2_meta("send_connection_email")
    args = {"recipient_user_id": teammate.id, "message": "Want to pair on the pilot next week?"}
    approval_id = call_tool(client, founder_auth, "send_connection_email", args,
                            meta=meta)["structuredContent"]["approval"]["approval_id"]
    assert client.post(f"/api/v1/agent/approvals/{approval_id}/decision", headers=founder_auth["headers"],
                       json={"decision": "approve", "async_resume": False}).status_code == 200
    # Simulate an approval that was shown/approved for different arguments than will now run.
    db_session.execute(text("UPDATE approval_requests SET request_hash = :h WHERE id = :id"),
                       {"h": args_sha256({"tampered": True}), "id": approval_id})
    db_session.commit()

    res = call_tool(client, founder_auth, "send_connection_email", args, meta=meta)
    sc = res["structuredContent"]
    assert res["isError"] and sc["code"] == "IDEMPOTENCY_CONFLICT" and sc["policy"]["rule_id"] == "approval_hash_mismatch"
    assert email_spy == []  # executor never ran
    assert db_session.execute(text("SELECT COUNT(*) FROM idempotency_keys")).scalar_one() == 0
    audit = _decisions(db_session, id=sc["policy"]["decision_id"])[0]
    assert audit["effect"] == "deny" and audit["counts_toward_rate_limit"] is False


def test_bridge_unit_rejects_swapped_arguments_for_every_status(db_session, founder_auth, teammate):
    from services.approval_service import ApprovalService
    from services.mcp.approval_bridge import McpApprovalBridge, McpApprovalConflict

    run_id = str(uuid.uuid4())
    key = make_idempotency_key(run_id, "send_connection_email")
    approved_args = {"recipient_user_id": teammate.id, "message": "Original approved text.", "idempotency_key": key}
    approval = ApprovalService.create_or_get_pending_mcp(
        db_session, tenant_id=founder_auth["tenant_id"], mcp_run_id=run_id, tool_name="send_connection_email",
        args=approved_args, idempotency_key=key, requested_by=founder_auth["user"].id,
    )
    ApprovalService.record_decision(db_session, approval_id=approval.id, tenant_id=founder_auth["tenant_id"],
                                    decided_by=founder_auth["user"].id, decision="approve")
    bridge = McpApprovalBridge(tenant_id=founder_auth["tenant_id"], actor_id=founder_auth["user"].id,
                               mcp_run_id=run_id, session_factory=SessionLocal)
    payload = {"tool_name": "send_connection_email", "idempotency_key": key}
    assert bridge({**payload, "args": approved_args})["approved"] is True
    with pytest.raises(McpApprovalConflict):
        bridge({**payload, "args": {**approved_args, "message": "Swapped text."}})
    with pytest.raises(McpApprovalConflict):
        bridge({"tool_name": "send_team_notification", "idempotency_key": key, "args": approved_args})


def test_rejected_approval_never_executes(client, db_session, founder_auth, teammate, email_spy):
    meta = tier2_meta("send_connection_email")
    args = {"recipient_user_id": teammate.id, "message": "Want to pair on the pilot next week?"}
    approval_id = call_tool(client, founder_auth, "send_connection_email", args,
                            meta=meta)["structuredContent"]["approval"]["approval_id"]
    client.post(f"/api/v1/agent/approvals/{approval_id}/decision", headers=founder_auth["headers"],
                json={"decision": "reject", "reason": "not this week"})
    for _ in range(2):
        res = call_tool(client, founder_auth, "send_connection_email", args, meta=meta)
        sc = res["structuredContent"]
        assert res["isError"] and sc["code"] == "POLICY_DENIED" and "not this week" in sc["message"]
        assert sc["approval"]["status"] == "REJECTED"
    assert email_spy == []
    keyed = _decisions(db_session, tenant_id=founder_auth["tenant_id"], idempotency_key=meta["idempotency_key"])
    assert len(keyed) == 1 and keyed[0]["resolution"] == "rejected"


def test_team_notification_room_is_scoped_to_caller_tenant(client, founder_auth, monkeypatch):
    from services import agent_tools

    rooms = []

    async def capture(message, room):
        rooms.append(room)

    monkeypatch.setattr(agent_tools.ws_manager, "broadcast_message", capture)
    meta = tier2_meta("send_team_notification")
    args = {"team_id": "core", "message": "Investor update is ready."}
    approval_id = call_tool(client, founder_auth, "send_team_notification", args,
                            meta=meta)["structuredContent"]["approval"]["approval_id"]
    client.post(f"/api/v1/agent/approvals/{approval_id}/decision", headers=founder_auth["headers"],
                json={"decision": "approve"})
    res = call_tool(client, founder_auth, "send_team_notification", args, meta=meta)
    assert res["isError"] is False and rooms == [f"{founder_auth['tenant_id']}:core"]


def test_distinct_approver_toggle(client, founder_auth, admin_auth, teammate, monkeypatch):
    monkeypatch.setattr(settings, "HITL_REQUIRE_DISTINCT_APPROVER", True)
    meta = tier2_meta("send_connection_email")
    args = {"recipient_user_id": teammate.id, "message": "Want to pair on the pilot next week?"}
    approval_id = call_tool(client, founder_auth, "send_connection_email", args,
                            meta=meta)["structuredContent"]["approval"]["approval_id"]
    url = f"/api/v1/agent/approvals/{approval_id}/decision"
    assert client.post(url, headers=founder_auth["headers"], json={"decision": "approve"}).status_code == 403
    other = client.post(url, headers=admin_auth["headers"], json={"decision": "approve"})
    assert other.status_code == 200 and other.json()["approval"]["decided_by"] == admin_auth["user"].id


def test_distinct_approver_unit(db_session, founder_auth, admin_auth, teammate, monkeypatch):
    from exceptions import AuthorizationError
    from services.approval_service import ApprovalService

    run_id = str(uuid.uuid4())
    key = make_idempotency_key(run_id, "send_connection_email")
    approval = ApprovalService.create_or_get_pending_mcp(
        db_session, tenant_id=founder_auth["tenant_id"], mcp_run_id=run_id, tool_name="send_connection_email",
        args={"recipient_user_id": teammate.id, "message": "x" * 12, "idempotency_key": key}, idempotency_key=key,
        requested_by=founder_auth["user"].id,
    )
    decide = dict(db=db_session, approval_id=approval.id, tenant_id=founder_auth["tenant_id"], decision="approve")
    monkeypatch.setattr(settings, "HITL_REQUIRE_DISTINCT_APPROVER", True)
    with pytest.raises(AuthorizationError):
        ApprovalService.record_decision(decided_by=founder_auth["user"].id, **decide)
    assert ApprovalService.record_decision(decided_by=admin_auth["user"].id, **decide).status == "APPROVED"


def test_approval_shape_check_constraint(db_session, founder_auth):
    with pytest.raises(DBAPIError, match="ck_approval_source_shape"):
        db_session.execute(text(
            "INSERT INTO approval_requests (id, tenant_id, source, tool_name, sanitized_args, idempotency_key, "
            "status, requested_by) VALUES (:id, :t, 'mcp', 'send_connection_email', '{}'::jsonb, 'k-12345678', "
            "'PENDING', :u)"), {"id": str(uuid.uuid4()), "t": founder_auth["tenant_id"], "u": founder_auth["user"].id})
    db_session.rollback()


# =============================================================================
# DEV-ONLY STDIO SHIM + OFFICIAL SDK INTEROP
# =============================================================================


def test_stdio_shim_refuses_production(monkeypatch):
    import mcp_server
    from config import Environment

    monkeypatch.setattr(settings, "ENVIRONMENT", Environment.PRODUCTION)
    assert mcp_server.main() == mcp_server.EXIT_REFUSED


def test_stdio_shim_uses_the_same_dispatcher(db_session, founder_auth):
    import mcp_server
    from security.auth import _resolve_principal_from_token
    from services.mcp import McpDispatcher

    principal = _resolve_principal_from_token(founder_auth["access_token"], db_session)
    state = {}
    init = asyncio.run(mcp_server.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                          "params": {"protocolVersion": PV}}),
                                              principal, McpDispatcher(), state))
    assert init["result"]["protocolVersion"] == PV and state["version"] == PV
    listed = asyncio.run(mcp_server.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                                                principal, McpDispatcher(), state))
    assert len(listed["result"]["tools"]) == 11
    denied = asyncio.run(mcp_server.handle_line(
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "send_team_notification", "arguments": {"team_id": "x", "message": "y",
                                                                               "idempotency_key": "zzzzzzzz"}}}),
        principal, McpDispatcher(), state))
    assert denied["result"]["isError"] and denied["result"]["structuredContent"]["policy"]["rule_id"] == "idempotency_key_mismatch"
    assert asyncio.run(mcp_server.handle_line('{"jsonrpc":"2.0","method":"notifications/initialized"}',
                                              principal, McpDispatcher(), state)) is None


def test_official_mcp_sdk_client_interop(db_session, founder_auth, mock_redis, mock_external_apis):
    """The official `mcp` client (which validates structuredContent against outputSchema) works end to end."""
    httpx2 = pytest.importorskip("httpx2")
    sdk_http = pytest.importorskip("mcp.client.streamable_http")
    from mcp import ClientSession

    from main import create_application

    app = create_application()

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://elevare.test",
                                      headers={"Authorization": f"Bearer {founder_auth['access_token']}"}) as http:
            async with sdk_http.streamable_http_client("http://elevare.test/mcp", http_client=http,
                                                       terminate_on_close=False) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    called = await session.call_tool("find_funding_options", {"domain": "SaaS", "stage": "seed"})
                    return listed, called

    try:
        listed, called = asyncio.run(asyncio.wait_for(scenario(), timeout=60))
    except (ImportError, AttributeError, TypeError) as exc:  # SDK API drift, not a server defect
        pytest.skip(f"official MCP client API not usable here: {exc}")
    assert len(listed.tools) == 11
    is_error = getattr(called, "is_error", getattr(called, "isError", None))
    structured = getattr(called, "structured_content", getattr(called, "structuredContent", None))
    assert is_error is False and structured["ok"] is True
