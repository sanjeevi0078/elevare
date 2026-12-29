// Elevare Operator Console. Plain ES module, no dependencies, no CDN.
// Security rules: server data is rendered with textContent only (no HTML string parsing); tokens live
// in sessionStorage and only ever travel in the Authorization header (never in a URL).

const API = {
  login: "/api/v1/auth/login",
  refresh: "/api/v1/auth/refresh",
  me: "/api/v1/auth/me",
  runs: "/api/v1/agent/runs",
  run: (id) => `/api/v1/agent/runs/${encodeURIComponent(id)}`,
  runStream: (id) => `/api/v1/agent/runs/${encodeURIComponent(id)}/stream`,
  artifact: (id) => `/api/v1/agent/artifacts/${encodeURIComponent(id)}`,
  approvals: "/api/v1/agent/approvals",
  decision: (id) => `/api/v1/agent/approvals/${encodeURIComponent(id)}/decision`,
  verify: "/api/v1/agent/citations/verify",
  memory: "/api/v1/agent/memory",
  chunks: "/api/v1/admin/chunks",
  policy: "/api/v1/admin/policy",
  decisions: "/api/v1/admin/policy/decisions",
};
const TERMINAL = new Set(["COMPLETED", "FAILED", "DEAD_LETTERED", "AWAITING_APPROVAL"]);
const $ = (sel) => document.querySelector(sel);
const store = window.sessionStorage;

// ---------------------------------------------------------------- auth + fetch
function session() {
  try { return JSON.parse(store.getItem("elevare.session") || "null"); } catch { return null; }
}
function saveSession(tok) { store.setItem("elevare.session", JSON.stringify(tok)); }
function clearSession() { store.removeItem("elevare.session"); }

async function refreshTokens() {
  const s = session();
  if (!s?.refresh_token) return false;
  const r = await fetch(API.refresh, { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ refresh_token: s.refresh_token }) });
  if (!r.ok) return false;
  saveSession(await r.json());
  return true;
}

async function api(path, opts = {}, retried = false) {
  const s = session();
  const headers = { Accept: "application/json", ...(opts.headers || {}) };
  if (s?.access_token) headers.Authorization = `Bearer ${s.access_token}`;
  if (opts.json !== undefined) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const r = await fetch(path, { ...opts, headers });
  if (r.status === 401 && !retried && (await refreshTokens())) return api(path, opts, true);
  if (r.status === 401) { signOut(); throw new Error("Session expired, please sign in again."); }
  const body = r.headers.get("content-type")?.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new Error(body?.message || body?.detail || `HTTP ${r.status}`);
  return body;
}

// ---------------------------------------------------------------- tiny DOM helpers
function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined && text !== null) n.textContent = String(text);
  if (cls) n.className = cls;
  return n;
}
function row(cells) {
  const tr = document.createElement("tr");
  for (const c of cells) {
    const td = document.createElement("td");
    if (c instanceof Node) td.append(c); else td.textContent = c ?? "";
    tr.append(td);
  }
  return tr;
}
function fill(tbody, rows, empty = "Nothing here yet.") {
  tbody.replaceChildren(...(rows.length ? rows : [row([el("span", empty, "muted")])]));
}
function pill(text, kind) { return el("span", text, `pill ${kind || ""}`); }
function pretty(v) { return typeof v === "string" ? v : JSON.stringify(v, null, 2); }
function toast(msg, isError = false) {
  const t = $("#toast");
  t.textContent = msg; t.className = `toast ${isError ? "error" : ""}`; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { t.hidden = true; }, 4000);
}
function guard(fn) {
  return async (ev) => { ev?.preventDefault?.(); try { await fn(ev); } catch (e) { toast(e.message, true); } };
}
const isAdmin = () => session()?.role === "admin";

// ---------------------------------------------------------------- runs + live trace
let tracing = null;

async function streamRun(runId) {
  // EventSource cannot send Authorization headers, so read the SSE stream with fetch().
  // The endpoint replays unseen events and closes; reconnect with Last-Event-ID until terminal.
  const myTrace = Symbol("trace");
  tracing = myTrace;
  let lastId = "";
  $("#run-id").textContent = runId;
  $("#trace").replaceChildren();
  while (tracing === myTrace) {
    const headers = { Accept: "text/event-stream", Authorization: `Bearer ${session()?.access_token}` };
    if (lastId) headers["Last-Event-ID"] = lastId;
    const r = await fetch(API.runStream(runId), { headers });
    if (r.status === 401 && (await refreshTokens())) continue;
    if (!r.ok) throw new Error(`stream HTTP ${r.status}`);
    const reader = r.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.search(/\r?\n\r?\n/)) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx).replace(/^\r?\n\r?\n/, "");
        const ev = parseFrame(frame);
        if (ev.id) lastId = ev.id;
        if (ev.data) addTrace(ev);
      }
    }
    const run = await api(API.run(runId));
    showRun(run);
    if (TERMINAL.has(run.status)) break;
    await new Promise((res) => setTimeout(res, 1500));
  }
}

