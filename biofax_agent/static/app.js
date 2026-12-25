"use strict";

const STAGES = ["Understand", "Diagnose", "Propose", "Verify", "Integrate", "Simulate", "Evaluate"];

const state = {
  projects: [],
  activeProjectId: null,
  lastTrashedId: null,
  seenLogIds: new Set(),
  logCount: 0,
  elapsedTimer: null,
  elapsedStartMs: 0,
  eventSource: null,
  activeRunId: null,
};

function nowHms() {
  return new Date().toISOString().slice(11, 19);
}

function setStageProgress(activeStage, allDone = false) {
  const nodes = Array.from(document.querySelectorAll("#cegis-nodes .cegis-node"));
  const conns = Array.from(document.querySelectorAll("#cegis-nodes .cegis-conn"));
  const idx = STAGES.indexOf(activeStage);
  nodes.forEach((n, i) => {
    n.classList.remove("done", "active");
    if (allDone || (idx >= 0 && i < idx)) n.classList.add("done");
    else if (idx >= 0 && i === idx) n.classList.add("active");
  });
  conns.forEach((c, i) => {
    c.classList.remove("done", "incoming");
    if (allDone || (idx >= 0 && i < idx - 1)) c.classList.add("done");
    else if (idx > 0 && i === idx - 1) c.classList.add("incoming");
  });
}

function setProcessingState(active, stage = "Verify", phaseText = null) {
  const strip = document.getElementById("cegis-strip");
  const statusEl = document.getElementById("processing-status");
  const phaseEl = document.getElementById("processing-phase");
  const clockEl = document.getElementById("elapsed-clock");
  const logDot = document.getElementById("live-log-dot");
  if (!strip) return;

  strip.dataset.processing = active ? "true" : "false";
  strip.classList.toggle("is-processing", Boolean(active));
  if (statusEl) statusEl.hidden = !active;
  if (logDot) logDot.hidden = !active;

  if (active) {
    setStageProgress(stage, false);
    if (phaseEl) phaseEl.textContent = phaseText || `PROCESSING · ${stage.toUpperCase()}`;
    if (!state.elapsedTimer) {
      state.elapsedStartMs = Date.now();
      const tick = () => {
        const secs = Math.floor((Date.now() - state.elapsedStartMs) / 1000);
        const mm = String(Math.floor(secs / 60)).padStart(2, "0");
        const ss = String(secs % 60).padStart(2, "0");
        if (clockEl) clockEl.textContent = `${mm}:${ss}`;
      };
      tick();
      state.elapsedTimer = window.setInterval(tick, 1000);
    }
  } else {
    if (state.elapsedTimer) {
      window.clearInterval(state.elapsedTimer);
      state.elapsedTimer = null;
    }
  }
}

function clearLiveLogs() {
  state.seenLogIds.clear();
  state.logCount = 0;
  const box = document.getElementById("live-log-entries");
  if (box) box.innerHTML = '<div class="log-idle">Idle &mdash; run a pathway or command to stream verified step milestones.</div>';
  const cnt = document.getElementById("live-log-count");
  if (cnt) cnt.textContent = "0 steps";
}

function appendLogEntry(entry) {
  const box = document.getElementById("live-log-entries");
  if (!box) return;
  const dedupKey = entry.event_id != null ? `sse:${entry.event_id}` : null;
  if (dedupKey && state.seenLogIds.has(dedupKey)) return;
  if (dedupKey) state.seenLogIds.add(dedupKey);

  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 28;
  const idle = box.querySelector(".log-idle");
  if (idle) idle.remove();

  const status = entry.status || "completed";
  const iconMap = { completed: "\u2713", active: "\u25CF", proof: "\u25C6", warning: "\u25B2", error: "\u2715" };

  const row = document.createElement("div");
  row.className = `log-row status-${status}`;
  if (entry.event_id != null) row.dataset.eventId = String(entry.event_id);

  const ts = document.createElement("span");
  ts.className = "log-ts";
  ts.textContent = entry.timestamp || nowHms();

  const ic = document.createElement("span");
  ic.className = "log-icon";
  ic.textContent = iconMap[status] || "\u2022";

  const st = document.createElement("span");
  st.className = "log-stage";
  st.textContent = String(entry.stage || "SYSTEM").toUpperCase();

  const msg = document.createElement("span");
  msg.className = "log-msg";
  msg.textContent = entry.message || "";

  row.append(ts, ic, st, msg);
  box.appendChild(row);

  state.logCount += 1;
  const cnt = document.getElementById("live-log-count");
  if (cnt) cnt.textContent = `${state.logCount} ${state.logCount === 1 ? "step" : "steps"}`;

  if (nearBottom) box.scrollTop = box.scrollHeight;
}

