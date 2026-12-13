// The dashboard: one EventSource, a small state object, and a render function per part.
// All text goes in through textContent, never innerHTML, so nothing a message says can inject markup.
"use strict";

const state = { status: {}, chat: [], inbox: [], outbox: [], timers: [], approvals: [], tool_calls: [], turns: [], memory: {} };
let serverSkew = 0;           // server clock minus browser clock, in ms
let currentTab = "live";

const $ = (id) => document.getElementById(id);

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid);
  return el;
}

const pill = (text) => h("span", { class: "pill " + text }, text);
const when = (ts) => (ts ? new Date(ts).toLocaleTimeString([], { hour12: false }) : "");
const nowMs = () => Date.now() + serverSkew;

function countdown(ts) {
  if (!ts) return "";
  let s = Math.round((new Date(ts).getTime() - nowMs()) / 1000);
  if (s <= 0) return "due";
  const out = [];
  if (s >= 3600) { out.push(Math.floor(s / 3600) + "h"); s %= 3600; }
  if (s >= 60) { out.push(Math.floor(s / 60) + "m"); s %= 60; }
  if (!out.length || s) out.push(s + "s");
  return out.join(" ");
}

async function post(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => ({}));
    alert(detail.detail || "request failed: " + res.status);
  }
  return res;
}

const decide = (id, what) => post(`/api/approvals/${id}/${what}`);

function approvalButtons(id) {
  return h("span", { class: "actions" },
    h("button", { class: "good small", type: "button", onclick: () => decide(id, "approve") }, "✅ Approve"),
    h("button", { class: "bad small", type: "button", onclick: () => decide(id, "deny") }, "❌ Deny"));
}

// --- header, banner, pipeline -------------------------------------------------------------------

function renderHeader() {
  const s = state.status;
  if (!s.engine) return;
  $("engine").textContent = `engine: ${s.engine} · ${s.model}`;
  const alive = $("worker");
  alive.replaceChildren(h("span", { class: "dot" + (s.worker_alive ? " on" : "") }), s.worker_alive ? "worker alive" : "worker silent");
  const quiet = $("quiet");
  quiet.hidden = !s.quiet_hours;
  quiet.textContent = s.quiet_now ? `quiet hours now (${s.quiet_hours})` : `quiet ${s.quiet_hours}`;
  quiet.className = "badge" + (s.quiet_now ? " pill held" : "");
  $("today").textContent = `today ${s.turns_today}/${s.turn_cap} turns · ${s.tokens_in}+${s.tokens_out} tokens · ~$${s.cost_usd.toFixed(4)}`;
  const toggle = $("toggle");
  toggle.textContent = s.paused ? "▶ Resume" : "⏸ Pause";
  toggle.className = s.paused ? "primary" : "";
  document.title = (s.pending_approvals ? `(${s.pending_approvals}) ` : "") + "aoh · always-on harness";
  renderUptime();
}

function renderUptime() {
  const started = state.status.started_at;
  if (!started) return;
  const s = Math.max(0, Math.round((nowMs() - new Date(started).getTime()) / 1000));
  $("uptime").textContent = s < 3600 ? `up ${Math.floor(s / 60)}m ${s % 60}s` : `up ${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
}

function renderBanner() {
  const shown = new Set(state.chat.filter((m) => m.approval_id).map((m) => m.approval_id));
  const waiting = state.approvals.filter((a) => a.status === "pending" && !shown.has(a.id));
  $("banner").hidden = !waiting.length;
  $("banner").replaceChildren(...waiting.map((a) =>
    h("div", { class: "ask" }, h("b", {}, `🔐 #${a.id} (${a.channel})`), h("pre", {}, "May I " + a.summary + "?"), approvalButtons(a.id))));
}

function renderPipeline() {
  const s = state.status;
  if (!s.engine) return;
  const set = (id, big, small, busy) => {
    const el = $(id);
    el.querySelector("b").textContent = big;
    el.querySelector("span").textContent = small;
    el.classList.toggle("busy", !!busy);
  };
  set("st-inbox", s.queued, s.claimed ? `${s.claimed} claimed` : "queued", s.queued);
  const turn = s.running_turns[0];
  set("st-worker", s.paused ? "⏸" : s.running_turns.length ? "▶" : "·", s.paused ? "paused" : turn ? `turn #${turn.id} (${turn.lane})` : "idle", turn);
  const held = s.outbox_held ? ` · ${s.outbox_held} held` : "";
  set("st-outbox", s.outbox_pending, "pending" + held + (s.outbox_dead ? ` · ${s.outbox_dead} dead` : ""), s.outbox_pending);
}

// --- chat ---------------------------------------------------------------------------------------

function renderChat() {
  const box = $("messages");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.replaceChildren(...state.chat.map((m) => {
    const kind = m.who === "you" ? "" : m.kind;
    const meta = [when(m.created_at)];
    if (m.status && !["done", "sent"].includes(m.status)) meta.push(m.status);
    const node = h("div", { class: `msg ${m.who} ${kind}` }, m.body);
    if (m.kind === "approval") {
      node.append(m.approval_status === "pending" ? approvalButtons(m.approval_id) : h("div", {}, pill(m.approval_status || "expired")));
    }
    node.append(h("span", { class: "meta" }, meta.join(" · ")));
    return node;
  }));
  if (atBottom) box.scrollTop = box.scrollHeight;
}

// --- tabs ---------------------------------------------------------------------------------------

function table(head, rows, empty) {
  if (!rows.length) return h("div", { class: "empty" }, empty);
  return h("table", {}, h("thead", {}, h("tr", {}, head.map((t) => h("th", {}, t)))), h("tbody", {}, rows));
}