function parseFrame(frame) {
  const ev = { event: "message", data: "" };
  for (const line of frame.split(/\r?\n/)) {
    if (line.startsWith(":")) continue;
    const [k, ...rest] = line.split(":");
    const v = rest.join(":").replace(/^ /, "");
    if (k === "id") ev.id = v; else if (k === "event") ev.event = v; else if (k === "data") ev.data += v;
  }
  return ev;
}

function addTrace(ev) {
  let d = {};
  try { d = JSON.parse(ev.data); } catch { d = { payload: ev.data }; }
  const li = el("li");
  li.append(el("span", d.created_at ? new Date(d.created_at).toLocaleTimeString() : "", "muted"),
    pill(d.event_type || ev.event), el("strong", d.node_name || ""));
  if (d.payload && Object.keys(d.payload).length) li.append(el("pre", pretty(d.payload), "pre small"));
  $("#trace").append(li);
}

function showRun(run) {
  const kind = run.status === "COMPLETED" ? "ok" : run.status === "FAILED" || run.status === "DEAD_LETTERED" ? "bad"
    : run.status === "AWAITING_APPROVAL" ? "warn" : "";
  $("#run-status").replaceWith(Object.assign(pill(run.status, kind), { id: "run-status" }));
  $("#run-result").textContent = pretty(run.result_payload || run.error_message || "");
  if (run.status === "AWAITING_APPROVAL") toast("Run paused at the HITL gate: see Approvals.");
}

// ---------------------------------------------------------------- approvals
async function loadApprovals() {
  const status = $("#approval-status").value;
  const q = status ? `?status=${encodeURIComponent(status)}` : "";
  const { approvals } = await api(API.approvals + q);
  fill($("#approvals"), approvals.map((a) => {
    const actions = el("span");
    if (a.status === "PENDING") {
      const ok = el("button", "Approve", "small");
      const no = el("button", "Reject", "small danger");
      ok.addEventListener("click", guard(() => decide(a, "approve")));
      no.addEventListener("click", guard(() => decide(a, "reject")));
      actions.append(ok, no);
    } else {
      actions.append(pill(a.status, a.status === "APPROVED" ? "ok" : "bad"));
    }
    const risk = pill(a.risk_tier, a.requires_hitl ? "warn" : "");
    return row([el("code", a.tool_name), risk, a.source, el("pre", pretty(a.sanitized_args), "pre small"),
      a.created_at ? new Date(a.created_at).toLocaleString() : "", actions]);
  }), "No approvals with this status.");
}

async function decide(a, decision) {
  const reason = decision === "reject" ? (window.prompt("Reason for rejection (optional)") || undefined) : undefined;
  const res = await api(API.decision(a.id), { method: "POST", json: { decision, reason } });
  toast(`${a.tool_name}: ${decision}d${res.resume_mode === "mcp_recall" ? " (MCP client must re-call the tool)" : ""}`);
  await loadApprovals();
}

// ---------------------------------------------------------------- citations + memory
async function verifyCitations(ev) {
  const f = new FormData(ev.target);
  const allowed = String(f.get("allowed") || "").split(",").map((s) => s.trim()).filter(Boolean);
  const body = { answer: String(f.get("answer")) };
  if (allowed.length) body.allowed_citation_ids = allowed;
  const r = await api(API.verify, { method: "POST", json: body });
  $("#verify-summary").replaceChildren(pill(r.ok ? "verified" : "NOT verified", r.ok ? "ok" : "bad"),
    el("span", ` ${r.cited.length} cited · ${r.fabricated.length} fabricated · ${r.cross_tenant.length} cross-tenant · ${r.quarantined.length} quarantined`));
  fill($("#verify-rows"), r.citations.map((c) => row([el("code", c.citation_id),
    pill(c.status, c.status === "valid" ? "ok" : "bad"), c.source, c.injection_flag === null ? "" : String(c.injection_flag),
    c.excerpt || ""])), "No [cit:...] markers found in the answer.");
}

async function loadChunks() {
  if (!isAdmin()) return;
  const flaggedOnly = $("#chunks-flagged").checked;
  const base = await api(`${API.chunks}?limit=100`);
  const chunks = flaggedOnly ? base.chunks.filter((c) => c.injection_flag || c.quarantined) : base.chunks;
  fill($("#chunks"), chunks.map((c) => row([el("code", c.citation_id), c.source,
    c.injection_flag ? pill("flagged", "bad") : "", c.quarantined ? pill("quarantined", "bad") : "",
    c.excerpt || el("span", "(withheld)", "muted")])), "No chunks.");
}