function showRunError(err) {
  const box = document.getElementById("run-error");
  if (!box) return;
  if (!err) {
    box.hidden = true;
    box.textContent = "";
    return;
  }
  box.hidden = false;
  box.textContent = "";
  box.classList.toggle("is-refused", String(err.code || "").startsWith("REFUSED"));
  const code = document.createElement("strong");
  code.textContent = err.code || "ERROR";
  const msg = document.createElement("span");
  msg.textContent = ` ${err.message || ""}`;
  box.append(code, msg);
  if (err.hint) {
    const hint = document.createElement("div");
    hint.className = "run-error-hint";
    hint.textContent = err.hint;
    box.appendChild(hint);
  }
}

function setTelemetry(t) {
  if (!t) return;
  const cyc = document.getElementById("telemetry-cycles");
  const spend = document.getElementById("telemetry-spend");
  const mode = document.getElementById("telemetry-mode");
  if (cyc && t.cycle != null) cyc.textContent = t.max_cycles ? `Cycle ${t.cycle}/${t.max_cycles}` : `Cycle ${t.cycle}`;
  if (spend && t.spent_usd != null) spend.textContent = `$${Number(t.spent_usd).toFixed(4)} / $${Number(t.cap_usd ?? 0).toFixed(2)}`;
  if (mode && t.mode) mode.textContent = `MODE: ${t.mode}`;
}

function closeEventSource() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
}

function subscribeRunEvents(runId, projectId) {
  closeEventSource();
  state.activeRunId = runId;
  const es = new EventSource(`/api/v1/runs/${runId}/events`);
  state.eventSource = es;
  setProcessingState(true, "Understand", "PROCESSING \u00B7 LIVE RUN");
  const parse = (ev) => {
    try {
      return JSON.parse(ev.data);
    } catch {
      return null;
    }
  };
  es.addEventListener("run_started", (ev) => {
    const d = parse(ev);
    if (d) setTelemetry({ cycle: 0, max_cycles: d.max_cycles, spent_usd: 0, cap_usd: d.cap_usd, mode: d.mode });
  });
  es.addEventListener("step_log", (ev) => {
    const data = parse(ev);
    if (!data) return;
    const eid = ev.lastEventId ? Number(ev.lastEventId) : data.event_id;
    appendLogEntry({ ...data, event_id: eid });
    if (data.stage && STAGES.includes(data.stage)) setProcessingState(true, data.stage);
  });
  es.addEventListener("telemetry", (ev) => setTelemetry(parse(ev)));
  es.addEventListener("run_completed", async (ev) => {
    const d = parse(ev) || {};
    closeEventSource();
    setProcessingState(false);
    setStageProgress("Evaluate", true);
    setTelemetry({ cycle: d.cycles, spent_usd: d.spent_usd, cap_usd: d.cap_usd });
    showRunError(null);
    if (projectId && state.activeProjectId === projectId) await selectProject(projectId, { keepLogs: true });
  });
  es.addEventListener("run_failed", async (ev) => {
    const d = parse(ev) || {};
    closeEventSource();
    setProcessingState(false);
    setStageProgress("none", false);
    showRunError({ code: d.code, message: d.message, hint: d.hint });
    appendLogEntry({ event_id: ev.lastEventId ? Number(ev.lastEventId) : null, stage: "SYSTEM", status: "error", message: `${d.code}: ${d.message}` });
    await refreshProjects();
  });
  es.onerror = () => {
    // EventSource reconnects automatically (sending Last-Event-ID); only a hard close ends the stream.
    if (es.readyState === EventSource.CLOSED && state.eventSource === es) {
      state.eventSource = null;
      setProcessingState(false);
    }
  };
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!res.ok) {
    const err = new Error((data && (data.detail || data.error)) || `HTTP ${res.status}`);
    err.code = data && data.error;
    err.hint = data && data.hint;
    err.status = res.status;
    throw err;
  }
  return data;
}

