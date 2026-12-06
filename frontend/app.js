// Legal bot client: WebSocket token pipeline + sources/debug panels.
const $ = (s) => document.querySelector(s);
// anonymous per-browser id: your chats are saved under it, so you can go back to them (no account needed)
const UID = (() => { try { let u = localStorage.getItem("legalbot_uid"); if (!u) { u = (crypto.randomUUID?.() || String(Math.random()).slice(2)).replace(/-/g, ""); localStorage.setItem("legalbot_uid", u); } return u; } catch { return "anon"; } })();
const store = { get: (k) => { try { return localStorage.getItem(k) || ""; } catch { return ""; } }, set: (k, v) => { try { v ? localStorage.setItem(k, v) : localStorage.removeItem(k); } catch {} } };
const state = { ws: null, sessionId: null, busy: false, current: null, answers: {}, status: null, fm: {} };

// ---------------------------------------------------------------- markdown
// The bot tags general-knowledge sentences "[background]" for the accuracy checks; readers don't need to see it
// (the notice line at the top of the answer already says when it goes beyond the knowledge base).
const clean = (t) => (t || "")
  .replace(/^[^\n]{0,80}\b(?:marked|tagged|labell?ed)\s+\[background\][^\n]*\n?/gim, "")   // the note explaining the tag
  .replace(/^([ \t]*(?:[-*>]|\d+\.)?[ \t]*)\[background\][ \t]*/gim, "$1").replace(/[ \t]*\[background\]/gi, "");
function md(text) {
  let html;
  text = clean(text);
  try { html = DOMPurify.sanitize(marked.parse(text || "")); }
  catch { html = (text || "").replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])).replace(/\n/g, "<br>"); }
  return html.replace(/\[(S\d+)\]/g, '<span class="cite" data-label="$1">[$1]</span>');
}
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