async function loadMemory(ev) {
  const q = ev?.target?.q?.value?.trim();
  const res = await api(q ? `${API.memory}?q=${encodeURIComponent(q)}` : API.memory);
  const items = res.results || [];
  fill($("#memory"), items.map((m) => row([el("code", m.memory_id || m.id), m.memory_type, m.summary])),
    "No episodic memories for this workspace.");
}

// ---------------------------------------------------------------- policy + audit
async function loadPolicy() {
  if (!isAdmin()) return;
  const p = await api(API.policy);
  $("#policy-version").textContent = p.version;
  $("#policy-sha").textContent = String(p.sha256 || "").slice(0, 16);
  const nodes = Object.entries(p.document.nodes || {});
  fill($("#policy-nodes"), nodes.map(([n, tools]) => row([el("code", n), tools.join(", ") || "(none)"])));
}

async function loadAudit() {
  if (!isAdmin()) return;
  const effect = $("#audit-effect").value;
  const r = await api(`${API.decisions}?limit=100${effect ? `&effect=${encodeURIComponent(effect)}` : ""}`);
  fill($("#audit"), r.decisions.map((d) => row([d.created_at ? new Date(d.created_at).toLocaleString() : "",
    el("code", d.tool_name), d.node || "", pill(d.effect, d.effect === "allow" ? "ok" : d.effect === "deny" ? "bad" : "warn"),
    d.rule_id, d.resolution || ""])), "No policy decisions yet.");
}

// ---------------------------------------------------------------- shell
const loaders = { approvals: loadApprovals, citations: () => Promise.all([loadMemory(), loadChunks()]),
  policy: () => Promise.all([loadPolicy(), loadAudit()]) };

function show(view) {
  for (const b of document.querySelectorAll(".tabs [role=tab]")) b.setAttribute("aria-selected", String(b.dataset.view === view));
  for (const s of document.querySelectorAll(".view")) s.hidden = s.id !== `view-${view}`;
  loaders[view]?.().catch((e) => toast(e.message, true));
}

function signOut() {
  tracing = null; clearSession();
  $("#app").hidden = true; $("#login").hidden = false; $("#logout").hidden = true; $("#who").textContent = "";
}

async function signedIn() {
  const me = await api(API.me);
  $("#who").textContent = `${me.email || me.name || "user"} · ${me.role} · tenant ${String(me.tenant_id).slice(0, 8)}`;
  for (const n of document.querySelectorAll("[data-admin]")) n.hidden = me.role !== "admin";
  $("#login").hidden = true; $("#app").hidden = false; $("#logout").hidden = false;
  show("runs");
}

function wire() {
  $("#login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    $("#login-error").textContent = "";
    const r = await fetch(API.login, { method: "POST", body: new URLSearchParams(new FormData(ev.target)) });
    if (!r.ok) { $("#login-error").textContent = "Sign-in failed."; return; }
    saveSession(await r.json());
    ev.target.reset();
    signedIn().catch((e) => toast(e.message, true));
  });
  $("#logout").addEventListener("click", signOut);
  for (const b of document.querySelectorAll(".tabs [role=tab]")) b.addEventListener("click", () => show(b.dataset.view));
  $("#run-form").addEventListener("submit", guard(async (ev) => {
    const f = new FormData(ev.target);
    const run = await api(API.runs, { method: "POST", json: { raw_idea: f.get("raw_idea"), team_id: f.get("team_id") || "default" } });
    toast(`Run ${run.run_id} queued`);
    streamRun(run.run_id).catch((e) => toast(e.message, true));
  }));
  $("#open-run-form").addEventListener("submit", guard(async (ev) => {
    streamRun(new FormData(ev.target).get("run_id")).catch((e) => toast(e.message, true));
  }));
  $("#artifact-form").addEventListener("submit", guard(async (ev) => {
    $("#artifact").textContent = pretty(await api(API.artifact(new FormData(ev.target).get("artifact_id"))));
  }));
  $("#approvals-refresh").addEventListener("click", guard(loadApprovals));
  $("#approval-status").addEventListener("change", guard(loadApprovals));
  $("#verify-form").addEventListener("submit", guard(verifyCitations));
  $("#chunks-refresh").addEventListener("click", guard(loadChunks));
  $("#chunks-flagged").addEventListener("change", guard(loadChunks));
  $("#memory-form").addEventListener("submit", guard(loadMemory));
  $("#memory-refresh").addEventListener("click", guard(() => loadMemory()));
  $("#audit-refresh").addEventListener("click", guard(loadAudit));
  $("#audit-effect").addEventListener("change", guard(loadAudit));
  if (session()?.access_token) signedIn().catch(() => signOut());
}

wire();