function verdictClass(status) {
  const s = (status || "").toUpperCase();
  if (s.includes("INFEASIBILITY")) return "verdict-proof";
  if (s.startsWith("REFUSED")) return "verdict-refused";
  if (s.includes("CERTIFIED") || s.includes("ACHIEVED") || s.includes("CONVERGED")) return "verdict-ok";
  if (s.includes("TAMPER") || s.includes("FATAL")) return "verdict-err";
  if (s.includes("FAILED") || s.includes("STALL") || s.includes("BREAKER")) return "verdict-stall";  // Rose; Amber is reserved for unsealed / paused / inconclusive
  return "verdict-warn";
}

// ---- strict DOM allow-list sanitizer (marked output may contain raw HTML from user-supplied text) ------------------
const SAFE_TAGS = new Set([
  "a", "p", "br", "hr", "em", "strong", "b", "i", "u", "s", "del", "code", "pre", "blockquote", "ul", "ol", "li",
  "h1", "h2", "h3", "h4", "h5", "h6", "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "span", "div", "sup", "sub",
  // KaTeX (HTML + MathML + SVG glyph helpers)
  "math", "semantics", "mrow", "mi", "mo", "mn", "ms", "mtext", "mspace", "msup", "msub", "msubsup", "mfrac", "msqrt", "mroot",
  "mover", "munder", "munderover", "mtable", "mtr", "mtd", "mstyle", "mpadded", "mphantom", "menclose", "annotation",
  "svg", "path", "line", "g",
]);
const SAFE_ATTRS = new Set([
  "class", "style", "colspan", "rowspan", "align", "aria-hidden", "title", "encoding", "mathvariant", "stretchy", "fence",
  "separator", "lspace", "rspace", "width", "height", "viewbox", "preserveaspectratio", "d", "x1", "y1", "x2", "y2",
  "xmlns", "display", "columnalign", "rowspacing", "columnspacing", "linethickness", "scriptlevel", "displaystyle",
]);

