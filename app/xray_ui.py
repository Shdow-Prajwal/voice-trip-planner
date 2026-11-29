"""Self-contained HTML/CSS/JS for the Judge Audit X-Ray Dashboard (`/xray`).

Zero external CDN dependencies: works completely offline in a hackathon venue.
Strictly read-only with respect to bookings/money — the traveler remains 100%
screenless (voice only). Only the certificate signature/tamper verifier calls
`POST /certificate/verify` to prove cryptographic integrity live.
"""

from __future__ import annotations

XRAY_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Voice Trip Planner — Judge Audit X-Ray</title>
<style>
  :root {
    --bg: #080c14;
    --panel: #0f1624;
    --panel-2: #141d2f;
    --border: #22304a;
    --text: #e6edf7;
    --muted: #8b9bb4;
    --emerald: #10b981;
    --emerald-bg: rgba(16, 185, 129, 0.14);
    --amber: #f59e0b;
    --amber-bg: rgba(245, 158, 11, 0.14);
    --blue: #3b82f6;
    --blue-bg: rgba(59, 130, 246, 0.14);
    --purple: #a855f7;
    --purple-bg: rgba(168, 85, 247, 0.14);
    --rose: #f43f5e;
    --rose-bg: rgba(244, 63, 94, 0.14);
    --cyan: #06b6d4;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: radial-gradient(circle at top right, #101b33 0%, var(--bg) 55%);
    color: var(--text);
    font-family: var(--sans);
    line-height: 1.45;
  }
  .wrap { max-width: 1440px; margin: 0 auto; padding: 18px 22px 40px; }

  /* Top bar */
  .topbar {
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
    justify-content: space-between;
    padding: 14px 18px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 14px;
    margin-bottom: 16px;
  }
  .brand { display: flex; flex-direction: column; gap: 3px; }
  .brand-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .brand h1 { margin: 0; font-size: 18px; letter-spacing: 0.2px; }
  .tag {
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.7px;
    text-transform: uppercase;
    padding: 3px 8px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--panel-2);
    color: var(--cyan);
  }
  .sub { font-size: 12px; color: var(--muted); }
  .controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  select {
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 10px;
    font-size: 13px;
    font-family: var(--mono);
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 6px 12px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.4px;
  }
  .pill.ok { background: var(--emerald-bg); color: var(--emerald); border: 1px solid rgba(16,185,129,0.4); }
  .pill.bad { background: var(--rose-bg); color: var(--rose); border: 1px solid rgba(244,63,94,0.45); }
  .pill.live { background: var(--blue-bg); color: #60a5fa; border: 1px solid rgba(59,130,246,0.35); }
  .dot {
    width: 8px; height: 8px; border-radius: 50%; background: currentColor;
    animation: pulse 1.6s infinite;
  }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.35; } }

  /* Cards & Grid */
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 16px 18px;
    margin-bottom: 16px;
  }
  .card-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    margin-bottom: 12px;
  }
  .card-title {
    margin: 0;
    font-size: 13px;
    text-transform: uppercase;
    letter-spacing: 0.8px;
    color: var(--muted);
    font-weight: 700;
  }
  .grid-2 {
    display: grid;
    grid-template-columns: 1.05fr 1fr;
    gap: 16px;
  }
  @media (max-width: 1020px) { .grid-2 { grid-template-columns: 1fr; } }

  /* KPI tiles */
  .kpis {
    display: grid;
    grid-template-columns: repeat(6, minmax(120px, 1fr));
    gap: 10px;
    margin-bottom: 14px;
  }
  @media (max-width: 1020px) { .kpis { grid-template-columns: repeat(3, 1fr); } }
  @media (max-width: 600px) { .kpis { grid-template-columns: repeat(2, 1fr); } }
  .kpi {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
  }
  .kpi-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.5px; }
  .kpi-val { font-family: var(--mono); font-size: 20px; font-weight: 700; margin-top: 2px; }
  .kpi-sub { font-family: var(--mono); font-size: 11px; color: var(--muted); margin-top: 2px; }

  /* Partition Bar */
  .bar-track {
    height: 22px;
    border-radius: 999px;
    background: #0a101c;
    border: 1px solid var(--border);
    overflow: hidden;
    display: flex;
    margin: 10px 0;
  }
  .seg { height: 100%; transition: width 0.35s ease; }
  .seg-avail { background: var(--emerald); }
  .seg-held { background: var(--amber); }
  .seg-comm { background: var(--blue); }
  .seg-pend { background: var(--purple); }
  .seg-pen { background: var(--rose); }
  .legend {
    display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted);
    align-items: center; justify-content: space-between;
  }
  .legend-items { display: flex; flex-wrap: wrap; gap: 14px; }
  .swatch { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; }
  .eq { font-family: var(--mono); font-size: 13px; color: var(--text); background: var(--panel-2); padding: 4px 10px; border-radius: 8px; border: 1px solid var(--border); }

  /* List rows & tables */
  .item-list { display: flex; flex-direction: column; gap: 8px; max-height: 360px; overflow-y: auto; }
  .row-box {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 10px;
  }
  .row-main { min-width: 0; flex: 1; }
  .row-title { font-weight: 600; font-size: 14px; }
  .row-meta { font-size: 12px; color: var(--muted); margin-top: 2px; font-family: var(--mono); word-break: break-word; }
  .badge {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 700;
    padding: 3px 8px;
    border-radius: 6px;
    text-transform: uppercase;
    white-space: nowrap;
  }
  .b-confirmed, .b-ok, .b-consumed { background: var(--emerald-bg); color: var(--emerald); }
  .b-held, .b-pending { background: var(--amber-bg); color: var(--amber); }
  .b-cancelled, .b-expired, .b-failed, .b-blocked { background: var(--rose-bg); color: var(--rose); }
  .b-info { background: var(--blue-bg); color: #60a5fa; }

  .postings { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .post-chip {
    font-family: var(--mono);
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 6px;
    background: #0b111d;
    border: 1px solid var(--border);
  }
  .pos { color: var(--emerald); }
  .neg { color: var(--amber); }

  /* Certificate Lab */
  .cert-grid { display: grid; grid-template-columns: 1.3fr 1fr; gap: 14px; align-items: start; }
  @media (max-width: 900px) { .cert-grid { grid-template-columns: 1fr; } }
  .statement {
    background: var(--panel-2);
    border-left: 3px solid var(--emerald);
    padding: 10px 12px;
    border-radius: 8px;
    font-size: 14px;
    margin-bottom: 10px;
  }
  .btns { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 10px; }
  button {
    cursor: pointer;
    font-family: var(--sans);
    font-size: 13px;
    font-weight: 700;
    border-radius: 9px;
    padding: 9px 14px;
    border: 1px solid transparent;
    transition: transform 0.1s ease, opacity 0.15s ease;
  }
  button:active { transform: translateY(1px); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-verify { background: var(--emerald); color: #052217; }
  .btn-tamper { background: var(--rose-bg); color: var(--rose); border-color: rgba(244,63,94,0.45); }
  .btn-lite { background: var(--panel-2); color: var(--text); border: 1px solid var(--border); padding: 6px 11px; font-size: 12px; }
  .btn-lite.on { border-color: rgba(16,185,129,0.55); color: var(--emerald); background: var(--emerald-bg); }
  .mcp-bar {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
    padding: 10px 14px; background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    margin-bottom: 16px; font-size: 12px;
  }
  .mcp-url { font-family: var(--mono); color: var(--cyan); word-break: break-all; }
  .verify-out {
    margin-top: 10px;
    padding: 10px 12px;
    border-radius: 9px;
    font-family: var(--mono);
    font-size: 12px;
    border: 1px solid var(--border);
    background: var(--panel-2);
  }
  .empty { color: var(--muted); font-size: 13px; padding: 12px 0; text-align: center; }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <div class="brand-row">
        <h1>Voice Trip Planner — AI Financial Firewall</h1>
        <span class="tag">Traveler: Zero Screen (Voice Only)</span>
        <span class="tag">Judge Audit X-Ray</span>
        <span class="tag" id="pin-tag" style="display:none;color:var(--emerald);border-color:rgba(16,185,129,0.45)">Voice PIN Active</span>
        <span class="tag" id="seal-tag" style="display:none;color:var(--cyan);border-color:rgba(6,182,212,0.45)">VoiceSeal: —</span>
      </div>
      <div class="sub" id="trip-subtitle">Traveler speaks blind with zero UI. Judges watch every locked quote, approval token, and ledger move live.</div>
    </div>
    <div class="controls">
      <select id="trip-select" title="Select trip">
        <option value="">Auto-follow latest trip</option>
      </select>
      <button class="btn-lite" id="audio-btn" onclick="toggleAudio()" title="Optional browser speech playback">Audio Monitor: OFF</button>
      <span class="pill live" id="conn-pill"><span class="dot"></span> LIVE STREAM</span>
      <span class="pill ok" id="invariant-pill">INVARIANT: VERIFIED</span>
    </div>
  </div>

  <div class="mcp-bar">
    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
      <span class="tag" id="public-mode-tag">Checking mode...</span>
      <span>Streamable HTTP MCP: <span class="mcp-url" id="mcp-url-label">/mcp</span></span>
    </div>
    <button class="btn-lite" id="copy-mcp-btn" onclick="copyMcpUrl()">Copy /mcp URL</button>
  </div>

  <div class="card" id="disruption-card" style="display:none;border-color:rgba(245,158,11,0.55);background:rgba(245,158,11,0.08)">
    <div class="card-head" style="margin-bottom:6px">
      <h2 class="card-title" style="color:var(--amber)">Live Disruption Recovery Radar</h2>
      <span class="badge b-pending" id="disruption-badge">DISRUPTION DETECTED</span>
    </div>
    <div id="disruption-body" class="row-meta" style="color:var(--text)"></div>
  </div>

  <div class="card" id="trap-card" style="display:none;border-color:rgba(6,182,212,0.45);background:rgba(6,182,212,0.06)">
    <div class="card-head" style="margin-bottom:6px">
      <h2 class="card-title" style="color:var(--cyan)">GlassEar TrapRadar — Active Risk-First Disclosures</h2>
      <span class="badge b-info" id="trap-count">0 traps</span>
    </div>
    <div id="trap-body" class="row-meta" style="color:var(--text)"></div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2 class="card-title">Live Budget Partition (Integer Paise — Zero Floats)</h2>
      <span class="eq" id="reconcile-eq">spent + unallocated = budget</span>
    </div>
    <div class="kpis" id="kpis">
      <div class="kpi"><div class="kpi-label">Initial Budget</div><div class="kpi-val">—</div></div>
      <div class="kpi"><div class="kpi-label">Available</div><div class="kpi-val">—</div></div>
      <div class="kpi"><div class="kpi-label">Held (Escrow)</div><div class="kpi-val">—</div></div>
      <div class="kpi"><div class="kpi-label">Committed</div><div class="kpi-val">—</div></div>
      <div class="kpi"><div class="kpi-label">Penalties</div><div class="kpi-val">—</div></div>
      <div class="kpi"><div class="kpi-label">Refunds Settled</div><div class="kpi-val">—</div></div>
    </div>
    <div class="bar-track" id="partition-bar"></div>
    <div class="legend">
      <div class="legend-items">
        <span><span class="swatch" style="background:var(--emerald)"></span>Available</span>
        <span><span class="swatch" style="background:var(--amber)"></span>Held</span>
        <span><span class="swatch" style="background:var(--blue)"></span>Committed</span>
        <span><span class="swatch" style="background:var(--purple)"></span>Refunds Pending</span>
        <span><span class="swatch" style="background:var(--rose)"></span>Penalties</span>
      </div>
      <span class="row-meta" id="trip-status-meta">No active trip</span>
    </div>
  </div>

  <div class="grid-2">
    <div>
      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Bookings &amp; State Machine</h2>
          <span class="row-meta" id="bookings-count">0 items</span>
        </div>
        <div class="item-list" id="bookings-list"><div class="empty">No bookings yet.</div></div>
      </div>

      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Spoken Approval Gate (Single-Use Tokens)</h2>
          <span class="row-meta" id="approvals-count">0 tokens</span>
        </div>
        <div class="item-list" id="approvals-list"><div class="empty">No approvals requested yet.</div></div>
      </div>

      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Saga Orchestration Log</h2>
          <span class="row-meta" id="sagas-count">0 steps</span>
        </div>
        <div class="item-list" id="sagas-list"><div class="empty">No change-of-mind sagas executed yet.</div></div>
      </div>
    </div>

    <div>
      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Live MCP Wire Feed</h2>
          <span class="row-meta" id="mcp-count">0 calls</span>
        </div>
        <div class="item-list" id="mcp-list" style="max-height:240px"><div class="empty">Connect an AI assistant to /mcp to watch tool calls live...</div></div>
      </div>

      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Live Voice Transcript (No-Screen Dialogue)</h2>
          <span class="row-meta" id="transcript-count">0 turns</span>
        </div>
        <div class="item-list" id="transcript-list"><div class="empty">Waiting for voice turns...</div></div>
      </div>

      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Double-Entry Ledger Journal</h2>
          <span class="row-meta" id="journal-count">0 entries</span>
        </div>
        <div class="item-list" id="journal-list"><div class="empty">Waiting for postings...</div></div>
      </div>

      <div class="card">
        <div class="card-head">
          <h2 class="card-title">AI Firewall — Blocked Attacks &amp; Refusals</h2>
          <span class="row-meta" id="rejected-count">0 blocked</span>
        </div>
        <div class="item-list" id="rejected-list"><div class="empty">No blocked mutations yet. Try breaking the budget or skipping approval!</div></div>
      </div>
    </div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2 class="card-title">RSA-2048 Reconciliation Certificate &amp; Live Tamper Lab</h2>
      <span class="row-meta" id="cert-id">Not issued yet</span>
    </div>
    <div id="cert-body"><div class="empty">Say "Read me my budget and sign the receipt" to issue the RSA-2048 certificate.</div></div>
  </div>
</div>

<script>
const state = {
  pinnedTripId: "",
  latest: null,
  lastCertId: null,
  verifyResult: null,
  audioEnabled: false,
  lastTranscriptId: 0,
  lastWireSeq: 0,
};

document.getElementById("mcp-url-label").textContent = window.location.origin + "/mcp";

function copyMcpUrl() {
  const url = window.location.origin + "/mcp";
  const btn = document.getElementById("copy-mcp-btn");
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(url).then(() => {
      btn.textContent = "Copied!";
      setTimeout(() => { btn.textContent = "Copy /mcp URL"; }, 1600);
    }).catch(() => {});
  }
}

function speakLine(text) {
  if (!state.audioEnabled || !text || !window.speechSynthesis) return;
  try {
    const u = new SpeechSynthesisUtterance(String(text));
    u.rate = 1.03;
    window.speechSynthesis.speak(u);
  } catch (_) {}
}

function toggleAudio() {
  state.audioEnabled = !state.audioEnabled;
  const btn = document.getElementById("audio-btn");
  btn.textContent = state.audioEnabled ? "Audio Monitor: ON" : "Audio Monitor: OFF";
  btn.classList.toggle("on", state.audioEnabled);
  if (!state.audioEnabled && window.speechSynthesis) {
    window.speechSynthesis.cancel();
  } else if (state.latest) {
    const tr = state.latest.transcript || [];
    const wire = state.latest.mcp_feed || [];
    state.lastTranscriptId = tr.length ? Number(tr[tr.length - 1].id || 0) : 0;
    state.lastWireSeq = wire.length ? Number(wire[0].seq || 0) : 0;
  }
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, ch => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[ch]));
}

function inr(paise) {
  const n = Number(paise || 0);
  const sign = n < 0 ? "-" : "";
  const abs = Math.abs(n);
  const whole = Math.floor(abs / 100);
  const frac = abs % 100;
  const s = String(whole);
  let grouped = s;
  if (s.length > 3) {
    let head = s.slice(0, -3);
    const tail = s.slice(-3);
    const parts = [];
    while (head.length > 2) {
      parts.unshift(head.slice(-2));
      head = head.slice(0, -2);
    }
    if (head) parts.unshift(head);
    grouped = parts.concat([tail]).join(",");
  }
  return sign + "\u20B9" + grouped + (frac ? "." + String(frac).padStart(2, "0") : "");
}

function renderTripSelector(trips, selectedId) {
  const sel = document.getElementById("trip-select");
  const opts = ['<option value="">Auto-follow latest trip</option>'].concat(
    (trips || []).map(t =>
      `<option value="${esc(t.trip_id)}" ${state.pinnedTripId === t.trip_id ? "selected" : ""}>` +
      `${esc(t.origin)} \u2192 ${esc(t.destination)} (${esc(t.budget)}, ${esc(t.status)})` +
      `</option>`
    )
  );
  sel.innerHTML = opts.join("");
  if (state.pinnedTripId && !trips.some(t => t.trip_id === state.pinnedTripId)) {
    state.pinnedTripId = "";
  }
}

function renderKpis(m, trip, verification, voiceSeal) {
  const el = document.getElementById("kpis");
  const bar = document.getElementById("partition-bar");
  const eq = document.getElementById("reconcile-eq");
  const sub = document.getElementById("trip-subtitle");
  const meta = document.getElementById("trip-status-meta");

  if (!m || !trip) {
    sub.textContent = "Waiting for voice agent to start a trip...";
    eq.textContent = "spent + unallocated = budget";
    meta.textContent = "No active trip";
    bar.innerHTML = "";
    return;
  }

  sub.textContent = `${trip.origin} \u2192 ${trip.destination} | ${trip.start_date} to ${trip.end_date} (${trip.nights}n) | traveler: ${trip.user_id} | ${trip.trip_id}`;
  meta.textContent = `Trip status: ${trip.status.toUpperCase()} | Ledger check: ${verification.ok ? "PASSED" : "FAILED"}`;
  const sealPart = voiceSeal ? ` | Seal ${voiceSeal}` : "";
  eq.textContent = `${inr(m.spent_paise)} spent + ${inr(m.unallocated_paise)} unallocated = ${inr(m.initial_budget_paise)} ${m.reconciles ? "\u2705" : "\u274C"}${sealPart}`;

  const tiles = [
    ["Initial Budget", m.initial_budget_paise, "var(--text)"],
    ["Available", m.available_paise, "var(--emerald)"],
    ["Held (Escrow)", m.held_paise, "var(--amber)"],
    ["Committed", m.committed_paise, "var(--blue)"],
    ["Penalties", m.penalties_paise, "var(--rose)"],
    ["Refunds Settled", m.refunds_settled_paise, "var(--cyan)"],
  ];
  el.innerHTML = tiles.map(([label, val, color]) =>
    `<div class="kpi">` +
    `<div class="kpi-label">${esc(label)}</div>` +
    `<div class="kpi-val" style="color:${color}">${esc(inr(val))}</div>` +
    `<div class="kpi-sub">${Number(val).toLocaleString()} paise</div>` +
    `</div>`
  ).join("");

  const total = Math.max(Number(m.initial_budget_paise || 1), 1);
  const segs = [
    ["seg-avail", m.available_paise],
    ["seg-held", m.held_paise],
    ["seg-comm", m.committed_paise],
    ["seg-pend", m.refunds_pending_paise],
    ["seg-pen", m.penalties_paise],
  ];
  bar.innerHTML = segs.map(([cls, val]) => {
    const pct = Math.max(0, (Number(val || 0) / total) * 100);
    return `<div class="seg ${cls}" style="width:${pct.toFixed(2)}%" title="${pct.toFixed(1)}%"></div>`;
  }).join("");
}

function renderBookings(items) {
  document.getElementById("bookings-count").textContent = `${items.length} items`;
  const box = document.getElementById("bookings-list");
  if (!items.length) {
    box.innerHTML = '<div class="empty">No bookings yet.</div>';
    return;
  }
  box.innerHTML = items.map(b => {
    const badgeClass = `b-${b.status}`;
    const refText = b.provider_ref ? `ref ${b.provider_ref}` : (b.hold_expires_at ? `expires ${b.hold_expires_at}` : b.booking_id);
    return `<div class="row-box">` +
      `<div class="row-main">` +
        `<div class="row-title">[${esc(b.kind.toUpperCase())}] ${esc(b.title)} — ${esc(b.price)}</div>` +
        `<div class="row-meta">${esc(refText)} | ${Number(b.price_paise).toLocaleString()} paise</div>` +
      `</div>` +
      `<span class="badge ${esc(badgeClass)}">${esc(b.status)}</span>` +
    `</div>`;
  }).join("");
}

function renderApprovals(items) {
  document.getElementById("approvals-count").textContent = `${items.length} tokens`;
  const box = document.getElementById("approvals-list");
  if (!items.length) {
    box.innerHTML = '<div class="empty">No approvals requested yet.</div>';
    return;
  }
  box.innerHTML = items.map(a => {
    const stateLabel = a.consumed_at ? "CONSUMED" : "WAITING FOR YES";
    const badgeClass = a.consumed_at ? "b-consumed" : "b-pending";
    const echoTag = a.requires_echo ? ' <span class="badge b-info">EchoSeal</span>' : "";
    return `<div class="row-box">` +
      `<div class="row-main">` +
        `<div class="row-title">${esc(a.action)} \u2022 ${esc(a.amount)}${echoTag}</div>` +
        `<div class="row-meta">"${esc(a.phrase)}"</div>` +
        `<div class="row-meta">${esc(a.approval_token)} \u2022 target ${esc(a.target_id)}</div>` +
      `</div>` +
      `<span class="badge ${badgeClass}">${stateLabel}</span>` +
    `</div>`;
  }).join("");
}

function renderSagas(items) {
  document.getElementById("sagas-count").textContent = `${items.length} steps`;
  const box = document.getElementById("sagas-list");
  if (!items.length) {
    box.innerHTML = '<div class="empty">No change-of-mind sagas executed yet.</div>';
    return;
  }
  box.innerHTML = items.map(s => {
    const cls = s.status === "ok" ? "b-ok" : "b-failed";
    return `<div class="row-box">` +
      `<div class="row-main">` +
        `<div class="row-title">${esc(s.step)} (${esc(s.saga_id)})</div>` +
        `<div class="row-meta">${esc(s.detail)}</div>` +
      `</div>` +
      `<span class="badge ${cls}">${esc(s.status)}</span>` +
    `</div>`;
  }).join("");
}

function renderJournal(items, chainHead) {
  const headNote = chainHead && chainHead !== "GENESIS" ? ` | chain ${String(chainHead).slice(0, 12)}...` : "";
  document.getElementById("journal-count").textContent = `${items.length} entries${headNote}`;
  const box = document.getElementById("journal-list");
  if (!items.length) {
    box.innerHTML = '<div class="empty">Waiting for postings...</div>';
    return;
  }
  box.innerHTML = items.map(e => {
    const sum = (e.postings || []).reduce((acc, p) => acc + Number(p.amount_paise || 0), 0);
    const chips = (e.postings || []).map(p => {
      const sign = p.amount_paise >= 0 ? "+" : "";
      const cls = p.amount_paise >= 0 ? "pos" : "neg";
      return `<span class="post-chip">${esc(p.account)} <span class="${cls}">${sign}${esc(inr(p.amount_paise))}</span></span>`;
    }).join("");
    const chainChip = e.chain_hash ? `<span class="post-chip" style="color:var(--cyan)">sha256:${esc(String(e.chain_hash).slice(0, 10))}</span>` : "";
    return `<div class="row-box">` +
      `<div class="row-main">` +
        `<div class="row-title">${esc(e.kind)} <span class="row-meta">${esc(e.memo)}</span></div>` +
        `<div class="postings">${chips}${chainChip}</div>` +
      `</div>` +
      `<span class="badge ${sum === 0 ? "b-ok" : "b-failed"}">\u03A3 = ${esc(inr(sum))}</span>` +
    `</div>`;
  }).join("");
}

function renderMcpFeed(items) {
  document.getElementById("mcp-count").textContent = `${items.length} recent calls`;
  const box = document.getElementById("mcp-list");
  if (!items.length) {
    box.innerHTML = '<div class="empty">Connect an AI assistant to /mcp to watch tool calls live...</div>';
    return;
  }
  box.innerHTML = items.map(c => {
    const badgeCls = c.ok ? "b-ok" : "b-blocked";
    const statusText = c.ok ? `OK ${c.duration_ms}ms` : `${esc(c.error_code || "ERR")} ${c.duration_ms}ms`;
    const argStr = Object.entries(c.args || {}).map(([k, v]) => `${k}=${v}`).join(", ");
    return `<div class="row-box">` +
      `<div class="row-main">` +
        `<div class="row-title">${esc(c.tool)}(<span class="row-meta">${esc(argStr)}</span>)</div>` +
        (c.spoken_preview ? `<div class="row-meta">"${esc(c.spoken_preview)}"</div>` : "") +
      `</div>` +
      `<span class="badge ${badgeCls}">${statusText}</span>` +
    `</div>`;
  }).join("");
}

function renderRejected(items) {
  document.getElementById("rejected-count").textContent = `${items.length} blocked`;
  const box = document.getElementById("rejected-list");
  if (!items.length) {
    box.innerHTML = '<div class="empty">No blocked mutations yet. Try breaking the budget or skipping approval!</div>';
    return;
  }
  box.innerHTML = items.map(r =>
    `<div class="row-box">` +
      `<div class="row-main">` +
        `<div class="row-title">${esc(r.tool)} \u2192 ${esc(r.code)}</div>` +
        `<div class="row-meta">${esc(r.message)}</div>` +
        `<div class="row-meta">${esc(r.at)} \u2022 rolled back, \u20B90 moved</div>` +
      `</div>` +
      `<span class="badge b-blocked">BLOCKED</span>` +
    `</div>`
  ).join("");
}

async function runVerify(tamper) {
  const cert = state.latest && state.latest.active && state.latest.active.certificate;
  if (!cert) return;
  const payload = JSON.parse(JSON.stringify(cert.payload));
  if (tamper) {
    payload.money.remaining_budget_paise = Number(payload.money.remaining_budget_paise || 0) + 100;
  }
  const res = await fetch("/certificate/verify", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      payload,
      signature_b64: cert.signature_b64,
      public_key_pem: cert.public_key_pem || undefined,
    }),
  });
  const data = await res.json();
  state.verifyResult = { tamper, data };
  renderCertificate(cert);
}