// ---------------------------------------------------------------- websocket
function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws?uid=${UID}`);
  state.ws = ws;
  ws.onopen = () => { $("#conn").classList.add("on"); if (draft.id) wsSend({ type: "draft_open", draft_id: draft.id }); };
  ws.onclose = () => { $("#conn").classList.remove("on"); setBusy(false); setTimeout(connect, 1500); };
  ws.onmessage = (e) => onEvent(JSON.parse(e.data));
}
setInterval(() => state.ws?.readyState === 1 && state.ws.send(JSON.stringify({ type: "ping" })), 25000);

function onEvent(ev) {
  if (ev.draft_id !== undefined || ev.type?.startsWith?.("draft_")) return onDraftEvent(ev);
  const a = state.current;
  switch (ev.type) {
    case "session":
      if (state.sessionId !== ev.session_id) { state.sessionId = ev.session_id; loadSessions(); }
      if (a) a.trace_id = ev.trace_id;
      break;
    case "status":
      $("#stage").textContent = { understanding: "Understanding question…", retrieving: "Searching knowledge base…", generating: `Writing answer (${ev.provider})…` }[ev.stage] || ev.stage;
      break;
    case "meta": if (a) { a.meta = ev; renderMeta(a); } break;
    case "mode": if (a) { a.mode = ev.mode; renderMeta(a); } break;
    case "sources": if (a) { a.sources = ev.sources; a.confidence = ev.confidence; renderMeta(a); select(a); } break;
    case "reset": if (a) { a.text = ""; a.body.innerHTML = ""; } break;
    case "token":
      if (a) { a.text += ev.text; a.body.innerHTML = md(a.text); a.body.classList.add("typing"); scroll(); }
      break;
    case "error": if (a) a.error = ev.message; $("#stage").textContent = "⚠️ " + ev.message; break;
    case "stopped": if (a) { a.text += "\n\n_[stopped]_"; a.body.innerHTML = md(a.text); } setBusy(false); break;
    case "done":
      if (a) {
        if (ev.answer) a.text = ev.answer;
        Object.assign(a, { support: ev.support || {}, mode: ev.mode || a.mode, message_id: ev.message_id, trace_id: ev.trace_id || a.trace_id, validation: ev.validation, fallback: ev.fallback, timings: ev.timings_ms, total_ms: ev.total_ms });
        a.body.innerHTML = md(a.text); a.body.classList.remove("typing");
        renderMeta(a); select(a);
      }
      setBusy(false); $("#stage").textContent = ev.total_ms ? `Done in ${(ev.total_ms / 1000).toFixed(1)}s` : "";
      refreshStatus();
      break;
  }
}

// ---------------------------------------------------------------- chat
function addMsg(role, text) {
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  el.innerHTML = `<div class="bubble"></div><div class="meta-row"></div>`;
  $("#chat").appendChild(el);
  document.body.classList.add("has-chat");
  const body = el.querySelector(".bubble");
  if (role === "user") body.textContent = text; else body.innerHTML = md(text);
  scroll();
  return { el, body, metaEl: el.querySelector(".meta-row"), text: role === "user" ? text : (text || "") };
}
function scroll() { const c = $("#chat"); c.scrollTop = c.scrollHeight; }

function send() {
  const text = $("#input").value.trim();
  if (!text || state.busy || state.ws?.readyState !== 1) return;
  addMsg("user", text);
  const a = addMsg("assistant", "");
  a.body.classList.add("typing");
  const id = "a" + Date.now(); state.answers[id] = a; state.current = a;
  a.el.onclick = (e) => { if (!e.target.closest("button")) select(a); };
  state.ws.send(JSON.stringify({
    type: "ask", session_id: state.sessionId, message: text,
    ...(state.status?.public ? { api_key: store.get("legalbot_key_anthropic") } : {}),
    options: { intent: $("#opt-intent").value, topic: $("#opt-topic").value, provider: $("#opt-provider").value, strict: $("#opt-strict").checked },
  }));
  $("#input").value = ""; grow(); setBusy(true);
}
function setBusy(b) { state.busy = b; $("#send").hidden = b; $("#stop").hidden = !b; }
function clearChat() { document.querySelectorAll("#chat .msg").forEach((m) => m.remove()); document.body.classList.remove("has-chat"); }
function openDrawer(side) { document.body.classList.remove("left-open", "right-open"); if (side) document.body.classList.add(side + "-open"); }
function grow() { const t = $("#input"); t.style.height = "auto"; t.style.height = t.scrollHeight + "px"; }

function renderMeta(a) {
  const v = a.validation?.verdict;
  const chips = [];
  if (a.meta) {
    chips.push(`<span class="chip">${esc(a.meta.intent?.replace("_", " "))}</span>`);
    (a.meta.topics || []).forEach((t) => chips.push(`<span class="chip">${esc(t)}</span>`));
    if (a.meta.is_follow_up) chips.push(`<span class="chip" title="${esc(a.meta.rewritten_query)}">follow-up rewritten</span>`);
    if (a.meta.safety_flags?.length) chips.push(`<span class="badge warn">input flagged</span>`);
  }
  const MODES = { kb: ["pass", "From your knowledge base"], kb_low: ["warn", "Limited material in your knowledge base"],
    hybrid: ["warn", "Knowledge base + background knowledge"], web: ["warn", "Web sources (not in your knowledge base)"],
    chat: ["na", "General answer"] };
  if (a.mode && MODES[a.mode]) chips.unshift(`<span class="badge ${MODES[a.mode][0]}">${MODES[a.mode][1]}</span>`);
  if (a.validation?.word_limit) { const w = a.validation.words, L = a.validation.word_limit;
    chips.push(`<span class="badge ${w > L * 1.05 ? "warn" : "pass"}">${w} / ${L} words</span>`); }
  if (a.validation?.unsupported_authorities?.length) chips.push(`<span class="badge warn" title="${esc(a.validation.unsupported_authorities.join("; "))}">⚠︎ ${a.validation.unsupported_authorities.length} to verify</span>`);
  if (a.confidence != null) chips.push(`<span class="chip">confidence ${a.confidence.toFixed(2)}</span>`);
  if (a.fallback) chips.push(`<span class="badge warn">fallback: ${esc(a.fallback)}</span>`);
  if (v) chips.push(`<span class="badge ${v === "n/a" ? "na" : v}" title="${esc(JSON.stringify(a.validation))}">grounding ${esc(v)}</span>`);
  if (a.sources?.length) chips.push(`<button data-act="sources" title="Show sources and debug">Sources (${a.sources.length})</button>`);
  if (a.message_id && !a.fallback) chips.push(`<button data-act="draft" title="Open this answer as a draft you can edit (and later finish with the model)">${a.draft_id ? "✎ Open draft" : "✎ Edit together"}</button>`);
  if (a.message_id) chips.push(`<button data-act="up" title="Good answer">👍</button><button data-act="down" title="Bad answer">👎</button><button data-act="issue" title="File a debug issue">⚑ report</button>`);
  a.metaEl.innerHTML = chips.join("");
  a.metaEl.querySelectorAll("button").forEach((b) => (b.onclick = () => act(a, b.dataset.act, b)));
}

async function act(a, kind, btn) {
  if (kind === "issue") return openIssue(a);
  if (kind === "sources") { select(a); switchTab("sources"); return openDrawer("right"); }
  if (kind === "draft") return openDraft(a);
  fbFor = { a, rating: kind === "up" ? 1 : -1, btn };
  $("#fb-title").textContent = kind === "up" ? "👍 What was good?" : "👎 What was wrong?";
  $("#fb-comment").value = "";
  $("#fb-dlg").showModal();
}

function select(a) {
  document.querySelectorAll(".msg.selected").forEach((e) => e.classList.remove("selected"));
  a.el.classList.add("selected");
  renderSources(a);
  if (a.trace_id && a.validation) loadTrace(a.trace_id); else $("#tab-debug").innerHTML = `<p class="muted">Trace available when the answer finishes.</p>`;
}

function citeTitles(a) {   // hover an [S#] in the answer -> the exact passage it relies on
  a.body.querySelectorAll(".cite").forEach((c) => {
    const p = a.support?.[c.dataset.label]?.[0];
    if (p) c.title = p.passage;
  });
}

function renderSources(a) {
  citeTitles(a);
  const s = a.sources || [];
  $("#tab-sources").innerHTML = s.length ? s.map((x) => `
    <div class="src" id="src-${x.label}">
      <h4>[${x.label}] ${esc(x.title)}</h4>
      <div class="id">${esc(x.id)}</div>
      <div class="meta-row"><span class="chip">${esc(x.authority)}</span><span class="chip">${esc(x.kind)}</span>
        <span class="chip">${esc(x.retrieved_by)}</span><span class="chip">score ${x.score}</span></div>
      ${x.original_path ? `<div class="small muted">Original: ${esc(x.original_path)}</div>` : ""}
      ${(a.support?.[x.label] || []).map((p) => `<div class="support"><div class="support-label">Supports: “${esc(p.claim.slice(0, 160))}${p.claim.length > 160 ? "…" : ""}”</div><blockquote>${esc(p.passage)}</blockquote></div>`).join("")
        || (x.snippet ? `<div class="snip">${esc(x.snippet)}</div>` : "")}
    </div>`).join("") : `<p class="muted">No sources.</p>`;
}

document.addEventListener("click", (e) => {
  const c = e.target.closest(".cite"); if (!c) return;
  const m = c.closest(".msg"); const a = Object.values(state.answers).find((x) => x.el === m) || (draft.id && draft.a) || state.current;
  if (a) select(a);
  switchTab("sources"); openDrawer("right");
  const el = document.getElementById("src-" + c.dataset.label);
  if (el) { el.scrollIntoView({ behavior: "smooth", block: "center" }); el.classList.add("hl"); setTimeout(() => el.classList.remove("hl"), 1500); }
});

// ---------------------------------------------------------------- debug panel
async function loadTrace(id) {
  const t = await api(`/api/traces/${id}`).catch(() => null);
  if (!t) return;
  const d = t.retrieval_debug || {};
  const row = (k, v) => `<div class="kv"><b>${k}</b> ${esc(typeof v === "string" ? v : JSON.stringify(v))}</div>`;
  const bm = d.bm25 || {}, vec = d.vector || {};
  $("#tab-debug").innerHTML = `
    ${row("trace", t.trace_id)}${row("intent", `${t.intent} (${t.intent_confidence}) — ${t.intent_reason}`)}
    ${row("topics", t.topics)}${row("rewritten", t.rewritten_query)}${row("confidence", t.confidence)}
    ${row("validation", t.validation)}${row("timings ms", t.timings_ms)}${row("provider", t.provider_info || t.provider)}
    ${t.safety_flags?.length ? row("safety flags", t.safety_flags) : ""}
    ${d.topic_filter_relaxed ? row("note", "topic filter relaxed (no hits in routed topic)") : ""}
    <h5>FM1 · BM25 tokens</h5>
    ${row("query tokens", bm.query_tokens)}${row("synonyms added", bm.synonym_expansions)}${row("missing in KB", bm.missing_tokens)}
    <table class="dbg"><tr><th>#</th><th>section</th><th>score</th><th>matched</th></tr>
      ${(bm.hits || []).slice(0, 8).map((h, i) => `<tr><td>${i + 1}</td><td class="id">${esc(h.id)}</td><td>${h.score}</td><td>${esc(JSON.stringify(h.matched_tokens))}</td></tr>`).join("")}</table>
    <h5>FM2 · Vector chunks ${vec.enabled ? "" : "(disabled)"}</h5>
    <table class="dbg"><tr><th>#</th><th>source / chunk</th><th>dist</th></tr>
      ${(vec.hits || []).slice(0, 8).map((h, i) => `<tr><td>${i + 1}</td><td class="id">${esc(h.source)} · c${h.chunk_index}</td><td>${h.distance}</td></tr>`).join("")}</table>
    <h5>Fusion → rerank</h5>
    <table class="dbg"><tr><th>section</th><th>by</th><th>bm25#</th><th>vec#</th><th>rerank</th></tr>
      ${(d.fused || []).map((f) => `<tr><td class="id">${esc(f.id)}</td><td>${f.by.join("+")}</td><td>${f.bm25_rank ?? ""}</td><td>${f.vec_rank ?? ""}</td><td>${f.rerank ?? ""}</td></tr>`).join("")}</table>`;
}

async function loadTraces() {
  const ts = await api("/api/traces?limit=60");
  $("#tab-traces").innerHTML = ts.map((t) => `<div class="trace-row" data-id="${t.trace_id}">
      <div>${esc((t.question || "").slice(0, 90))}</div>
      <div class="muted">${esc(t.intent)} · conf ${t.confidence ?? "–"} · ${esc(t.validation_verdict)}${t.fallback ? " · " + esc(t.fallback) : ""}</div></div>`).join("") || `<p class="muted">No logs yet.</p>`;
  $("#tab-traces").querySelectorAll(".trace-row").forEach((r) => (r.onclick = () => { loadTrace(r.dataset.id); switchTab("debug"); }));
}

function switchTab(name) {
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === "tab-" + name));
  if (name === "traces") loadTraces();
}
document.querySelectorAll(".tabs button").forEach((b) => (b.onclick = () => switchTab(b.dataset.tab)));

// ---------------------------------------------------------------- feedback (thumbs + comment)
let fbFor = null;
$("#fb-save").onclick = async () => {
  if (!fbFor) return;
  const { a, rating, btn } = fbFor;
  const r = await api("/api/feedback", "POST", { message_id: a.message_id, session_id: state.sessionId, rating, comment: $("#fb-comment").value });
  btn.textContent = rating > 0 ? "✅" : "📝";
  $("#stage").textContent = r.saved ? `Feedback saved → ${r.saved}` : "Feedback saved";
};

// ---------------------------------------------------------------- issues
let issueFor = null;
function openIssue(a) {
  issueFor = a;
  $("#issue-fm").innerHTML = Object.entries(state.fm).map(([k, v]) => `<option value="${k}">${k} — ${esc(v)}</option>`).join("");
  $("#issue-note").value = ""; $("#issue-expected").value = "";
  $("#issue-dlg").showModal();
}
$("#issue-save").onclick = async () => {
  if (!issueFor?.trace_id) return;
  const r = await api("/api/issues", "POST", { trace_id: issueFor.trace_id, failure_mode: $("#issue-fm").value, note: $("#issue-note").value, expected_source: $("#issue-expected").value });
  $("#stage").textContent = `Issue saved → ${r.folder}`;
};

// ---------------------------------------------------------------- sessions + status
async function loadSessions() {
  const ss = await api("/api/sessions");
  $("#sessions").innerHTML = ss.map((s) => `<li data-id="${s.id}" class="${s.id === state.sessionId ? "active" : ""}"><span>${esc(s.title)}</span><button class="del" title="Delete">×</button></li>`).join("");
  $("#sessions").querySelectorAll("li").forEach((li) => {
    li.onclick = (e) => e.target.classList.contains("del") ? delSession(li.dataset.id) : openSession(li.dataset.id);
  });
}
async function openSession(id) {
  state.sessionId = id; clearChat(); openDrawer(null);
  closeDraft();
  const [msgs, drafts] = await Promise.all([api(`/api/sessions/${id}`), api(`/api/sessions/${id}/drafts`).catch(() => ({}))]);
  for (const m of msgs) {
    const a = addMsg(m.role, m.content);
    if (m.role === "assistant") {
      Object.assign(a, { draft_id: drafts[m.id], support: m.meta.support || {}, mode: m.meta.mode, message_id: m.id, trace_id: m.meta.trace_id, validation: m.meta.validation, fallback: m.meta.fallback, confidence: m.meta.confidence, meta: { intent: m.meta.intent, topics: [] }, sources: m.meta.sources });
      state.answers["m" + m.id] = a;
      renderMeta(a); a.el.onclick = (e) => { if (!e.target.closest("button")) select(a); };
    }
  }
  loadSessions();
}
async function delSession(id) {
  if (!confirm("Delete this chat?")) return;
  await api(`/api/sessions/${id}`, "DELETE");
  if (id === state.sessionId) newChat();
  loadSessions();
}
function newChat() { closeDraft(); state.sessionId = null; clearChat(); openDrawer(null); $("#tab-sources").innerHTML = ""; $("#tab-debug").innerHTML = ""; loadSessions(); }

async function refreshStatus() {
  const s = await api("/api/status"); state.status = s;
  if (s.public) {
    document.body.classList.add("public");
    s.settings.keys_set = store.get("legalbot_key_anthropic") ? ["anthropic"] : [];
  }
  $("#topics").innerHTML = s.topics.map((t) => `<li><span>${esc(t.name)}</span><span class="date" title="last indexed ${esc(t.last_indexed)}">upd ${esc(t.last_updated || "–")}</span></li>`).join("") || `<li class="muted">No topics yet</li>`;
  const ix = s.index;
  $("#kb-meta").innerHTML = ix ? `${ix.sections} sections · ${ix.chunks} chunks${ix.vector ? "" : " · vector off"}<br>Open: ${s.open_items.knowledge_gaps} knowledge gaps · ${s.open_items.user_feedback} feedback` : "Index not built yet";
  const topicSel = $("#opt-topic"), cur = topicSel.value;
  topicSel.innerHTML = `<option value="">Auto-route</option>` + s.topics.map((t) => `<option value="${t.slug}">${esc(t.name)}</option>`).join("");
  topicSel.value = cur;
  for (const sel of [$("#opt-provider"), $("#set-provider")]) {
    const c = sel.value;
    sel.innerHTML = s.providers.map((p) => `<option value="${p}">${p}${s.settings.keys_set.includes(p) ? " 🔑" : ""}</option>`).join("");
    sel.value = c || s.settings.provider;
  }
}

$("#open-settings").onclick = () => { $("#set-provider").value = $("#opt-provider").value; $("#settings-dlg").showModal(); };
$("#save-settings").onclick = async () => {
  const key = $("#set-key").value;
  if (state.status?.public) {   // public site: the key never leaves your browser except with your own questions
    if (key) store.set("legalbot_key_" + $("#set-provider").value, key);
    $("#set-key").value = ""; $("#opt-provider").value = $("#set-provider").value; refreshStatus(); return;
  }
  await api("/api/settings", "POST", { provider: $("#set-provider").value, model: $("#set-model").value, ...(key ? { api_key: key, remember_key: $("#set-remember").checked } : {}) });
  $("#set-key").value = ""; $("#opt-provider").value = $("#set-provider").value; refreshStatus();
};
$("#opt-provider").onchange = () => api("/api/settings", "POST", { provider: $("#opt-provider").value });
$("#opt-strict").onchange = () => api("/api/settings", "POST", { strict: $("#opt-strict").checked });

async function api(url, method = "GET", body) {
  const headers = { "X-Legalbot-User": UID, ...(body ? { "Content-Type": "application/json" } : {}) };
  const r = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined });
  if (!r.ok) throw new Error(`${r.status}`);
  return r.json();
}

// ---------------------------------------------------------------- fix knowledge gaps (Claude job)
async function fixStatus() {
  const s = await api("/api/fix-gaps").catch(() => null);
  if (!s) return;
  const txt = s.running ? `Running: ${s.step || "…"}`
    : s.state === "done" ? `Last run done · report: ${s.report}`
    : s.state === "error" ? `Last run failed: ${s.step}` : "Not run yet";
  $("#fix-status").textContent = `${s.open_gaps} open gaps · ${txt}`;
  $("#fix-gaps").disabled = s.running || !s.open_gaps;
  if (s.running) setTimeout(fixStatus, 5000);
}
$("#fix-gaps").onclick = async () => {
  if (!confirm("Claude (Sonnet, your Claude login) will look up the missing cases/Acts on official sites, download them into the knowledge base and write a report in logging/gap_fixes/ (every fix is also listed in logging/LOG.md). This uses your Claude plan's usage. Continue?")) return;
  await api("/api/fix-gaps", "POST");
  fixStatus();
};
$("#menu-btn").addEventListener("click", fixStatus);

// ---------------------------------------------------------------- live draft (co-editing, docs/CO_EDITING.md)
// Each block is edited on its own. One edit per block is in flight at a time; its ack (block_updated with our req_id)
// gives the new rev, then any text typed meanwhile is sent on top of it. Edits address blocks by id, never offsets.
const draft = { id: null, a: null, limit: null, blocks: new Map(), order: [], reqs: 0, suggs: new Map() };
const wsSend = (m) => state.ws?.readyState === 1 && state.ws.send(JSON.stringify(m));

async function openDraft(a) {
  let st;
  try { st = await api("/api/drafts", "POST", { message_id: a.message_id }); }
  catch { $("#stage").textContent = "⚠️ Could not open the draft"; return; }
  a.draft_id = st.draft_id; renderMeta(a);
  draft.a = a; select(a);
  document.body.classList.add("drafting"); $("#draft").hidden = false; openDrawer(null);
  renderDraft(st);
  wsSend({ type: "draft_open", draft_id: st.draft_id });
}
function closeDraft() {
  if (!draft.id) return;
  flushAll();
  wsSend({ type: "draft_close", draft_id: draft.id });
  Object.assign(draft, { id: null, a: null, blocks: new Map(), order: [], suggs: new Map() });
  document.body.classList.remove("drafting"); $("#draft").hidden = true;
}
$("#draft-back").onclick = closeDraft;
$("#draft-copy").onclick = async () => {
  const t = await fetch(`/api/drafts/${draft.id}/markdown`, { headers: { "X-Legalbot-User": UID } }).then((r) => r.text());
  try { await navigator.clipboard.writeText(t); setSave("Copied"); } catch { setSave("Copy failed"); }
};
$("#draft-download").onclick = async () => {
  const t = await fetch(`/api/drafts/${draft.id}/markdown`, { headers: { "X-Legalbot-User": UID } }).then((r) => r.text());
  const url = URL.createObjectURL(new Blob([t], { type: "text/markdown" }));
  const el = Object.assign(document.createElement("a"), { href: url, download: ($("#draft-title").textContent || "draft").slice(0, 60) + ".md" });
  el.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
};

function renderDraft(st) {
  const editing = document.activeElement?.closest?.(".dblock")?.dataset.id;
  // keep text typed but not yet saved (e.g. while the connection was down); it is re-sent on top of the server copy
  const unsaved = draft.id === st.draft_id ? [...draft.blocks.values()].map((r) => [r.block_id, localText(r), r.text]).filter(([, l, t]) => l !== t) : [];
  draft.id = st.draft_id; draft.limit = st.word_limit; draft.blocks = new Map(); draft.order = [];
  $("#draft-title").textContent = st.title;
  $("#draft-blocks").innerHTML = "";
  for (const b of st.blocks) { addBlockEl(b, null); }
  draft.suggs = new Map();
  (st.suggestions || []).forEach(upsertSugg);
  mergeSources(st.sources || []);
  setWords(st.words); setSave("Saved");
  if (editing && draft.blocks.has(editing)) startEdit(editing);
  for (const [id, text] of unsaved) { const r = draft.blocks.get(id); if (r) { r.pending = text; if (r.el.classList.contains("editing")) r.el.querySelector("textarea").value = text; queueEdit(r); } }
}
function addBlockEl(b, afterId, where) {   // afterId: insert after that block; where === "top": first block; else append
  const el = document.createElement("div");
  el.className = `dblock ${b.author}`; el.dataset.id = b.block_id;
  el.innerHTML = `<div class="tools"><button data-t="ask" title="Ask the AI to revise this paragraph (select a passage first to point at it)">💬 Ask AI</button><button data-t="add" title="Add a paragraph below">+ ¶</button><button data-t="del" title="Delete this paragraph">Delete</button></div><div class="view"></div><textarea rows="1" spellcheck="true"></textarea><div class="note"></div><div class="ask" hidden></div><div class="suggs"></div>`;
  const rec = { ...b, el, inflight: null, pending: null, timer: null };
  draft.blocks.set(b.block_id, rec);
  const after = afterId && draft.blocks.get(afterId)?.el;
  if (after) after.after(el);
  else if (where === "top") $("#draft-blocks").prepend(el);
  else $("#draft-blocks").appendChild(el);
  draft.order = [...$("#draft-blocks").children].map((x) => x.dataset.id);
  renderView(rec);
  const ta = el.querySelector("textarea");
  el.querySelector(".view").onclick = (e) => { if (!e.target.closest(".cite, a")) startEdit(b.block_id); };
  ta.oninput = () => { autosize(ta); rec.timer && clearTimeout(rec.timer); setSave("Saving…"); rec.timer = setTimeout(() => queueEdit(rec), 600); };
  ta.onblur = () => { flush(rec); el.classList.remove("editing"); renderView(rec); };
  ta.onkeydown = (e) => { if (e.key === "Escape" || (e.key === "Enter" && (e.metaKey || e.ctrlKey))) { e.preventDefault(); ta.blur(); } };
  el.querySelector("[data-t=add]").onmousedown = (e) => e.preventDefault();
  el.querySelector("[data-t=add]").onclick = () => { flush(rec); wsSend({ type: "block_insert", draft_id: draft.id, after_block_id: b.block_id, text: "", req_id: "r" + ++draft.reqs }); draft.focusReq = "r" + draft.reqs; };
  el.querySelector("[data-t=ask]").onmousedown = (e) => { e.preventDefault(); rec.quote = selectionIn(el.querySelector(".view")); };
  el.querySelector("[data-t=ask]").onclick = () => openAsk(rec);
  el.querySelector("[data-t=del]").onmousedown = (e) => e.preventDefault();
  el.querySelector("[data-t=del]").onclick = () => { if (rec.text.trim() && !confirm("Delete this paragraph?")) return; wsSend({ type: "block_delete", draft_id: draft.id, block_id: b.block_id }); };
  return rec;
}
function renderView(rec) { rec.el.querySelector(".view").innerHTML = rec.text.trim() ? md(rec.text) : ""; rec.el.className = `dblock ${rec.author}${rec.el.classList.contains("editing") ? " editing" : ""}`; }
function autosize(ta) { ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px"; }
function startEdit(id) {
  const rec = draft.blocks.get(id); if (!rec) return;
  const ta = rec.el.querySelector("textarea");
  rec.el.classList.add("editing"); ta.value = rec.pending ?? rec.text; autosize(ta); ta.focus();
}
function localText(rec) { return rec.el.classList.contains("editing") ? rec.el.querySelector("textarea").value : (rec.pending ?? rec.text); }
function flush(rec) { if (rec.timer) { clearTimeout(rec.timer); rec.timer = null; } queueEdit(rec); }
function flushAll() { draft.blocks.forEach(flush); }
function queueEdit(rec) {
  rec.timer = null;
  const text = localText(rec);
  if (rec.inflight) { rec.pending = text; return; }
  if (text === rec.text) { rec.pending = null; return updateSave(); }
  rec.pending = text;
  rec.inflight = "r" + ++draft.reqs;
  wsSend({ type: "block_edit", draft_id: draft.id, block_id: rec.block_id, base_rev: rec.rev, text, req_id: rec.inflight });
  updateSave();
}
function updateSave() {
  const busy = [...draft.blocks.values()].some((r) => r.inflight || r.timer || (r.pending != null && r.pending !== r.text));
  setSave(busy ? "Saving…" : "Saved");
}
const setSave = (t) => ($("#draft-save").textContent = t);
function setWords(n) {
  const L = draft.limit;
  $("#draft-words").textContent = L ? `${n} / ${L} words` : `${n} words`;
  $("#draft-words").className = `badge ${L && n > L ? "warn" : "pass"}`;
}

function onDraftEvent(ev) {
  if (ev.draft_id && ev.draft_id !== draft.id) return;
  if (ev.words != null) setWords(ev.words);
  switch (ev.type) {
    case "draft_state": return renderDraft(ev);
    case "draft_error": setSave("⚠️ " + ev.message); $("#draft-ai").textContent = ""; return;
    case "block_updated": {
      const rec = draft.blocks.get(ev.block.block_id); if (!rec) return;
      const mine = ev.req_id && ev.req_id === rec.inflight;
      Object.assign(rec, { rev: ev.block.rev, text: ev.block.text, kind: ev.block.kind, author: ev.block.author });
      if (mine) { rec.inflight = null; if (rec.pending === rec.text) rec.pending = null; else if (rec.pending != null) queueEdit(rec); }
      else if (rec.el.classList.contains("editing")) rec.el.querySelector(".note").textContent = "Changed in another window; your version will replace it when saved.";
      if (!rec.el.classList.contains("editing")) renderView(rec);
      draft.suggs.forEach((g) => g.s.block_id === rec.block_id && g.s.status !== "streaming" && renderSugg(g));   // diff against the new text
      return updateSave();
    }
    case "edit_conflict": {   // our base_rev was old (another window saved first): resend our text on top of the latest
      const rec = draft.blocks.get(ev.block.block_id); if (!rec) return;
      Object.assign(rec, { rev: ev.block.rev, text: ev.block.text, inflight: null });
      return queueEdit(rec);
    }
    case "block_inserted": {
      if (draft.blocks.has(ev.block.block_id)) return;
      const rec = addBlockEl(ev.block, ev.after_block_id, ev.after_block_id ? null : "top");
      if (ev.req_id && ev.req_id === draft.focusReq) { draft.focusReq = null; startEdit(rec.block_id); }
      return;
    }
    case "suggestion": return upsertSugg(ev.suggestion);
    case "suggestion_text": {
      const g = draft.suggs.get(ev.suggestion_id); if (!g) return;
      g.text = ev.text; renderSugg(g); return;
    }
    case "ai_presence": {
      document.querySelectorAll(".dblock.ai-busy").forEach((x) => x.classList.remove("ai-busy"));
      (ev.block_ids || []).forEach((id) => draft.blocks.get(id)?.el.classList.add("ai-busy"));
      $("#draft-ai").textContent = ev.block_ids?.length ? `AI is ${ev.stage}…` : "";
      $("#draft-stop").hidden = !ev.block_ids?.length; return;
    }
    case "draft_sources": return mergeSources(ev.sources);
    case "block_deleted": {
      const rec = draft.blocks.get(ev.block_id); if (!rec) return;
      rec.el.remove(); draft.blocks.delete(ev.block_id); draft.order = draft.order.filter((x) => x !== ev.block_id);
      return updateSave();
    }
  }
}
window.addEventListener("beforeunload", () => draft.id && flushAll());

// ---- asking the AI: comment box -> draft_revise -> suggestion card (streams, then diff + accept / reject)
const PRESETS = ["More critical analysis", "Make it shorter", "Clearer and more concise", "Add a supporting authority", "Fix grammar and flow"];
function selectionIn(view) {
  const sel = window.getSelection();
  return sel && !sel.isCollapsed && view.contains(sel.anchorNode) && view.contains(sel.focusNode) ? sel.toString().trim().slice(0, 1500) : "";
}
function openAsk(rec) {
  const box = rec.el.querySelector(".ask");
  box.hidden = false;
  box.innerHTML = `${rec.quote ? `<div class="quote">“${esc(rec.quote.slice(0, 300))}${rec.quote.length > 300 ? "…" : ""}”</div>` : ""}
    <textarea placeholder="What should the AI change in this paragraph?"></textarea>
    <div class="row">${PRESETS.map((p) => `<button class="preset">${esc(p)}</button>`).join("")}</div>
    <div class="row"><button class="primary" data-go>Ask AI</button><button class="ghost" data-x>Cancel</button><span class="muted small">⌘/Ctrl+Enter to send</span></div>`;
  const ta = box.querySelector("textarea");
  box.querySelectorAll(".preset").forEach((b) => (b.onclick = () => { ta.value = b.textContent; ta.focus(); }));
  const go = () => { const c = ta.value.trim(); if (!c) return ta.focus(); askAI(rec.block_id, c, rec.quote || ""); box.hidden = true; box.innerHTML = ""; };
  box.querySelector("[data-go]").onclick = go;
  box.querySelector("[data-x]").onclick = () => { box.hidden = true; box.innerHTML = ""; };
  ta.onkeydown = (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); go(); } if (e.key === "Escape") box.querySelector("[data-x]").click(); };
  ta.focus();
}
function askAI(blockId, comment, quote) {
  const rec = draft.blocks.get(blockId); if (rec) flush(rec);   // the model should read what you just typed
  wsSend({ type: "draft_revise", draft_id: draft.id, block_ids: [blockId], comment, quote,
    ...(state.status?.public ? { api_key: store.get("legalbot_key_anthropic") } : {}),
    options: { provider: $("#opt-provider").value, strict: $("#opt-strict").checked } });
  $("#draft-ai").textContent = "Asking the AI…"; $("#draft-stop").hidden = false;
}
$("#draft-stop").onclick = () => { wsSend({ type: "draft_revise_stop", draft_id: draft.id }); $("#draft-ai").textContent = ""; $("#draft-stop").hidden = true; };

function upsertSugg(s) {
  const live = ["streaming", "open", "stale"].includes(s.status);
  let g = draft.suggs.get(s.id);
  if (!live) { if (g) { g.el.remove(); draft.suggs.delete(s.id); } return; }
  const rec = draft.blocks.get(s.block_id); if (!rec) return;
  if (!g) {
    g = { el: Object.assign(document.createElement("div"), { className: "sugg" }), text: s.new_text || "" };
    rec.el.querySelector(".suggs").appendChild(g.el); draft.suggs.set(s.id, g);
  }
  g.s = s; if (s.status !== "streaming") g.text = s.new_text;
  renderSugg(g);
}
function renderSugg(g) {
  const s = g.s, rec = draft.blocks.get(s.block_id), v = s.validation || {};
  g.el.className = `sugg ${s.status}`;
  if (s.status === "streaming") {
    g.el.innerHTML = `<div class="sugg-head">AI is writing a suggestion… <span class="muted">(${esc(s.comment.slice(0, 80))})</span></div><div class="view typing">${md(g.text)}</div>`;
    return;
  }
  const badges = [];
  if (v.unsupported_authorities?.length) badges.push(`<span class="badge warn" title="${esc(v.unsupported_authorities.join("; "))}">⚠︎ check: ${esc(v.unsupported_authorities.join("; "))}</span>`);
  if (v.invalid_labels?.length) badges.push(`<span class="badge fail">unknown citation ${esc(v.invalid_labels.join(", "))}</span>`);
  if (v.verdict && v.verdict !== "n/a") badges.push(`<span class="badge ${v.verdict}">grounding ${esc(v.verdict)}</span>`);
  const stale = s.status === "stale";
  g.attempt = s.parent_id ? ((draft.suggAttempt?.[s.parent_id] || 1) + 1) : 1;
  (draft.suggAttempt ||= {})[s.id] = g.attempt;
  g.el.innerHTML = `<div class="sugg-head">${stale ? "⚠︎ You changed this paragraph after the AI read it" : "AI suggestion"}${g.attempt > 1 ? ` · attempt ${g.attempt}` : ""}</div>
    <div class="reason">${esc(s.reason)}${s.comment ? ` <span class="muted">— you asked: “${esc(s.comment.slice(0, 120))}”</span>` : ""}</div>
    <div class="diff">${s.new_text.trim() ? wordDiff(rec ? rec.text : "", s.new_text) : `<del>${esc(rec ? rec.text : "")}</del> <i class="muted">(remove this paragraph)</i>`}</div>
    ${badges.length ? `<div class="row">${badges.join("")}</div>` : ""}
    <div class="row">${stale
      ? `<button class="ghost" data-a="regen">Regenerate</button><button class="ghost" data-a="force">Apply anyway</button><button class="ghost" data-a="drop">Dismiss</button>`
      : `<button class="primary" data-a="accept">Accept</button><button class="ghost" data-a="reject">Reject…</button>`}</div>
    <div class="why" hidden>
      <textarea placeholder="Why? e.g. too long, keep my example, wrong case, not critical enough (the AI tries again with this, and it is saved to improve future drafts)"></textarea>
      <div class="row"><button class="primary" data-a="retry">Try again</button><button class="ghost" data-a="drop">Just reject</button><span class="muted small">⌘/Ctrl+Enter = try again</span></div>
    </div>`;
  const why = g.el.querySelector(".why"), wta = why.querySelector("textarea");
  const reject = (retry) => {
    if (retry && rec) flush(rec);
    wsSend({ type: "suggestion_reject", draft_id: draft.id, suggestion_id: s.id, reason: wta.value.trim(), retry,
      ...(retry ? { ...(state.status?.public ? { api_key: store.get("legalbot_key_anthropic") } : {}), options: { provider: $("#opt-provider").value, strict: $("#opt-strict").checked } } : {}) });
    if (retry) { $("#draft-ai").textContent = "Asking the AI again…"; $("#draft-stop").hidden = false; }
  };
  g.el.querySelectorAll("[data-a]").forEach((b) => (b.onclick = () => {
    const a = b.dataset.a;
    if (a === "accept" || a === "force") { if (rec) flush(rec); wsSend({ type: "suggestion_accept", draft_id: draft.id, suggestion_id: s.id, force: a === "force" }); }
    else if (a === "reject") { why.hidden = false; wta.focus(); }
    else if (a === "retry") { if (!wta.value.trim()) { wta.placeholder = "Say what was wrong, so the AI can fix it"; return wta.focus(); } reject(true); }
    else if (a === "regen") reject(true);
    else reject(false);
  }));
  wta.onkeydown = (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); g.el.querySelector("[data-a=retry]").click(); } };
  citeTitles({ body: g.el, support: draft.a?.support });
}
function mergeSources(list) {
  const a = draft.a; if (!a || !list?.length) return;
  a.sources = a.sources || [];
  const have = new Set(a.sources.map((x) => x.label));
  list.forEach((x) => { if (!have.has(x.label)) { a.sources.push({ kind: "", retrieved_by: "revision", score: "", ...x }); have.add(x.label); } });
  renderSources(a);
}
// word-level diff (LCS); paragraphs are short, so the quadratic table is fine; very long ones fall back to old/new
function wordDiff(a, b) {
  const plain = (s) => clean(s).replace(/\*\*|__/g, "");   // compare what the reader sees, not markdown markers
  a = plain(a); b = plain(b);
  const A = a.match(/\s+|[^\s]+/g) || [], B = b.match(/\s+|[^\s]+/g) || [];
  if (A.length * B.length > 400000) return `<del>${esc(a)}</del><ins>${esc(b)}</ins>`;
  const n = A.length, m = B.length, L = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = A[i] === B[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = []; let i = 0, j = 0;
  const push = (t, s) => { const last = out[out.length - 1]; if (last && last[0] === t) last[1] += s; else out.push([t, s]); };
  while (i < n && j < m) {
    if (A[i] === B[j]) { push("=", A[i]); i++; j++; }
    else if (L[i + 1][j] >= L[i][j + 1]) push("-", A[i++]); else push("+", B[j++]);
  }
  while (i < n) push("-", A[i++]); while (j < m) push("+", B[j++]);
  return out.map(([t, s]) => t === "=" ? esc(s) : t === "-" ? `<del>${esc(s)}</del>` : `<ins>${esc(s)}</ins>`).join("")
    .replace(/\[(S\d+)\]/g, '<span class="cite" data-label="$1">[$1]</span>');
}

// ---------------------------------------------------------------- boot
$("#composer").onsubmit = (e) => { e.preventDefault(); send(); };
$("#input").addEventListener("input", grow);
$("#menu-btn").onclick = () => openDrawer(document.body.classList.contains("left-open") ? null : "left");
$("#scrim").onclick = () => openDrawer(null);
$("#close-panel").onclick = () => openDrawer(null);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") openDrawer(null); });
$("#input").addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
$("#stop").onclick = () => state.ws?.send(JSON.stringify({ type: "stop" }));
$("#new-chat").onclick = newChat;
(async () => {
  state.fm = await api("/api/failure-modes");
  await refreshStatus(); await loadSessions(); connect();
})();