function safeStyle(v) {
  return !/url\s*\(|expression|@import|javascript:|behavior|-moz-binding/i.test(v);
}

function sanitizeHtml(html) {
  const doc = new DOMParser().parseFromString(`<body>${html}</body>`, "text/html");  // inert: no script/img loading
  const walk = (node) => {
    for (const child of Array.from(node.childNodes)) {
      if (child.nodeType === Node.TEXT_NODE) continue;
      if (child.nodeType !== Node.ELEMENT_NODE) { child.remove(); continue; }
      const tag = child.localName.toLowerCase();
      if (!SAFE_TAGS.has(tag)) {
        // drop dangerous containers wholesale; keep the text of harmless unknown wrappers as plain text
        const text = document.createTextNode(child.textContent || "");
        child.replaceWith(text);
        continue;
      }
      for (const attr of Array.from(child.attributes)) {
        const name = attr.name.toLowerCase();
        const val = attr.value;
        if (name === "href" && tag === "a" && /^(https?:\/\/|#)/i.test(val.trim())) {
          child.setAttribute("rel", "noopener noreferrer");
          continue;
        }
        if (name === "style" && safeStyle(val)) continue;
        if (!SAFE_ATTRS.has(name) || name.startsWith("on")) child.removeAttribute(attr.name);
      }
      walk(child);
    }
  };
  walk(doc.body);
  return doc.body.innerHTML;
}

function renderMarkdownWithKatex(md) {
  let html = window.marked ? window.marked.parse(md || "") : (md || "");
  html = sanitizeHtml(html);
  if (window.katex) {
    html = html.replace(/\$\$([^$]+)\$\$/g, (_, tex) => {
      try {
        // KaTeX output is generated locally from escaped TeX; it is sanitized again to keep one trust boundary
        return sanitizeHtml(window.katex.renderToString(tex.trim(), { displayMode: true, throwOnError: false }));
      } catch {
        return tex;
      }
    });
  }
  return html;
}

function renderParetoChart(points, activeIdx = 0) {
  const svg = document.getElementById("pareto-chart");
  if (!points || !points.length) {
    svg.innerHTML = '<text x="52" y="120" fill="#94A3B8" font-size="12" font-family="monospace">No verified Pareto points yet &#8212; run a pathway to certification.</text>';
    return;
  }
  const pts = points;
  const maxMu = Math.max(...pts.map((p) => p.mu), 1.0);
  const maxV = Math.max(...pts.map((p) => p.v_prod), 1e-9);
  const coords = pts.map((p, idx) => ({
    x: 52 + (p.mu / maxMu) * 375,
    y: 200 - (p.v_prod / maxV) * 165,
    p,
    idx,
  }));
  const gridY = [0.25, 0.5, 0.75, 1.0]
    .map((f) => {
      const y = (200 - f * 165).toFixed(1);
      return `<line x1="52" y1="${y}" x2="435" y2="${y}" stroke="rgba(148,163,184,0.12)" stroke-dasharray="3,3" />`;
    })
    .join("");
  const poly = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
  const circles = coords
    .map((c) => {
      const isAct = c.idx === activeIdx;
      const fill = isAct ? "#E2ECF5" : "#2DD4BF";
      const r = isAct ? "6" : "4.5";
      return `<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="${r}" fill="${fill}" stroke="#070B12" stroke-width="1.5"><title>mu=${Number(c.p.mu).toFixed(3)}, v_prod=${Number(c.p.v_prod).toFixed(3)}</title></circle>`;
    })
    .join("");
  svg.innerHTML = `
    ${gridY}
    <line x1="52" y1="200" x2="435" y2="200" stroke="rgba(148,163,184,0.28)" />
    <line x1="52" y1="25" x2="52" y2="200" stroke="rgba(148,163,184,0.28)" />
    <text x="220" y="226" fill="#94A3B8" font-size="11" font-family="monospace">Growth Rate mu (h^-1)</text>
    <text x="14" y="120" fill="#94A3B8" font-size="11" font-family="monospace" transform="rotate(-90 14 120)">v_prod</text>
    <polyline fill="none" stroke="#2DD4BF" stroke-width="2" points="${poly}" />
    ${circles}
  `;
}

function updateDirectiveCounter() {
  const ta = document.getElementById("directive-input");
  const counter = document.getElementById("directive-counter");
  if (ta && counter) counter.textContent = `${ta.value.length} / 8000`;
}

function toggleRail() {
  document.getElementById("app-layout").classList.toggle("rail-collapsed");
}

async function loadCapabilities() {
  const caps = await api("/api/v1/capabilities");
  state.caps = caps;
  renderLiveReadiness(caps.live);
  for (const [id, key] of [["export-sim-rs-btn", "rust"], ["export-sim-cpp-btn", "cpp20"]]) {
    const btn = document.getElementById(id);
    if (btn && caps.exports && caps.exports[key] === false) {
      btn.disabled = true;
      btn.title = "Not implemented in this release (fail-closed): use the Python simulator or SBML export.";
    }
  }
  const sel = document.getElementById("chassis-select");
  sel.innerHTML = caps.chassis_profiles
    .map((p) => `<option value="${p}">${p}</option>`)
    .join("");
  sel.addEventListener("change", applyChassisCapability);
  applyChassisCapability();
}

// Per-chassis capability (from the sealed packs): no growth model => mu_min is fixed at 0 and the field is disabled.
function applyChassisCapability() {
  const name = document.getElementById("chassis-select").value;
  const cap = ((state.caps || {}).chassis_capabilities || {})[name] || {};
  const mu = document.getElementById("mu-min");
  if (!mu) return;
  if (cap.has_growth_model === false) {
    mu.value = "0";
    mu.disabled = true;
    mu.title = `${name} has no sealed growth-associated ATP model: mu_min is fixed at 0.`;
  } else {
    mu.disabled = false;
    mu.title = "";
    if (cap.default_mu_min != null && !mu.dataset.touched) mu.value = String(cap.default_mu_min);
  }
}

async function refreshProjects() {
  state.projects = await api("/api/v1/projects");
  const filter = (document.getElementById("project-filter").value || "").toLowerCase();
  const ul = document.getElementById("projects-list");
  ul.innerHTML = "";
  for (const p of state.projects) {
    if (filter && !p.name.toLowerCase().includes(filter) && !p.project_id.toLowerCase().includes(filter)) continue;
    const li = document.createElement("li");
    if (p.project_id === state.activeProjectId) li.className = "selected";

    const meta = document.createElement("div");
    meta.className = "proj-meta";

    const strong = document.createElement("strong");
    strong.textContent = p.name;

    const idSpan = document.createElement("span");
    idSpan.className = "proj-id";
    idSpan.textContent = `@project:${p.project_id}`;

    const pill = document.createElement("span");
    pill.className = `verdict-pill ${verdictClass(p.status)}`;
    pill.textContent = p.status || "PENDING";

    meta.append(strong, idSpan, pill);
    if (String(p.status || "").includes("CERTIFIED")) {
      const scope = document.createElement("span");
      scope.className = "scope-tag";
      scope.textContent = "PATHWAY-ONLY";
      scope.title = "The pathway block is certified; the host chassis is represented by its sealed energy/cofactor pack only (genome-scale presence unchecked).";
      meta.appendChild(scope);
    }
    li.appendChild(meta);

    const trashBtn = document.createElement("button");
    trashBtn.type = "button";
    trashBtn.className = "trash-btn";
    trashBtn.textContent = "Trash";
    trashBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      await api(`/api/v1/projects/${p.project_id}/trash`, { method: "POST" });
      state.lastTrashedId = p.project_id;
      document.getElementById("undo-trash-btn").hidden = false;
      await refreshProjects();
    });
    li.appendChild(trashBtn);
    li.addEventListener("click", () => selectProject(p.project_id));
    ul.appendChild(li);
  }
}