function renderCertificate(cert) {
  const idEl = document.getElementById("cert-id");
  const body = document.getElementById("cert-body");
  if (!cert) {
    idEl.textContent = "Not issued yet";
    body.innerHTML = '<div class="empty">Say "Read me my budget and sign the receipt" to issue the RSA-2048 certificate.</div>';
    return;
  }
  if (state.lastCertId !== cert.certificate_id) {
    state.lastCertId = cert.certificate_id;
    state.verifyResult = null;
  }
  idEl.textContent = `${cert.certificate_id} | SHA-256 ${cert.digest_sha256.slice(0, 16)}...`;

  let verifyHtml = "";
  if (state.verifyResult) {
    const { tamper, data } = state.verifyResult;
    const valid = Boolean(data.valid);
    const color = valid ? "var(--emerald)" : "var(--rose)";
    const label = valid
      ? "RSA-2048 SIGNATURE VALID \u2705 — Every rupee matches the signed digest."
      : `TAMPER DETECTED — SIGNATURE INVALID \u274C (${esc(data.reason || "rejected")})`;
    verifyHtml = `<div class="verify-out" style="border-color:${color};color:${color}">` +
      `${tamper ? "[TAMPER +₹1 TEST] " : "[AUTHENTIC CHECK] "}${label}<br/>` +
      `Computed SHA-256: ${esc(data.digest_sha256)}` +
      `</div>`;
  }

  body.innerHTML = `<div class="cert-grid">` +
    `<div>` +
      `<div class="statement">${esc(cert.payload.statement)}</div>` +
      `<div class="row-meta">Digest: ${esc(cert.digest_sha256)}</div>` +
      `<div class="row-meta">RSA-2048 Signature: ${esc(cert.signature_b64.slice(0, 72))}...</div>` +
      `<div class="btns">` +
        `<button class="btn-verify" onclick="runVerify(false)">\u2705 Verify RSA Signature</button>` +
        `<button class="btn-tamper" onclick="runVerify(true)">\uD83E\uDDEA Tamper +\u20B91 &amp; Verify</button>` +
      `</div>` +
      verifyHtml +
    `</div>` +
    `<div class="row-box"><div class="row-main">` +
      `<div class="row-title">Signed Line Items (${(cert.payload.line_items || []).length})</div>` +
      `<div class="row-meta">${(cert.payload.line_items || []).map(i =>
        `${esc(i.kind)}: ${esc(i.title)} (${esc(i.status)}, ${esc(i.price)})`
      ).join("<br/>") || "None"}</div>` +
    `</div></div>` +
  `</div>`;
}