const td = (...kids) => h("td", {}, ...kids);
const wide = (text, mono) => h("td", { class: "wide" + (mono ? " mono" : "") }, text);

const TABS = {
  live: ["Live turn", () => {
    const rows = state.tool_calls.map((c) => h("tr", {},
      td(when(c.created_at)), td("#" + c.turn_id), td(c.tool), wide(c.input_json, true), td(pill(c.decision)), td(h("span", { class: "rule" }, c.rule || ""))));
    return table(["time", "turn", "tool", "input", "decision", "rule"], rows, "No tool calls yet. Try “run ls” or “write notes.txt: hello”.");
  }],
  inbox: ["Inbox", () => table(["id", "source", "lane", "status", "body", "created"],
    state.inbox.map((r) => h("tr", {}, td(r.id), td(r.source), td(r.lane), td(pill(r.status)), wide(r.body + (r.error ? `  [${r.error}]` : "")), td(when(r.created_at)))), "The inbox is empty.")],
  outbox: ["Outbox", () => table(["id", "channel", "kind", "status", "body", "tries"],
    state.outbox.map((r) => h("tr", {}, td(r.id), td(r.channel), td(r.kind + (r.urgent ? " ‼" : "")),
      td(pill(r.status), r.status === "held" ? h("div", { class: "muted" }, "until " + when(r.next_attempt_at)) : null),
      wide(r.body + (r.last_error ? `  [${r.last_error}]` : "")), td(r.attempts))), "Nothing has been queued to send.")],
  timers: ["Timers", () => table(["id", "kind", "next fire", "in", "owner", "prompt", ""],
    state.timers.map((t) => h("tr", {}, td(t.id), td(t.kind + (t.kind === "once" ? "" : " " + t.spec)), td(when(t.next_fire_at)),
      td(t.status === "active" ? countdown(t.next_fire_at) : pill(t.status)), td(t.owner), wide(t.prompt),
      td(t.status === "active" && t.owner !== "system" ? h("button", { class: "small", type: "button", onclick: () => post(`/api/timers/${t.id}/cancel`) }, "cancel") : null))),
    "No timers. Try “remind me in 2 minutes to stretch”.")],
  approvals: ["Approvals", () => table(["id", "status", "channel", "request", "rule", "via", ""],
    state.approvals.map((a) => h("tr", {}, td(a.id), td(pill(a.status)), td(a.channel), wide(a.summary, true), td(h("span", { class: "rule" }, a.rule || "")),
      td(a.decided_via || ""), td(a.status === "pending" ? approvalButtons(a.id) : null))), "No approvals yet. Try “push to github”.")],
  memory: ["Memory", () => {
    const m = state.memory;
    return h("div", {},
      h("h2", {}, `core.md (${(m.core || "").length}/${m.core_cap})`), h("pre", {}, (m.core || "").trim() || "(empty)"),
      h("h2", {}, `index.md (${(m.index || "").length}/${m.index_cap})`), h("pre", {}, (m.index || "").trim() || "(empty)"),
      h("h2", {}, "notes"), h("div", { class: "muted" }, (m.notes || []).join(", ") || "(none)"));
  }],
  ledger: ["Ledger", () => table(["turn", "lane", "status", "session", "tools", "tokens in/out", "took", "started"],
    state.turns.map((t) => h("tr", {}, td("#" + t.id), td(t.lane), td(pill(t.status)), td((t.session_id || "") + (t.resumed ? " (resumed)" : " (fresh)")),
      td(t.tool_calls), td(`${t.input_tokens ?? "-"} / ${t.output_tokens ?? "-"}`),
      td(t.ended_at ? Math.max(0, Math.round((new Date(t.ended_at) - new Date(t.started_at)) / 1000)) + "s" : "…"), td(when(t.started_at)))), "No turns yet.")],
};

function renderTabs() {
  const s = state.status;
  const badge = { approvals: s.pending_approvals, inbox: s.queued, outbox: s.outbox_held };
  $("tabs").replaceChildren(...Object.entries(TABS).map(([key, [label]]) =>
    h("button", { type: "button", class: key === currentTab ? "on" : "", role: "tab", onclick: () => { currentTab = key; renderTabs(); renderBody(); } },
      label, badge[key] ? h("span", { class: "count" }, badge[key]) : null)));
}

function renderBody() {
  const body = $("tab-body");
  const keepScroll = body.scrollTop;
  body.replaceChildren(TABS[currentTab][1]());
  body.scrollTop = keepScroll;
}

// --- wiring -------------------------------------------------------------------------------------

function applyUpdate(msg) {
  serverSkew = new Date(msg.server_time).getTime() - Date.now();
  Object.assign(state, msg.parts);
  renderHeader(); renderPipeline(); renderBanner(); renderTabs(); renderBody();
  if (msg.parts.chat) renderChat();
}

function connect() {
  const source = new EventSource("/api/events");
  source.addEventListener("update", (e) => applyUpdate(JSON.parse(e.data)));
  source.onerror = () => { $("worker").replaceChildren(h("span", { class: "dot" }), "disconnected, retrying…"); };
}

$("chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = $("chat-input");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  await post("/api/chat", { text });
});
$("toggle").addEventListener("click", () => post(state.status.paused ? "/api/resume" : "/api/pause"));

// Countdowns and the uptime tick once a second without waiting for the server.
setInterval(() => { renderUptime(); if (currentTab === "timers") renderBody(); }, 1000);
connect();