async function selectProject(projectId, opts = {}) {
  state.activeProjectId = projectId;
  const proj = await api(`/api/v1/projects/${projectId}`);
  document.getElementById("dossier-render").innerHTML = renderMarkdownWithKatex(proj.dossier_md || "*No sealed dossier yet.*");
  document.getElementById("spec-render").innerHTML = renderMarkdownWithKatex(proj.metabolic_spec_md || "*Complete a run, then click Generate / Refresh Spec*");
  document.getElementById("log-render").textContent = proj.progress_log_md || "No log entries yet.";
  renderParetoChart(proj.pareto_points);
  if (!opts.keepLogs) {
    clearLiveLogs();
    if (Array.isArray(proj.recent_logs)) for (const entry of proj.recent_logs) appendLogEntry(entry);
  }
  if (proj.results) {
    setTelemetry({ cycle: proj.results.cycles, spent_usd: proj.results.spent_usd, cap_usd: proj.results.cap_usd });
    if (proj.status === "CERTIFIED_FEASIBLE") setStageProgress("Evaluate", true);
  }
  showRunError(proj.status === "RUN_FAILED" ? proj.error : null);
  if (proj.active_run_id && state.activeRunId !== proj.active_run_id) {
    clearLiveLogs();
    subscribeRunEvents(proj.active_run_id, projectId);
  }
  await runAudit();
  await refreshProjects();
}