function renderTranscript(items) {
  document.getElementById("transcript-count").textContent = `${items.length} turns`;
  const box = document.getElementById("transcript-list");
  if (!items.length) {
    box.innerHTML = '<div class="empty">Waiting for voice turns...</div>';
    return;
  }
  box.innerHTML = items.map(t => {
    const isUser = String(t.speaker).toLowerCase() === "traveler";
    const cls = isUser ? "b-info" : "b-ok";
    return `<div class="row-box">` +
      `<div class="row-main"><div class="row-title" style="font-weight:500">${esc(t.text)}</div></div>` +
      `<span class="badge ${cls}">${esc(t.speaker)}</span>` +
    `</div>`;
  }).join("");
  box.scrollTop = box.scrollHeight;
}

function renderTraps(items) {
  const card = document.getElementById("trap-card");
  const count = document.getElementById("trap-count");
  const body = document.getElementById("trap-body");
  if (!items || !items.length) {
    card.style.display = "none";
    return;
  }
  card.style.display = "block";
  count.textContent = `${items.length} active`;
  body.innerHTML = items.map(t => `[${esc(t.code)}] ${esc(t.clause)}`).join("<br/>");
}

function renderDisruptions(items) {
  const card = document.getElementById("disruption-card");
  const body = document.getElementById("disruption-body");
  if (!items || !items.length) {
    card.style.display = "none";
    return;
  }
  const latest = items[0];
  card.style.display = "block";
  const status = latest.cancelled ? "CANCELLED" : `DELAYED +${latest.delay_minutes}m`;
  const rec = latest.recommended_item ? `Recommended atomic swap: ${latest.recommended_item}` : "No budget-safe swap available";
  body.textContent = `[${status}] ${latest.item_id} (${latest.reason}) — ${rec}`;
}