async function runAudit() {
  if (!state.activeProjectId) return;
  let res;
  try {
    res = await api(`/api/v1/projects/${state.activeProjectId}/audit`);
  } catch (e) {
    res = { ok: false, detail: String(e.message) };
  }
  const badge = document.getElementById("audit-badge");
  const badgeText = document.getElementById("audit-badge-text");
  badgeText.textContent = res.ok ? "AUDIT: VERIFIED \u00B7 0x16" : "AUDIT: MISSING / FAILED";
  badge.className = `audit-badge ${res.ok ? "ok" : "fail"}`;
  const chip = document.getElementById("dossier-hash-chip");
  if (chip) chip.textContent = res.dossier_seal ? `blake3:${String(res.dossier_seal).slice(0, 12)}` : "unverified";
  document.getElementById("audit-output").textContent = JSON.stringify(res, null, 2);
}

async function runProbe() {
  if (!state.activeProjectId) return;
  const glc = parseFloat(document.getElementById("probe-glc").value || "10.0");
  const mu = parseFloat(document.getElementById("probe-mu").value || "0.2");
  setProcessingState(true, "Simulate", "PROBING \u00B7 ZERO-TOKEN");
  const out = document.getElementById("probe-output");
  try {
    const res = await api(`/api/v1/projects/${state.activeProjectId}/probe`, {
      method: "POST",
      body: JSON.stringify({ glucose_uptake: glc, mu_min: mu }),
    });
    out.textContent = JSON.stringify(res, null, 2);
    appendLogEntry({ stage: "PROBE", status: "completed", message: `Zero-token probe on sealed model ${String(res.model_seal).slice(0, 12)}: v_prod_max=${res.v_prod_max}, MDF=${res.mdf_kj_mol} kJ/mol, native=${res.native_status}` });
  } catch (e) {
    out.textContent = `PROBE FAILED: ${e.message}${e.hint ? `\n${e.hint}` : ""}`;
  } finally {
    setProcessingState(false);
  }
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
}

async function handleSlashCommand(raw) {
  const cmd = (raw || "").trim().split(/\s+/)[0];
  const out = document.getElementById("slash-output");
  out.hidden = false;
  if (cmd === "/status") {
    out.textContent = JSON.stringify({ activeProjectId: state.activeProjectId, totalProjects: state.projects.length });
  } else if (cmd === "/audit") {
    switchTab("audit");
    await runAudit();
    out.textContent = "Audit refreshed.";
  } else if (cmd === "/dossier") {
    switchTab("dossier");
    out.textContent = "Switched to Pathway Dossier.";
  } else if (cmd === "/spec") {
    switchTab("spec");
    out.textContent = "Switched to Metabolic Spec.";
  } else if (cmd === "/log") {
    switchTab("log");
    out.textContent = "Switched to Progress & Tree Log.";
  } else if (cmd === "/pareto") {
    switchTab("pareto");
    out.textContent = "Switched to Pareto & Probe.";
  } else if (cmd === "/probe") {
    switchTab("pareto");
    await runProbe();
    out.textContent = "Zero-token probe executed.";
  } else if (cmd === "/export") {
    switchTab("audit");
    await downloadExport("export/bundle", "bundle.zip");
    out.textContent = document.getElementById("audit-output").textContent;
  } else {
    out.textContent = `Unknown slash command: ${cmd}`;
  }
}

function specFromForm() {
  return {
    name: document.getElementById("proj-name").value,
    chassis_profile: document.getElementById("chassis-select").value,
    directive: document.getElementById("directive-input").value,
    aeration_regime: document.getElementById("aeration-regime").value,
    feedstock: document.getElementById("feedstock-input").value,
    target_product: document.getElementById("target-product").value,
    mu_min: readMuMin(),
  };
}

function readMuMin() {
  const v = parseFloat(document.getElementById("mu-min").value);
  return Number.isFinite(v) ? v : 0.2;
}

async function createAndRunProject() {
  const cap = parseFloat(document.getElementById("budget-cap").value || "0.75");
  clearLiveLogs();
  showRunError(null);
  setStageProgress("none", false);
  setProcessingState(true, "Understand", "STARTING \u00B7 PREFLIGHT");
  try {
    const proj = await api("/api/v1/projects", { method: "POST", body: JSON.stringify(specFromForm()) });
    state.activeProjectId = proj.project_id;
    const run = await api("/api/v1/runs", {
      method: "POST",
      body: JSON.stringify({ project_id: proj.project_id, budget_cap_usd: cap, assumptions_approved: true }),
    });
    setTelemetry({ cycle: 0, spent_usd: 0, cap_usd: cap, mode: "EXPLORE" });
    await refreshProjects();
    subscribeRunEvents(run.run_id, proj.project_id);
  } catch (e) {
    setProcessingState(false);
    setStageProgress("none", false);
    showRunError({ code: e.code || "REQUEST_FAILED", message: e.message, hint: e.hint });
    appendLogEntry({ stage: "SYSTEM", status: "error", message: `${e.code || "ERROR"}: ${e.message}` });
  }
}

async function downloadExport(path, fallbackName) {
  if (!state.activeProjectId) return;
  try {
    const res = await fetch(`/api/v1/projects/${state.activeProjectId}/${path}`);
    if (!res.ok) {
      let d = {};
      try {
        d = await res.json();
      } catch {
        d = {};
      }
      throw new Error(d.detail || d.error || `HTTP ${res.status}`);
    }
    const blob = await res.blob();
    const m = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = m ? m[1] : fallbackName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    document.getElementById("audit-output").textContent = `Exported ${a.download} (${blob.size} bytes)`;
  } catch (e) {
    document.getElementById("audit-output").textContent = `EXPORT FAILED: ${e.message}`;
  }
}

function renderLiveReadiness(live) {
  state.liveReady = !live || live.ready;
  if (!live || live.ready) {
    if (state.readinessBanner) {
      showRunError(null);
      state.readinessBanner = false;
    }
    return;
  }
  state.readinessBanner = true;
  showRunError({
    code: live.reasons[0].code,
    message: live.reasons[0].message,
    hint: `${live.reasons[0].hint} Runs will fail closed until this is fixed.`,
  });
}

async function recheckReadiness() {
  // Never trust a stale failure: the server re-evaluates readiness on every call (e.g. after the runtime is built).
  try {
    const caps = await api("/api/v1/capabilities");
    renderLiveReadiness(caps.live);
  } catch {
    // transient; the next tick retries
  }
}