function render(snap) {
  state.latest = snap;
  renderTripSelector(snap.trips || [], snap.selected_trip_id);

  const gOk = snap.global_verification && snap.global_verification.ok;
  const activeOk = !snap.active || (snap.active.verification && snap.active.verification.ok && snap.active.money.reconciles);
  const pill = document.getElementById("invariant-pill");
  if (gOk && activeOk) {
    pill.className = "pill ok";
    pill.textContent = "INVARIANT: VERIFIED \u2705";
  } else {
    pill.className = "pill bad";
    pill.textContent = "INVARIANT: FAILED \u274C";
  }

  const pinTag = document.getElementById("pin-tag");
  if (snap.active && snap.active.trip && snap.active.trip.voice_pin_enabled) {
    pinTag.style.display = "inline-flex";
  } else {
    pinTag.style.display = "none";
  }

  const sealTag = document.getElementById("seal-tag");
  if (snap.active && snap.active.voice_seal) {
    sealTag.textContent = `VoiceSeal: ${snap.active.voice_seal}`;
    sealTag.style.display = "inline-flex";
  } else {
    sealTag.style.display = "none";
  }

  const modeTag = document.getElementById("public-mode-tag");
  if (!snap.auth_required) {
    modeTag.textContent = "PUBLIC OPEN MCP (ZERO AUTH)";
    modeTag.style.color = "var(--emerald)";
  } else {
    modeTag.textContent = "BEARER AUTH MODE";
    modeTag.style.color = "var(--amber)";
  }

  if (snap.active) {
    renderKpis(snap.active.money, snap.active.trip, snap.active.verification, snap.active.voice_seal);
    renderBookings(snap.active.bookings || []);
    renderApprovals(snap.active.approvals || []);
    renderSagas(snap.active.sagas || []);
    renderJournal(snap.active.journal || [], snap.active.chain_head_sha256);
    renderCertificate(snap.active.certificate);
    renderTraps(snap.active.traps || []);
  } else {
    renderKpis(null, null, null, null);
    renderBookings([]);
    renderApprovals([]);
    renderSagas([]);
    renderJournal([], null);
    renderCertificate(null);
    renderTraps([]);
  }
  const transcript = snap.transcript || [];
  const wire = snap.mcp_feed || [];
  renderMcpFeed(wire);
  renderTranscript(transcript);
  renderDisruptions(snap.disruptions || []);
  renderRejected(snap.rejected_actions || []);

  if (state.audioEnabled) {
    const newTurns = transcript.filter(t => Number(t.id || 0) > state.lastTranscriptId);
    if (newTurns.length) {
      state.lastTranscriptId = Number(newTurns[newTurns.length - 1].id || state.lastTranscriptId);
      newTurns.filter(t => String(t.speaker).toLowerCase() !== "traveler").forEach(t => speakLine(t.text));
    } else if (wire.length && Number(wire[0].seq || 0) > state.lastWireSeq) {
      state.lastWireSeq = Number(wire[0].seq || state.lastWireSeq);
      if (wire[0].spoken_preview) speakLine(wire[0].spoken_preview);
    }
  }
}

let es = null;
function connectStream() {
  if (es) es.close();
  const q = state.pinnedTripId ? `?trip_id=${encodeURIComponent(state.pinnedTripId)}` : "";
  es = new EventSource(`/xray/stream${q}`);
  es.addEventListener("state", ev => {
    document.getElementById("conn-pill").innerHTML = '<span class="dot"></span> LIVE STREAM';
    render(JSON.parse(ev.data));
  });
  es.onerror = () => {
    document.getElementById("conn-pill").innerHTML = '<span class="dot"></span> RECONNECTING...';
  };
}

document.getElementById("trip-select").addEventListener("change", async ev => {
  state.pinnedTripId = ev.target.value;
  const q = state.pinnedTripId ? `?trip_id=${encodeURIComponent(state.pinnedTripId)}` : "";
  const snap = await (await fetch(`/xray/state${q}`)).json();
  render(snap);
  connectStream();
});

fetch("/xray/state").then(r => r.json()).then(render).then(connectStream);
</script>
</body>
</html>
"""