window.addEventListener("DOMContentLoaded", async () => {
  await loadCapabilities();
  window.setInterval(() => {
    if (!state.liveReady) recheckReadiness();
  }, 10000);
  window.addEventListener("focus", () => {
    if (!state.liveReady) recheckReadiness();
  });
  await refreshProjects();
  updateDirectiveCounter();

  document.getElementById("sidebar-toggle").addEventListener("click", toggleRail);
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") {
      e.preventDefault();
      toggleRail();
    }
  });

  document.getElementById("directive-input").addEventListener("input", updateDirectiveCounter);
  document.getElementById("mu-min").addEventListener("input", (e) => { e.target.dataset.touched = "1"; });

  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.getElementById("project-action-mode").value = btn.dataset.mode;
    });
  });

  document.querySelectorAll(".tab").forEach((b) => {
    b.addEventListener("click", () => switchTab(b.dataset.tab));
  });

  document.getElementById("project-filter").addEventListener("input", refreshProjects);
  document.getElementById("undo-trash-btn").addEventListener("click", async () => {
    if (!state.lastTrashedId) return;
    await api(`/api/v1/projects/${state.lastTrashedId}/undo-trash`, { method: "POST" });
    state.lastTrashedId = null;
    document.getElementById("undo-trash-btn").hidden = true;
    await refreshProjects();
  });

  document.getElementById("live-log-toggle").addEventListener("click", () => {
    const box = document.getElementById("live-log-box");
    const btn = document.getElementById("live-log-toggle");
    const collapsed = box.classList.toggle("collapsed");
    btn.textContent = collapsed ? "Expand" : "Collapse";
    btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  });

  document.getElementById("plan-flash-btn").addEventListener("click", async () => {
    setProcessingState(true, "Understand", "PLANNING \u00B7 FLASH");
    showRunError(null);
    appendLogEntry({ stage: "PLANNER", status: "active", message: "Calling Flash planner (live LLM, metered)..." });
    try {
      const plan = await api("/api/v1/plan", {
        method: "POST",
        body: JSON.stringify({
          chassis_profile: document.getElementById("chassis-select").value,
          aeration_regime: document.getElementById("aeration-regime").value,
          feedstock: document.getElementById("feedstock-input").value,
          target_product: document.getElementById("target-product").value,
          mu_min: readMuMin(),
          directive: document.getElementById("directive-input").value,
          budget_cap_usd: parseFloat(document.getElementById("budget-cap").value || "0.75"),
        }),
      });
      const f = plan.fields;
      document.getElementById("aeration-regime").value = f.aeration_regime;
      document.getElementById("feedstock-input").value = f.feedstock;
      document.getElementById("target-product").value = f.target_product;
      document.getElementById("mu-min").value = f.physiological_constraints.mu_min;
      const ul = document.getElementById("assumptions-list");
      ul.innerHTML = "";
      for (const a of plan.assumptions_ledger) {
        const li = document.createElement("li");
        const code = document.createElement("code");
        code.textContent = a.key;
        li.append(code, document.createTextNode(` = ${a.value} (${a.source_tier})`));
        ul.appendChild(li);
      }
      document.getElementById("assumptions-card").hidden = false;
      appendLogEntry({ stage: "PLANNER", status: "warning", message: `Plan ready (planner cost $${Number(plan.planner_cost_usd).toFixed(5)}); ${plan.assumptions_ledger.length} assumptions awaiting approval` });
    } catch (e) {
      showRunError({ code: e.code || "PLAN_FAILED", message: e.message, hint: e.hint });
      appendLogEntry({ stage: "PLANNER", status: "error", message: `${e.code || "ERROR"}: ${e.message}` });
    } finally {
      setProcessingState(false);
    }
  });

  document.getElementById("autofill-run-btn").addEventListener("click", createAndRunProject);
  document.getElementById("approve-run-btn").addEventListener("click", async () => {
    document.getElementById("assumptions-card").hidden = true;
    await createAndRunProject();
  });

  document.getElementById("gen-spec-btn").addEventListener("click", async () => {
    if (!state.activeProjectId) return;
    try {
      const res = await api(`/api/v1/projects/${state.activeProjectId}/spec`, { method: "POST" });
      document.getElementById("spec-render").innerHTML = renderMarkdownWithKatex(res.content);
    } catch (e) {
      document.getElementById("spec-render").textContent = `SPEC UNAVAILABLE: ${e.message}`;
    }
  });

  document.getElementById("run-probe-btn").addEventListener("click", runProbe);
  document.getElementById("run-audit-btn").addEventListener("click", runAudit);
  document.getElementById("slash-run-btn").addEventListener("click", () => {
    handleSlashCommand(document.getElementById("slash-input").value);
  });
  document.getElementById("slash-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") handleSlashCommand(e.target.value);
  });

  document.getElementById("export-sbml-btn").addEventListener("click", () => downloadExport("export/sbml", "model.sbml.xml"));
  document.getElementById("export-bundle-btn").addEventListener("click", () => downloadExport("export/bundle", "bundle.zip"));
  document.getElementById("export-sim-py-btn").addEventListener("click", () => downloadExport("export/sim?lang=python", "simulator.py"));
  document.getElementById("export-sim-rs-btn").addEventListener("click", () => downloadExport("export/sim?lang=rust", "simulator.rs"));
  document.getElementById("export-sim-cpp-btn").addEventListener("click", () => downloadExport("export/sim?lang=cpp20", "simulator.cpp"));
});
