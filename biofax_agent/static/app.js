"use strict";

const STAGES = ["Understand", "Diagnose", "Propose", "Verify", "Integrate", "Simulate", "Evaluate"];

const state = {
  projects: [],
  activeProjectId: null,
  lastTrashedId: null,
  seenLogIds: new Set(),
  logCount: 0,
  telemetry: { cycle: 0, max_cycles: 0, spent_usd: 0, reserved_usd: 0, cap_usd: 0 },
  elapsedTimer: null,
  elapsedStartMs: 0,
  eventSource: null,
  activeRunId: null,
  lastStage: null,
  runStartMs: 0,
  planDigest: null,
  plan: null,
  applying: false,
  awaiting: null,
  probePoint: null,
  paretoPoints: [],
  hybrid: { enabled: false, domains: [], plan: null, overrides: {} },
};

// Optional hybrid coupled modeling (default OFF). Objective labels are deliberately short so the three-column panel never clips at 1280x800.
const HYBRID_STAGES = ["MODEL VERIFY", "PORT BRIDGE", "COUPLED SIM", "PROCESS CHECK"];
const HYBRID_DOMAIN_PRESETS = {
  ELECTROCHEMICAL_CELL: { name: "Electrochemical cell", objective: "Max j_cell, cap V_cell" },
  BIOREACTOR_TRANSPORT: { name: "Bioreactor transport", objective: "Min kLa, min jacket area" },
  PHOTOREACTOR_OPTICS: { name: "Photoreactor optics", objective: "Min lamp power, cap PFD" },
  MICROFLUIDIC_SENSOR: { name: "Microfluidic sensor", objective: "Max signal, cap dP" },
  CONTINUOUS_FLOW_REACTOR: { name: "Continuous-flow reactor", objective: "Max titer, keep wash-out margin" },
};
const byId = (id) => document.getElementById(id);
// every number shown on screen goes through formatters.js; numbers sent to the API are never reformatted
const fmt = window.BiofaxFormat;
const syncBuildIndicator = () => { if (window.SimWB) SimWB.syncIndicator(); };

const SS_RUN = "biofax.activeRunId";
const SS_PROJECT = "biofax.activeProjectId";
const SS_SELECTED = "biofax.selectedProjectId"; // the project open on screen, kept across a reload even when no run is attached (R-08)

function persistActiveRun(runId, projectId) {
  try {
    sessionStorage.setItem(SS_RUN, runId);
    sessionStorage.setItem(SS_PROJECT, projectId || "");
  } catch { /* storage disabled: reload re-attach is simply unavailable */ }
}

function clearPersistedRun() {
  try {
    sessionStorage.removeItem(SS_RUN);
    sessionStorage.removeItem(SS_PROJECT);
  } catch { /* ignore */ }
}

function persistSelected(projectId) {
  try {
    if (projectId) sessionStorage.setItem(SS_SELECTED, projectId);
    else sessionStorage.removeItem(SS_SELECTED);
  } catch { /* storage disabled: the project is simply not restored after a reload */ }
}

function nowHms() {
  return new Date().toISOString().slice(11, 19);
}

function setStageProgress(activeStage, allDone = false, haltedStage = null) {
  const nodes = Array.from(document.querySelectorAll("#cegis-nodes .cegis-node"));
  const conns = Array.from(document.querySelectorAll("#cegis-nodes .cegis-conn"));
  const idx = STAGES.indexOf(activeStage);
  const halt = haltedStage ? STAGES.indexOf(haltedStage) : -1;
  nodes.forEach((n, i) => {
    n.classList.remove("done", "active", "halted");
    if (halt >= 0) {
      // a run that stopped short: stages before the halt are done, the halt stage is flagged, the rest stay untouched
      if (i < halt) n.classList.add("done");
      else if (i === halt) n.classList.add("halted");
    } else if (allDone || (idx >= 0 && i < idx)) n.classList.add("done");
    else if (idx >= 0 && i === idx) n.classList.add("active");
  });
  conns.forEach((c, i) => {
    c.classList.remove("done", "incoming");
    if (halt >= 0) {
      if (i < halt) c.classList.add("done");
    } else if (allDone || (idx >= 0 && i < idx - 1)) c.classList.add("done");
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
  const hudEl = document.getElementById("hud-status");
  if (hudEl) hudEl.hidden = Boolean(active); // while something is processing, the PROCESSING chip replaces the project-state chip
  if (logDot) logDot.hidden = !active;

  if (active) {
    setStageProgress(stage, false);
    if (phaseEl) phaseEl.textContent = phaseText || `PROCESSING · ${stage.toUpperCase()}`;
    if (!state.elapsedTimer) {
      // single authoritative start: the server's run_started.started_at (survives reloads); local clock only for non-run activity
      // R-06: a run attached before its server start time is known (reload, resume) shows "--:--", never a false 00:00
      state.elapsedStartMs = state.runStartMs || (state.activeRunId ? 0 : Date.now());
      const tick = () => {
        if (clockEl) clockEl.textContent = state.elapsedStartMs ? fmt.formatClock(Math.max(0, (Date.now() - state.elapsedStartMs) / 1000)) : "--:--";
      };
      tick();
      state.elapsedTimer = window.setInterval(tick, 1000);
    }
  } else {
    if (state.elapsedTimer) {
      window.clearInterval(state.elapsedTimer);
      state.elapsedTimer = null;
    }
    state.runStartMs = 0;
  }
  const stopBtn = document.getElementById("stop-run-btn");
  if (stopBtn) stopBtn.hidden = !(active && state.activeRunId);
}

function revealLiveLog() {
  // the Processing Log is always expanded and in view the moment a run starts (never hidden behind a collapsed panel)
  const box = document.getElementById("live-log-box");
  const btn = document.getElementById("live-log-toggle");
  if (!box) return;
  box.classList.remove("collapsed");
  if (btn) {
    btn.textContent = "Collapse";
    btn.setAttribute("aria-expanded", "true");
  }
  box.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

function setHybridSubstage(sub, final = null) {
  const box = byId("hybrid-substages");
  if (!box) return;
  const cur = HYBRID_STAGES.indexOf(sub);
  if (cur < 0 && !final) return;
  box.hidden = false;
  box.querySelectorAll(".hybrid-sub").forEach((chip) => {
    const i = HYBRID_STAGES.indexOf(chip.dataset.substage);
    chip.classList.remove("active", "done", "halted");
    if (final === "done") chip.classList.add("done");
    else if (final === "halted") {
      if (i < cur) chip.classList.add("done");
      else if (i === cur) chip.classList.add("halted");
    } else if (i < cur) chip.classList.add("done");
    else if (i === cur) chip.classList.add("active");
  });
}

function hideHybridSubstages() {
  const box = byId("hybrid-substages");
  if (!box) return;
  box.hidden = true;
  box.querySelectorAll(".hybrid-sub").forEach((chip) => chip.classList.remove("active", "done", "halted"));
  state.hybridSub = null;
}

function clearLiveLogs() {
  hideHybridSubstages();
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
  // event ids restart at 1 for every run id (a resumed run is a new run), so the key is scoped by run: events 1..K of a resume are never dropped
  const dedupKey = entry.event_id != null ? `sse:${entry.run_id || state.activeRunId || "static"}:${entry.event_id}` : null;
  if (dedupKey && state.seenLogIds.has(dedupKey)) return;
  if (dedupKey) state.seenLogIds.add(dedupKey);

  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 28;
  const idle = box.querySelector(".log-idle");
  if (idle) idle.remove();

  const status = entry.status || "completed";
  const iconMap = { completed: "\u2713", active: "\u25CF", progress: "\u25CC", proof: "\u25C6", warning: "\u25B2", error: "\u2715" };

  // throttled provider heartbeats update ONE row in place (stage + elapsed + token estimate) instead of flooding the log
  if (status === "progress") {
    const last = box.lastElementChild;
    if (last && last.classList.contains("status-progress") && last.dataset.stage === String(entry.stage || "")) {
      last.querySelector(".log-ts").textContent = entry.timestamp || nowHms();
      last.querySelector(".log-msg").textContent = fmt.formatText(entry.message);
      last.dataset.beats = String(Number(last.dataset.beats || "1") + 1);
      if (nearBottom) box.scrollTop = box.scrollHeight;
      return;
    }
  }

  const row = document.createElement("div");
  row.className = `log-row status-${status}`;
  if (entry.event_id != null) row.dataset.eventId = String(entry.event_id);
  row.dataset.stage = String(entry.stage || "");
  row.dataset.beats = "1";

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
  msg.textContent = fmt.formatText(entry.message);

  row.append(ts, ic, st, msg);
  if (entry.substage) {
    const sub = document.createElement("span");
    sub.className = "log-sub mono";
    sub.textContent = String(entry.substage);
    msg.appendChild(sub); // inside the message cell so the 4-column log grid is never disturbed
  }
  box.appendChild(row);

  if (status !== "progress") state.logCount += 1; // live-only heartbeats are not steps: the badge must not shift on reload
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
  msg.textContent = ` ${fmt.formatText(err.message)}`;
  box.append(code, msg);
  if (err.hint) {
    const hint = document.createElement("div");
    hint.className = "run-error-hint";
    hint.textContent = fmt.formatText(err.hint);
    box.appendChild(hint);
  }
  if (err.spend_note) { // R-13: the displayed spend includes a conservative worst-case booking made after a crash
    const note = document.createElement("div");
    note.className = "run-error-note";
    note.textContent = fmt.formatText(err.spend_note);
    box.appendChild(note);
  }
}

// Project-state chip: the status of the project on screen (never "PROCESSING" or a run mode for something that is not running).
function hudStateFor(status, tampered = false) {
  const s = String(status || "").toUpperCase();
  if (tampered) return { key: "tampered", label: "TAMPERED" };
  if (!s || s === "DRAFT" || s === "PENDING") return { key: "idle", label: "IDLE" };
  if (s === "RUNNING") return { key: "idle", label: "PROCESSING" };
  if (s.includes("INFEASIBILITY")) return { key: "infeasible", label: "INFEASIBLE" };
  if (s.startsWith("CERTIFIED")) return { key: "certified", label: "CERTIFIED" };
  if (s === "RUN_PAUSED") return { key: "paused", label: "PAUSED" };
  if (s === "AWAITING_ASSUMPTIONS") return { key: "awaiting", label: "AWAITING APPROVAL" };
  if (s === "RUN_FAILED") return { key: "failed", label: "FAILED" };
  if (s.includes("INCONCLUSIVE")) return { key: "inconclusive", label: "INCONCLUSIVE" };
  return { key: "idle", label: s.replace(/_/g, " ") };
}

function setHudStatus(status, tampered = false) {
  const el = document.getElementById("hud-status");
  if (el) {
    const st = hudStateFor(status, tampered);
    el.textContent = st.label;
    el.dataset.state = st.key;
    el.title = `Project status: ${status || "no project"}`;
  }
  const mode = document.getElementById("telemetry-mode");
  if (mode && String(status || "").toUpperCase() !== "RUNNING") mode.textContent = "MODE: \u2014"; // a run mode only exists while a run is live
}

function setTelemetry(t) {
  if (!t) return;
  if (t.reset) state.telemetry = { cycle: 0, max_cycles: 0, spent_usd: 0, reserved_usd: 0, cap_usd: 0 };
  for (const k of ["cycle", "max_cycles", "spent_usd", "reserved_usd", "cap_usd"]) {
    if (t[k] != null && Number.isFinite(Number(t[k]))) state.telemetry[k] = Number(t[k]);
  }
  const cur = state.telemetry;
  const cyc = document.getElementById("telemetry-cycles");
  const spend = document.getElementById("telemetry-spend");
  const mode = document.getElementById("telemetry-mode");
  if (cyc) cyc.textContent = cur.max_cycles ? `Cycle ${cur.cycle}/${cur.max_cycles}` : `Cycle ${cur.cycle}`;
  if (spend) {
    spend.textContent = `${fmt.formatUsd(cur.spent_usd)} / ${fmt.formatUsd(cur.cap_usd, { kind: "cap" })}`;
    spend.title = cur.reserved_usd > 0 ? `settled ${fmt.formatUsd(cur.spent_usd)}; ${fmt.formatUsd(cur.reserved_usd)} reserved for in-flight calls` : "settled spend / hard cap";
  }
  if (mode && t.mode) mode.textContent = `MODE: ${t.mode}`;
}

// Project payloads carry the live snapshot (mid-run / paused / failed) and the sealed results (finished); either way the HUD must show
// the real numbers on selection, never the previous project's and never a stale "Cycle 0 / $0.0000".
function hydrateTelemetry(proj) {
  setHudStatus(proj.status, proj.integrity === "TAMPERED");
  const lt = proj.live_telemetry || null;
  const res = proj.results || null;
  const finished = res && !["RUNNING", "RUN_PAUSED", "RUN_FAILED", "AWAITING_ASSUMPTIONS"].includes(String(proj.status));
  if (finished) setTelemetry({ reset: true, cycle: res.cycles, max_cycles: lt ? lt.max_cycles : 0, spent_usd: res.spent_usd, cap_usd: res.cap_usd });
  else if (lt) setTelemetry({ reset: true, cycle: lt.cycle, max_cycles: lt.max_cycles, spent_usd: lt.spent_usd, reserved_usd: lt.reserved_usd, cap_usd: lt.cap_usd });
  else setTelemetry({ reset: true, cycle: proj.cycles || 0, spent_usd: proj.spent_usd || 0, cap_usd: proj.budget_cap_usd || 0 });
  const note = proj.status === "RUN_FAILED" && proj.error && proj.error.spend_note;
  if (note) document.getElementById("telemetry-spend").title = note;
}

function terminalTelemetry(d) {
  setTelemetry({ cycle: d.cycle ?? d.cycles, max_cycles: d.max_cycles, spent_usd: d.spent_usd, reserved_usd: 0, cap_usd: d.cap_usd });
}

function closeEventSource() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
}

function endRun() {
  closeEventSource();
  setProcessingState(false);
  state.activeRunId = null;
  clearPersistedRun();
  syncBuildIndicator();
}

const GROUP_TITLES = {
  METABOLIC_PRIOR: "Metabolic priors (sealed packs and LLM-inferred values)",
  ENGINEERING_PRIOR: "Engineering priors (empirical, need your sign-off)",
};

function assumptionLine(a) {
  const li = document.createElement("li");
  if (a.source_tier === "LLM_INFERRED") li.classList.add("tier-llm");
  const code = document.createElement("code");
  code.textContent = a.key;
  const raw = a.value_jcs ?? a.value;
  const val = Number.isFinite(Number(raw)) && String(raw).trim() !== "" ? fmt.formatExact(Number(raw)) : fmt.formatText(raw);
  li.append(code, document.createTextNode(` = ${val}${a.unit ? ` ${a.unit}` : ""} (${a.source_tier})`));
  if (a.lo != null && a.hi != null) {
    const rng = document.createElement("span");
    rng.className = "prior-range";
    rng.textContent = ` range ${fmt.formatExact(a.lo)} to ${fmt.formatExact(a.hi)}`;
    li.appendChild(rng);
  }
  if (a.rationale) {
    const why = document.createElement("span");
    why.className = "prior-range";
    why.textContent = ` \u2014 ${a.rationale}`;
    li.appendChild(why);
  }
  return li;
}

// One flat list for a pure metabolic ledger (unchanged); grouped Amber sections only when the ledger carries hybrid groups.
// `ids` selects the target containers: the in-run pause card (default) or the Plan Review card.
function renderAssumptionItems(items, ids = { list: "assumptions-list", groups: "assumptions-groups" }) {
  const ul = byId(ids.list);
  const groups = byId(ids.groups);
  ul.innerHTML = "";
  groups.innerHTML = "";
  const grouped = (items || []).some((a) => a.group);
  ul.hidden = grouped;
  groups.hidden = !grouped;
  if (!grouped) {
    for (const a of items || []) ul.appendChild(assumptionLine(a));
    return;
  }
  const order = ["METABOLIC_PRIOR", "ENGINEERING_PRIOR"];
  const buckets = new Map(order.map((g) => [g, []]));
  for (const a of items) {
    const g = a.group || "METABOLIC_PRIOR";
    if (!buckets.has(g)) buckets.set(g, []);
    buckets.get(g).push(a);
  }
  for (const [g, list] of buckets) {
    if (!list.length) continue;
    const sec = document.createElement("section");
    sec.className = "assumption-group";
    sec.dataset.group = g;
    const h = document.createElement("h4");
    h.textContent = GROUP_TITLES[g] || g;
    const cnt = document.createElement("span");
    cnt.className = "group-count mono";
    cnt.textContent = String(list.length);
    h.appendChild(cnt);
    const ul2 = document.createElement("ul");
    for (const a of list) ul2.appendChild(assumptionLine(a));
    sec.append(h, ul2);
    groups.appendChild(sec);
  }
}

function showAwaiting(d, projectId) {
  state.awaiting = { runId: d.run_id, digest: d.digest, projectId };
  renderAssumptionItems(d.assumptions || []);
  const hybrid = (d.assumptions || []).some((a) => a.group);
  byId("assumptions-title").textContent = hybrid
    ? "Run paused \u2014 approve metabolic and engineering priors to certify"
    : "Run paused \u2014 approve LLM-inferred assumptions to certify";
  byId("approve-run-btn").textContent = "Approve Assumptions & Run";
  byId("assumptions-card").hidden = false;
}

// Re-hydrate the Simulator Workbench for a project whose state just changed (run finished, failed, paused, awaiting approval) without a reload.
async function refreshWorkbenchFor(projectId, { retryUntilReady = false } = {}) {
  if (!window.SimWB) return;
  for (let attempt = 0; attempt < (retryUntilReady ? 4 : 1); attempt += 1) {
    if (state.activeProjectId !== projectId) return;
    try {
      const proj = await api(`/api/v1/projects/${projectId}`);
      if (state.activeProjectId !== projectId) return;
      const info = await SimWB.load(projectId, proj);
      if (!retryUntilReady || (info && info.ready === true)) return;
    } catch {
      return;
    }
    await new Promise((resolve) => window.setTimeout(resolve, 1500)); // Tier-1 sealing is sub-second; this only covers a slow disk
  }
}

function subscribeRunEvents(runId, projectId) {
  closeEventSource();
  state.activeRunId = runId;
  state.lastStage = null;
  persistActiveRun(runId, projectId);
  syncBuildIndicator();
  const es = new EventSource(`/api/v1/runs/${runId}/events`);
  state.eventSource = es;
  setProcessingState(true, "Understand", "PROCESSING \u00B7 LIVE RUN");
  revealLiveLog();
  const parse = (ev) => {
    try {
      return JSON.parse(ev.data);
    } catch {
      return null;
    }
  };
  const eid = (ev) => (ev.lastEventId ? Number(ev.lastEventId) : null);
  es.addEventListener("run_started", (ev) => {
    const d = parse(ev);
    if (!d) return;
    if (d.started_at) {
      state.runStartMs = Math.min(Date.now(), Math.round(d.started_at * 1000));
      state.elapsedStartMs = state.runStartMs;
    }
    // a resumed run restores the ledger's spend and the next cycle; only a fresh run starts the HUD from zero
    setTelemetry({ reset: !d.resumed, cycle: d.cycle ?? 0, max_cycles: d.max_cycles, spent_usd: d.spent_usd ?? 0, reserved_usd: 0, cap_usd: d.cap_usd, mode: d.mode });
  });
  es.addEventListener("step_log", (ev) => {
    const data = parse(ev);
    if (!data) return;
    appendLogEntry({ ...data, event_id: eid(ev) ?? data.event_id });
    if (Number.isInteger(data.cycle) && data.cycle > state.telemetry.cycle && data.status !== "progress") setTelemetry({ cycle: data.cycle });
    if (data.substage) {
      state.hybridSub = data.substage;
      setHybridSubstage(data.substage);
    }
    if (data.stage && STAGES.includes(data.stage)) {
      state.lastStage = data.stage;
      setProcessingState(true, data.stage);
    }
  });
  es.addEventListener("telemetry", (ev) => setTelemetry(parse(ev)));
  es.addEventListener("cycle_started", (ev) => {
    const d = parse(ev);
    if (d) setTelemetry({ cycle: d.cycle, max_cycles: d.max_cycles });
  });
  es.addEventListener("budget_update", (ev) => {
    const d = parse(ev);
    if (d) setTelemetry({ cycle: d.cycle, spent_usd: d.spent_usd, reserved_usd: d.reserved_usd, cap_usd: d.cap_usd });
  });
  es.addEventListener("run_completed", async (ev) => {
    const d = parse(ev) || {};
    endRun();
    // only a certified run completes every stage; an inconclusive one halts where it actually stopped
    const coupledProof = Boolean(d.hybrid && d.hybrid.status === "INFEASIBLE");
    if (String(d.verdict || "").startsWith("CERTIFIED") || coupledProof) setStageProgress("Evaluate", true);
    else setStageProgress("none", false, state.lastStage || "Evaluate");
    if (d.hybrid) setHybridSubstage(state.hybridSub || "PROCESS CHECK", d.hybrid.status === "PASS" || coupledProof ? "done" : "halted");
    terminalTelemetry(d);
    showRunError(null);
    if (projectId && state.activeProjectId === projectId) {
      await selectProject(projectId, { keepLogs: true });
      if (String(d.verdict || "").startsWith("CERTIFIED") && window.SimWB && !SimWB.isCertified()) await refreshWorkbenchFor(projectId, { retryUntilReady: true });
    } else await refreshProjects();
  });
  es.addEventListener("run_failed", async (ev) => {
    const d = parse(ev) || {};
    const halted = state.lastStage;
    endRun();
    terminalTelemetry(d);
    setHudStatus("RUN_FAILED");
    if (d.spend_note) document.getElementById("telemetry-spend").title = d.spend_note;
    setStageProgress("none", false, halted);
    if (state.hybridSub) setHybridSubstage(state.hybridSub, "halted");
    showRunError({ code: d.code, message: d.message, hint: d.hint, spend_note: d.spend_note });
    appendLogEntry({ event_id: eid(ev), stage: "SYSTEM", status: "error", message: `${d.code}: ${d.message}` });
    await refreshProjects();
    if (projectId) await refreshWorkbenchFor(projectId);
  });
  es.addEventListener("run_paused", async (ev) => {
    const d = parse(ev) || {};
    const halted = state.lastStage;
    endRun();
    terminalTelemetry(d);
    setHudStatus("RUN_PAUSED");
    state.pausedRunId = d.run_id;
    setStageProgress("none", false, halted);
    appendLogEntry({ event_id: eid(ev), stage: "SYSTEM", status: "warning", message: `Run paused at cycle ${d.cycle} (settled ${fmt.formatUsd(d.spent_usd)}); use Resume to continue from the checkpoint` });
    const rb = document.getElementById("resume-run-btn");
    if (rb) rb.hidden = false;
    await refreshProjects();
    if (projectId) await refreshWorkbenchFor(projectId);
  });
  es.addEventListener("awaiting_assumptions", async (ev) => {
    const d = parse(ev) || {};
    const halted = state.lastStage;
    endRun();
    terminalTelemetry(d);
    setHudStatus("AWAITING_ASSUMPTIONS");
    setStageProgress("none", false, halted);
    appendLogEntry({ event_id: eid(ev), stage: "SYSTEM", status: "warning", message: `Paused: ${(d.assumptions || []).length} assumption(s) await your approval` });
    showAwaiting(d, projectId);
    await refreshProjects();
    if (projectId) await refreshWorkbenchFor(projectId);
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
  state.paretoPoints = points || [];
  if (!points || !points.length) {
    // two centred lines: one line at this size is wider than the 460-unit viewBox and was cut off
    svg.innerHTML = '<g fill="#94A3B8" font-size="12" font-family="monospace" text-anchor="middle"><text x="230" y="114">No verified Pareto points yet</text><text x="230" y="134">run a pathway to certification</text></g>';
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
      return `<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="${r}" fill="${fill}" stroke="#070B12" stroke-width="1.5"><title>mu=${fmt.formatMetric(c.p.mu)}, v_prod=${fmt.formatMetric(c.p.v_prod)}</title></circle>`;
    })
    .join("");
  const xt = [0, 0.25, 0.5, 0.75, 1.0]
    .map((f) => `<text x="${(52 + f * 375).toFixed(1)}" y="214" fill="#94A3B8" font-size="9.5" font-family="monospace" text-anchor="middle" class="tick tick-x">${fmt.formatTick(f * maxMu, maxMu / 4)}</text>`)
    .join("");
  const yt = [0, 0.25, 0.5, 0.75, 1.0]
    .map((f) => `<text x="46" y="${(200 - f * 165 + 3).toFixed(1)}" fill="#94A3B8" font-size="9.5" font-family="monospace" text-anchor="end" class="tick tick-y">${fmt.formatTick(f * maxV, maxV / 4)}</text>`)
    .join("");
  const ticks = xt + yt;
  let probeMarker = "";
  const pp = state.probePoint;
  if (pp && Number.isFinite(pp.mu)) {
    const px = 52 + Math.min(pp.mu / maxMu, 1.05) * 375;
    if (pp.infeasible) {
      probeMarker = `<g class="probe-marker infeasible"><line x1="${px.toFixed(1)}" y1="25" x2="${px.toFixed(1)}" y2="200" stroke="#F43F5E" stroke-dasharray="4,3" stroke-width="1.5" /><text x="${(px + 4).toFixed(1)}" y="38" fill="#F43F5E" font-size="10" font-family="monospace">probe: infeasible</text></g>`;
    } else {
      const py = 200 - Math.min(pp.v_prod / maxV, 1.1) * 165;
      probeMarker = `<g class="probe-marker"><path d="M ${px.toFixed(1)} ${(py - 7).toFixed(1)} L ${(px + 6).toFixed(1)} ${py.toFixed(1)} L ${px.toFixed(1)} ${(py + 7).toFixed(1)} L ${(px - 6).toFixed(1)} ${py.toFixed(1)} Z" fill="#818CF8" stroke="#070B12" stroke-width="1.5"><title>probe: mu=${fmt.formatMetric(pp.mu)}, v_prod=${fmt.formatMetric(pp.v_prod)}</title></path></g>`;
    }
  }
  svg.innerHTML = `
    ${gridY}
    <line x1="52" y1="200" x2="435" y2="200" stroke="rgba(148,163,184,0.28)" />
    <line x1="52" y1="25" x2="52" y2="200" stroke="rgba(148,163,184,0.28)" />
    ${ticks}
    ${probeMarker}
    <text x="220" y="236" fill="#94A3B8" font-size="11" font-family="monospace">Growth Rate mu (h^-1)</text>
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
  const sel = document.getElementById("chassis-select");
  sel.innerHTML = caps.chassis_profiles
    .map((p) => `<option value="${p}">${p}</option>`)
    .join("");
  sel.addEventListener("change", applyChassisCapability);
  const dflt = ((caps.composer || {}).defaults) || {};
  if (dflt.budget_cap_usd != null) byId("budget-cap").value = String(dflt.budget_cap_usd);
  applyChassisCapability();
}

// Per-chassis capability (from the sealed packs): no growth model => mu_min is fixed at 0 and the field is disabled. The top-bar
// selector is the ONLY chassis control; the composer shows a quiet hint that always mirrors it.
function renderChassisHint(name, cap) {
  const el = byId("chassis-hint");
  if (!el) return;
  const scope = cap.certification_scope === "HOST_GEM" ? "certified against the host genome-scale model" : "pathway-only certification (host model presence is not checked)";
  el.textContent = cap.has_growth_model === false
    ? `${name} \u00B7 ${scope} \u00B7 no sealed growth-associated ATP model, so \u03BCmin is fixed at 0.`
    : `${name} \u00B7 ${scope} \u00B7 growth-coupled: \u03BCmin defaults to ${fmt.formatExact(cap.default_mu_min ?? 0.2)} h\u207B\u00B9.`;
}

function applyChassisCapability() {
  const name = byId("chassis-select").value;
  const cap = ((state.caps || {}).chassis_capabilities || {})[name] || {};
  const mu = byId("mu-min");
  if (!mu) return;
  state.applying = true;
  if (cap.has_growth_model === false) {
    if (!mu.disabled) mu.dataset.stash = mu.value;
    mu.value = "0";
    mu.disabled = true;
    mu.title = `${name} has no sealed growth-associated ATP model: mu_min is fixed at 0.`;
  } else {
    const wasFixed = mu.disabled;
    mu.disabled = false;
    mu.title = "";
    if (wasFixed) mu.value = mu.dataset.stash || String(cap.default_mu_min ?? 0.2);
    else if (cap.default_mu_min != null && !mu.dataset.touched) mu.value = String(cap.default_mu_min);
  }
  state.applying = false;
  setFieldError("mu-min", "");
  renderChassisHint(name, cap);
  onComposerEdit("The chassis profile changed");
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

    // a project whose sealed artifacts fail verification is never shown as certified or simulator-ready (fail closed)
    const tampered = p.integrity === "TAMPERED" || Boolean(p.simulator && p.simulator.tampered);
    const pill = document.createElement("span");
    pill.className = tampered ? "verdict-pill tampered" : `verdict-pill ${verdictClass(p.status)}`;
    pill.textContent = tampered ? "TAMPERED" : p.status || "PENDING";
    if (tampered) pill.title = `Integrity check failed (${p.status || "unknown status"}): ${p.integrity_error || (p.simulator && p.simulator.detail) || "sealed artifact mismatch"}`;

    meta.append(strong, idSpan, pill);
    if (!tampered && String(p.status || "").includes("CERTIFIED")) {
      const scope = document.createElement("span");
      scope.className = "scope-tag";
      scope.textContent = "PATHWAY-ONLY";
      scope.title = "The pathway block is certified; the host chassis is represented by its sealed energy/cofactor pack only (genome-scale presence unchecked).";
      meta.appendChild(scope);
    }
    if (!tampered && p.simulator && p.simulator.ready === true) {
      const sp = document.createElement("span");
      sp.className = "sim-pill mono";
      sp.textContent = "SIM READY";
      sp.title = `Verified simulator archive blake3:${String(p.simulator.manifest_seal || "").slice(0, 12)} \u00B7 ${(p.simulator.functions_enabled || []).length} functions enabled`;
      meta.appendChild(sp);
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
  syncBuildIndicator();
}

function hideAssumptionsCard() {
  document.getElementById("assumptions-card").hidden = true;
  document.getElementById("assumptions-list").innerHTML = "";
  byId("assumptions-groups").innerHTML = "";
  byId("assumptions-groups").hidden = true;
}

async function selectProject(projectId, opts = {}) {
  const switched = state.activeProjectId !== projectId;
  state.activeProjectId = projectId;
  persistSelected(projectId);
  if (switched) {
    byId("iterate-warning").hidden = true;
    // the previous project's stream must not leak into this one (and a reload re-attaches only the project actually on screen)
    closeEventSource();
    state.activeRunId = null;
    clearPersistedRun();
    setProcessingState(false);
    // a pending "Approve Empirical Assumptions Ledger" card belongs to the previous project / form, never to this one (re-shown below
    // when THIS project is the one awaiting approval)
    hideAssumptionsCard();
    state.awaiting = null;
    discardPlan();
    if (window.SimWB) SimWB.beginSwitch(projectId); // blank the Workbench NOW; the previous project's plots must not linger while this one loads
  }
  const proj = await api(`/api/v1/projects/${projectId}`);
  if (state.activeProjectId !== projectId) return; // the user already clicked another project while this one was loading
  document.getElementById("dossier-render").innerHTML = renderMarkdownWithKatex(proj.dossier_md || "*No sealed dossier yet.*");
  document.getElementById("spec-render").innerHTML = renderMarkdownWithKatex(proj.metabolic_spec_md || "*Complete a run, then click Generate / Refresh Spec*");
  document.getElementById("log-render").textContent = fmt.formatText(proj.progress_log_md || "No log entries yet.");
  renderHybridProject(proj, switched);
  renderParetoChart(proj.pareto_points);
  if (!opts.keepLogs) {
    clearLiveLogs();
    if (Array.isArray(proj.recent_logs)) for (const entry of proj.recent_logs) appendLogEntry({ run_id: proj.last_run_id, ...entry });
  }
  hydrateTelemetry(proj);
  if (proj.results) {
    if (proj.status === "CERTIFIED_FEASIBLE" || (proj.results.hybrid && proj.results.hybrid.status === "INFEASIBLE")) setStageProgress("Evaluate", true);
  }
  showRunError(proj.status === "RUN_FAILED" ? proj.error : null);
  const rb = document.getElementById("resume-run-btn");
  if (rb) {
    rb.hidden = proj.status !== "RUN_PAUSED";
    if (proj.status === "RUN_PAUSED") state.pausedRunId = proj.last_run_id;
  }
  if (proj.status === "AWAITING_ASSUMPTIONS" && proj.awaiting) showAwaiting({ ...proj.awaiting }, projectId);
  const incomplete = ["INCONCLUSIVE", "RUN_FAILED", "RUN_PAUSED", "AWAITING_ASSUMPTIONS"].some((k) => String(proj.status || "").includes(k));
  if (incomplete) setStageProgress("none", false, proj.status === "RUN_FAILED" || proj.status === "RUN_PAUSED" ? "Verify" : "Evaluate");
  if (proj.active_run_id && state.activeRunId !== proj.active_run_id) {
    clearLiveLogs();
    const t0 = proj.live_telemetry && Number(proj.live_telemetry.started_at);
    if (Number.isFinite(t0) && t0 > 0) state.runStartMs = Math.min(Date.now(), Math.round(t0 * 1000)); // R-06: seed from the server before the clock starts
    subscribeRunEvents(proj.active_run_id, projectId);
  }
  if (window.SimWB) await SimWB.load(projectId, proj);
  await runAudit();
  await refreshProjects();
  updateParentPill();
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
  // Rose/crimson is reserved for real failures (tamper, or a finished project whose sealed files went missing).
  // A project that has not sealed anything yet (draft / running / paused / awaiting approval / failed before sealing) is just "no sealed run".
  const proj = state.projects.find((p) => p.project_id === state.activeProjectId);
  const unsealedYet = !res.ok && res.kind === "missing" && (!proj || ["DRAFT", "RUNNING", "RUN_PAUSED", "AWAITING_ASSUMPTIONS", "RUN_FAILED", "PENDING"].includes(String(proj.status)));
  if (res.ok) {
    badgeText.textContent = "AUDIT: VERIFIED \u00B7 0x16";
    badge.className = "audit-badge ok";
  } else if (unsealedYet) {
    badgeText.textContent = "AUDIT: NO SEALED RUN YET";
    badge.className = "audit-badge pending";
  } else {
    badgeText.textContent = res.kind === "tamper" ? "AUDIT: TAMPER DETECTED" : "AUDIT: MISSING / FAILED";
    badge.className = "audit-badge fail";
  }
  const chip = document.getElementById("dossier-hash-chip");
  if (chip) chip.textContent = res.dossier_seal ? `blake3:${String(res.dossier_seal).slice(0, 12)}` : "unverified";
  document.getElementById("audit-output").textContent = fmt.formatJson(res);
}

async function runProbe(params = null) {
  if (!state.activeProjectId) {
    document.getElementById("probe-output").textContent = "PROBE FAILED: select a certified project first.";
    return { ok: false, message: "No active project" };
  }
  const body = params || {
    glucose_uptake: parseFloat(document.getElementById("probe-glc").value || "10.0"),
    mu_min: parseFloat(document.getElementById("probe-mu").value || "0.2"),
  };
  if (!Number.isFinite(body.glucose_uptake ?? 0) || !Number.isFinite(body.mu_min ?? 0)) {
    document.getElementById("probe-output").textContent = "PROBE FAILED: parameters must be finite numbers.";
    return { ok: false, message: "Parameters must be finite numbers" };
  }
  setProcessingState(true, "Simulate", "PROBING \u00B7 ZERO-TOKEN");
  const out = document.getElementById("probe-output");
  try {
    const res = await api(`/api/v1/projects/${state.activeProjectId}/probe`, { method: "POST", body: JSON.stringify(body) });
    out.textContent = fmt.formatJson(res);
    state.probePoint = res.v_prod_max == null ? { mu: res.mu_min, v_prod: null, infeasible: true } : { mu: res.mu_min, v_prod: res.v_prod_max };
    renderParetoChart(state.paretoPoints);
    const short = (v) => fmt.formatMetric(v, { compact: true });
    const summary = res.v_prod_max == null
      ? `INFEASIBLE at glucose_uptake=${short(res.glucose_uptake)}, mu_min=${short(res.mu_min)} (LP ${res.fba_status})`
      : `v_prod_max=${short(res.v_prod_max)}, MDF=${short(res.mdf_kj_mol)} kJ/mol, native=${res.native_status}`;
    appendLogEntry({ stage: "PROBE", status: res.v_prod_max == null ? "warning" : "completed", message: `Zero-token probe on sealed model ${String(res.model_seal).slice(0, 12)}: ${summary}` });
    return { ok: true, message: summary };
  } catch (e) {
    out.textContent = `PROBE FAILED: ${e.message}${e.hint ? `\n${e.hint}` : ""}`;
    return { ok: false, message: e.message };
  } finally {
    setProcessingState(false);
  }
}

// "/probe glucose_uptake=8 mu_min=0.1" (aliases: glc, uptake, mu). Unknown keys / non-numbers are explicit errors.
function parseProbeArgs(tokens) {
  const alias = { glucose_uptake: "glucose_uptake", glc: "glucose_uptake", uptake: "glucose_uptake", mu_min: "mu_min", mu: "mu_min" };
  const params = {};
  for (const t of tokens) {
    const m = /^([A-Za-z_]+)=(.*)$/.exec(t);
    if (!m) return { error: `malformed argument '${t}' (expected key=value)` };
    const key = alias[m[1].toLowerCase()];
    if (!key) return { error: `unknown probe parameter '${m[1]}' (allowed: glucose_uptake, mu_min)` };
    if (!/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(m[2])) return { error: `'${m[2]}' is not a number for ${m[1]}` };
    params[key] = Number(m[2]);
  }
  return { params };
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
}

const EXPORT_MODES = {
  sbml: ["export/sbml", "model.sbml.xml"],
  bundle: ["export/bundle", "bundle.zip"],
  // the sealed, parity-checked simulator archive zips (same artifact as Simulator Workbench \u2192 Export & Build)
  sim: ["export/sim?lang=python", "sim_python.zip"],
  python: ["export/sim?lang=python", "sim_python.zip"],
  rust: ["export/sim?lang=rust", "sim_rust.zip"],
  cpp20: ["export/sim?lang=cpp20", "sim_cpp20.zip"],
};

async function handleSlashCommand(raw) {
  const parts = (raw || "").trim().split(/\s+/).filter(Boolean);
  const cmd = parts[0] || "";
  const args = parts.slice(1);
  const out = document.getElementById("slash-output");
  out.hidden = false;
  if (cmd === "/status") {
    out.textContent = fmt.formatJson({ activeProjectId: state.activeProjectId, activeRunId: state.activeRunId, totalProjects: state.projects.length, tokens_spent: 0 }, 0);
  } else if (cmd === "/audit") {
    switchTab("audit");
    await runAudit();
    out.textContent = document.getElementById("audit-output").textContent || "Audit refreshed.";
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
    out.textContent = "Switched to Simulator Workbench.";
  } else if (cmd === "/probe") {
    switchTab("pareto");
    const parsed = parseProbeArgs(args);
    if (parsed.error) {
      out.textContent = `PROBE ARGUMENT ERROR: ${parsed.error}`;
      return;
    }
    const res = await runProbe(args.length ? parsed.params : null);
    out.textContent = res.ok ? `Probe OK (zero tokens): ${res.message}` : `PROBE FAILED: ${res.message}`;
  } else if (cmd === "/sim") {
    out.textContent = window.SimWB ? await SimWB.slash(args) : "SIM: simulator workbench unavailable.";
  } else if (cmd === "/export") {
    switchTab("audit");
    const mode = (args[0] || "bundle").toLowerCase();
    if (!EXPORT_MODES[mode]) {
      out.textContent = `EXPORT MODE ERROR: unknown mode '${args[0]}' (use sbml | bundle | sim [python|rust|cpp20])`;
      return;
    }
    const lang = mode === "sim" && args[1] ? args[1].toLowerCase() : null;
    const [path, name] = lang ? EXPORT_MODES[lang] || [null, null] : EXPORT_MODES[mode];
    if (!path) {
      out.textContent = `EXPORT MODE ERROR: unknown simulator language '${args[1]}' (python | rust | cpp20)`;
      return;
    }
    const simLang = (path.split("lang=")[1] || "").toLowerCase();
    if (simLang && state.caps && state.caps.exports && state.caps.exports[simLang] === false) {
      out.textContent = `Standalone ${simLang} simulators need a ${simLang === "rust" ? "Rust (cargo)" : "C++20 (g++/clang++)"} toolchain on this server; none was found. The Python simulator and the in-app Workbench are unaffected.`;
      return;
    }
    const res = await downloadExport(path, name);
    out.hidden = Boolean(res && res.unbuilt);
    out.textContent = out.hidden ? "" : document.getElementById("audit-output").textContent;
  } else {
    out.textContent = `Unknown slash command: ${cmd || "(empty)"}. Try /status /audit /dossier /spec /log /pareto /probe /export /sim`;
  }
}

// ---------------------------------------------------------------------------------------- task composer
// One structured reading of the composer (units: uptake and product flux in mmol/gDW/h, mu_min in 1/h, budget in USD). Number inputs
// that are empty or not numeric read as NaN and are rejected by validateComposer, never silently replaced by a default.
const COMPOSER_FIELDS = ["directive-input", "feedstock-input", "uptake-max", "target-product", "aeration-regime", "mu-min", "prod-min", "budget-cap"];
const FALLBACK_LIMITS = { directive_max_chars: 8000, name_max_chars: 120, uptake_max: [0, 1000], mu_min: [0, 10], prod_min: [0, 1000] };
const CONTROL_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/;
const PROJECT_TAG_RE = /@project:([A-Za-z0-9_]+)/g;

function composerLimits() {
  return { ...FALLBACK_LIMITS, ...(((state.caps || {}).composer || {}).limits || {}) };
}

function readComposer() {
  const num = (id) => byId(id).valueAsNumber;
  return {
    name: byId("proj-name").value,
    chassis: byId("chassis-select").value,
    directive: byId("directive-input").value,
    aeration: byId("aeration-regime").value,
    feedstockName: byId("feedstock-input").value.trim(),
    uptake: num("uptake-max"),
    target: byId("target-product").value.trim(),
    mu: num("mu-min"),
    prodMin: num("prod-min"),
    budget: num("budget-cap"),
  };
}

function feedstockText(c) {
  return `${c.feedstockName} (${plainDecimal(c.uptake)} mmol/gDW/h)`;
}

function setFieldError(id, message) {
  const el = byId(id);
  const slot = id === "directive-input" ? byId("directive-error") : document.querySelector(`[data-error-for="${id}"]`);
  if (el) el.classList.toggle("invalid", Boolean(message));
  if (el) el.setAttribute("aria-invalid", message ? "true" : "false");
  if (slot) {
    slot.textContent = message || "";
    slot.hidden = !message;
  }
}

// Mirrors the server checks (validate_directive and the numeric ranges); a failure here sends nothing and spends nothing.
function validateComposer() {
  const c = readComposer();
  const lim = composerLimits();
  const errors = {};
  const d = c.directive.trim();
  const tagless = d.replace(PROJECT_TAG_RE, "").trim();
  if (!d) errors["directive-input"] = `A task directive is required (1 to ${lim.directive_max_chars} characters).`;
  else if (c.directive.length > lim.directive_max_chars) errors["directive-input"] = `The directive is too long (${c.directive.length} of ${lim.directive_max_chars} characters).`;
  else if (CONTROL_RE.test(c.directive)) errors["directive-input"] = "The directive contains control characters; remove them and retry.";
  else if (!tagless && !/@project:/.test(d)) errors["directive-input"] = "A task directive is required.";
  if (c.name.length > lim.name_max_chars) errors["proj-name"] = `The project name is too long (maximum ${lim.name_max_chars}).`;
  if (!c.feedstockName) errors["feedstock-input"] = "Name a feedstock (for example D-Glucose).";
  if (!c.target) errors["target-product"] = "Name a target product (for example Ethanol (CHEBI:16236)).";
  const range = (id, v, lo, hi, loOpen, label, unit) => {
    if (!Number.isFinite(v)) errors[id] = `${label} must be a number.`;
    else if (v < lo || v > hi || (loOpen && v === lo)) errors[id] = `${label} must be ${loOpen ? "greater than" : "at least"} ${fmt.formatExact(lo)} and at most ${fmt.formatExact(hi)}${unit}.`;
  };
  range("uptake-max", c.uptake, lim.uptake_max[0], lim.uptake_max[1], true, "The uptake ceiling", " mmol/gDW/h");
  const noGrowth = (((state.caps || {}).chassis_capabilities || {})[c.chassis] || {}).has_growth_model === false;
  if (!noGrowth) range("mu-min", c.mu, lim.mu_min[0], lim.mu_min[1], false, "Minimum growth", " 1/h");
  range("prod-min", c.prodMin, lim.prod_min[0], lim.prod_min[1], false, "The minimum product flux", " mmol/gDW/h");
  const ceiling = Number((state.caps || {}).max_run_usd) || Infinity;
  if (!Number.isFinite(c.budget) || c.budget <= 0) errors["budget-cap"] = "The budget cap must be a positive number of USD.";
  else if (c.budget > ceiling) errors["budget-cap"] = `The budget cap exceeds this server's ceiling of ${fmt.formatUsd(ceiling, { kind: "cap" })}.`;
  if (state.hybrid.enabled) {
    const info = hybridDomainInfo(byId("hybrid-domain-select").value);
    const raw = byId("hybrid-limit-input").value.trim();
    if (raw !== "") {
      const lv = Number(raw);
      if (!Number.isFinite(lv)) errors["hybrid-limit-input"] = "The hardware limit must be a number.";
      else if (info && info.limit_comparator === "<=" && lv <= 0) errors["hybrid-limit-input"] = "An upper hardware limit must be greater than 0.";
    }
  }
  for (const id of [...COMPOSER_FIELDS, "proj-name", "hybrid-limit-input"]) setFieldError(id, errors[id] || "");
  const first = Object.keys(errors)[0];
  if (first) byId(first).focus();
  return { ok: !first, errors, values: c };
}

function clearFieldErrors(id) {
  setFieldError(id, "");
}

function specFromForm() {
  const c = readComposer();
  const spec = {
    name: c.name,
    chassis_profile: c.chassis,
    directive: c.directive,
    aeration_regime: c.aeration,
    feedstock: feedstockText(c),
    target_product: c.target,
    mu_min: c.mu,
    prod_min: c.prodMin,
  };
  return withHybridFields(spec);
}

function readMuMin() {
  const v = byId("mu-min").valueAsNumber;
  return Number.isFinite(v) ? v : 0.2;
}

function plainDecimal(x) {
  // shortest plain-decimal text of a finite number (no exponent), at most 6 significant digits
  const t = Number(Number(x).toPrecision(6));
  const txt = String(t);
  if (!/e/i.test(txt)) return txt;
  return t.toFixed(12).replace(/0+$/, "").replace(/\.$/, "");
}

// The Simulator Workbench's "Start New Verification Run with These Bounds" and any other prefill go through ONE structured object
// ({glucose_uptake, mu_min}); the values are written into the typed inputs (never string-patched), a plan reviewed for the old
// values is discarded, and nothing is started.
const BOUNDS_LIMITS = { glucose_uptake: [0, 1000], mu_min: [0, 10] };

function reverifyName(name, maxChars) {
  const base = String(name || "Untitled Pathway").replace(/\s*\(Re-verify\)\s*$/, "").trim() || "Untitled Pathway";
  const suffix = " (Re-verify)";
  return `${base.slice(0, Math.max(1, maxChars - suffix.length))}${suffix}`;
}

// The project whose Workbench triggered the re-verification supplies the composer's name and directive (the bounds are written by the caller).
function prefillFromSourceProject() {
  const src = (state.projects || []).find((p) => p.project_id === state.activeProjectId);
  if (!src) return;
  const lim = composerLimits();
  state.applying = true;
  byId("proj-name").value = reverifyName(src.name, lim.name_max_chars || 120);
  if (typeof src.directive === "string" && src.directive.trim()) byId("directive-input").value = src.directive;
  state.applying = false;
  for (const id of ["proj-name", "directive-input"]) setFieldError(id, "");
  updateDirectiveCounter();
  updateParentPill();
}

function applyPlanBounds(bounds, source) {
  const cur = readComposer();
  const next = { feedstock_name: cur.feedstockName, glucose_uptake: Number(bounds.glucose_uptake), mu_min: Number(bounds.mu_min) };
  for (const k of ["glucose_uptake", "mu_min"]) {
    const [lo, hi] = BOUNDS_LIMITS[k];
    if (!Number.isFinite(next[k]) || next[k] < lo || next[k] > hi) return { ok: false, message: `${k} must be a finite number between ${fmt.formatExact(lo)} and ${fmt.formatExact(hi)}` };
  }
  if (next.glucose_uptake <= 0) return { ok: false, message: "glucose_uptake must be greater than 0" };
  byId("uptake-max").value = plainDecimal(next.glucose_uptake);
  const muEl = byId("mu-min");
  if (!muEl.disabled) muEl.value = plainDecimal(next.mu_min);
  muEl.dataset.touched = "1";
  for (const id of ["uptake-max", "mu-min"]) setFieldError(id, "");
  discardPlan(false); // a ledger reviewed for the old bounds no longer matches the form; the server would refuse the digest anyway
  hidePlanReview(); // ... and its review card (with the stale digest behind its Approve button) must not stay on screen
  if (source === "simulator") prefillFromSourceProject(); // R-12: a re-verification carries the source project's name and directive too
  state.planBounds = { ...next, source: source || "form" };
  return { ok: true, bounds: next };
}
window.applyPlanBounds = applyPlanBounds;

// ---------------------------------------------------------------------------------------- optional hybrid coupled modeling
function hybridDomainInfo(domain) {
  return state.hybrid.domains.find((d) => d.domain === domain) || null;
}

function hybridLimitValue() {
  const raw = byId("hybrid-limit-input").value.trim();
  if (raw === "") return null;
  const v = Number(raw);
  return Number.isFinite(v) ? v : null;
}

// Hybrid fields are added ONLY when the toggle is on, so a default (pure metabolic) request is byte-identical to before.
function withHybridFields(body, forPlan = false) {
  if (!state.hybrid.enabled) return body;
  const info = hybridDomainInfo(byId("hybrid-domain-select").value);
  // fail closed: with the toggle ON a missing / unknown domain must never degrade into a silent pure-metabolic (metered) run
  if (!info) throw Object.assign(new Error("Hybrid mode is on but no supported process domain is selected."), { code: "HYBRID_DOMAIN_REQUIRED" });
  const overrides = { ...state.hybrid.overrides };
  const lim = hybridLimitValue();
  if (lim !== null) overrides[info.limit] = lim;
  else delete overrides[info.limit];
  body.hybrid_mode = true;
  body.hybrid_domain = info.domain;
  body.hybrid_coupling_mode = info.coupling_mode;
  if (Object.keys(overrides).length) body.hybrid_overrides = overrides;
  if (!forPlan && state.hybrid.plan && state.hybrid.plan.hybrid_overrides_applied) {
    // the Flash-proposed overrides the user reviewed are exactly what the plan digest covers
    body.hybrid_overrides = { ...state.hybrid.plan.hybrid_overrides_applied, ...(lim !== null ? { [info.limit]: lim } : {}) };
  }
  return body;
}

function invalidateHybridPlan() {
  state.hybrid.plan = null;
  state.hybrid.overrides = {};
  renderHybridPortPreview(null);
  onComposerEdit("The hybrid coupling settings changed", true);
}

function renderHybridPanel() {
  const panel = byId("hybrid-panel");
  panel.hidden = !state.hybrid.enabled;
  byId("hybrid-toggle-hint").hidden = state.hybrid.enabled;
  if (!state.hybrid.enabled) return;
  const info = hybridDomainInfo(byId("hybrid-domain-select").value);
  if (!info) return;
  const preset = HYBRID_DOMAIN_PRESETS[info.domain] || { name: info.domain, objective: "" };
  byId("hybrid-mode-badge").textContent = info.coupling_mode;
  byId("hybrid-mode-badge").title = info.coupling_mode === "BIDIRECTIONAL_FEEDBACK"
    ? "Closed loop: a cyclic algebraic block is solved by Tarjan SCC tearing (Newton / Anderson)"
    : "Feed-forward: certified metabolic outputs size the hardware";
  byId("hybrid-objective-label").textContent = preset.objective;
  byId("hybrid-objective-label").title = preset.objective;
  byId("hybrid-domain-summary").textContent = info.summary;
  byId("hybrid-limit-label").textContent = `${info.limit} [${info.limit_unit}]`;
  byId("hybrid-limit-input").placeholder = `default ${fmt.formatExact(info.limit_default)}`;
  byId("hybrid-limit-hint").textContent = `Optional hardware limit (${info.limit_comparator}); leave empty for the template default ${fmt.formatExact(info.limit_default)}.`;
}

function renderHybridPortPreview(plan) {
  const box = byId("hybrid-port-preview");
  box.textContent = "";
  if (!plan || !plan.hybrid) {
    box.append("Run ", Object.assign(document.createElement("strong"), { textContent: "Plan with Flash" }), " to verify the unit bridges in exact Q");
    box.appendChild(Object.assign(document.createElement("sup"), { textContent: "7" }));
    box.append(".");
    return;
  }
  for (const b of plan.hybrid.port_bridges) {
    const row = document.createElement("div");
    row.className = "port-row";
    const ok = document.createElement("span");
    ok.className = b.proof_status === "VERIFIED_Q7" ? "port-ok" : "port-unit";
    ok.textContent = b.proof_status === "VERIFIED_Q7" ? "Q7 \u2713" : "UNVERIFIED";
    const path = document.createElement("span");
    path.textContent = `${b.source_port} \u2192 ${b.target_var}`;
    const unit = document.createElement("span");
    unit.className = "port-unit";
    unit.textContent = `[${b.source_unit}] \u2192 [${b.target_unit}]`;
    row.append(ok, path, unit);
    box.appendChild(row);
  }
  const pri = document.createElement("div");
  pri.className = "port-row";
  pri.textContent = `${plan.hybrid.engineering_priors.length} ENGINEERING_PRIOR item(s) need sign-off before the run certifies.`;
  box.appendChild(pri);
}

function applyHybridPlan(plan) {
  state.hybrid.plan = { ...plan, hybrid_overrides_applied: plan.hybrid_overrides || {} };
  state.hybrid.overrides = { ...(plan.hybrid_overrides || {}) };
  const info = hybridDomainInfo(plan.hybrid.domain);
  if (info && plan.hybrid_overrides && info.limit in plan.hybrid_overrides && hybridLimitValue() === null) {
    byId("hybrid-limit-input").value = String(plan.hybrid_overrides[info.limit]);
  }
  renderHybridPortPreview(plan);
  for (const n of plan.hybrid_override_notes || []) appendLogEntry({ stage: "PLANNER", status: "warning", message: n });
}

function initHybridPanel(caps) {
  state.hybrid.domains = (caps.hybrid && caps.hybrid.domains) || [];
  const sel = byId("hybrid-domain-select");
  sel.innerHTML = "";
  for (const d of state.hybrid.domains) {
    const o = document.createElement("option");
    o.value = d.domain;
    o.textContent = (HYBRID_DOMAIN_PRESETS[d.domain] || { name: d.domain }).name;
    sel.appendChild(o);
  }
  const toggle = byId("hybrid-mode-toggle");
  toggle.disabled = state.hybrid.domains.length === 0;
  toggle.addEventListener("change", () => {
    state.hybrid.enabled = toggle.checked;
    invalidateHybridPlan();
    renderHybridPanel();
  });
  sel.addEventListener("change", () => {
    byId("hybrid-limit-input").value = "";
    invalidateHybridPlan();
    renderHybridPanel();
  });
  byId("hybrid-limit-input").addEventListener("input", invalidateHybridPlan);
  renderHybridPanel();
}

// Everything hybrid on the project detail view; a default (pure metabolic) project shows none of it.
function renderHybridProject(proj, switched) {
  const isHybrid = Boolean(proj.hybrid_mode);
  const hy = (proj.results && proj.results.hybrid) || null;
  const tabs = byId("spec-subtabs");
  tabs.hidden = !isHybrid;
  if (switched || !isHybrid) selectSpecSubtab("metabolic");
  byId("hybrid-spec-render").innerHTML = isHybrid ? renderMarkdownWithKatex(proj.hybrid_tech_spec_md || "*Run a hybrid task, then refresh the spec.*") : "";
  renderRefutations(proj, isHybrid);
  const teal = byId("hybrid-dossier-card");
  const indigo = byId("infeasibility-card");
  const halt = byId("hybrid-halt-card");
  for (const c of [teal, indigo, halt]) {
    c.hidden = true;
    c.textContent = "";
  }
  if (!isHybrid || !hy) return;
  if (hy.status === "PASS") buildTealCard(teal, hy);
  else if (hy.status === "INFEASIBLE") buildIndigoCard(indigo, hy);
  else buildHaltCard(halt, hy);
}

function stat(label, value, hint) {
  const d = document.createElement("div");
  d.className = "hybrid-stat";
  const l = document.createElement("span");
  l.className = "micro-label";
  l.textContent = label;
  const v = document.createElement("strong");
  v.className = "mono";
  v.textContent = value;
  if (hint) d.title = hint;
  d.append(l, v);
  return d;
}

function cardHead(card, title, tag) {
  const h = document.createElement("h3");
  h.textContent = title;
  const t = document.createElement("span");
  t.className = "hybrid-tag mono";
  t.textContent = tag;
  h.appendChild(t);
  card.appendChild(h);
}

function chipSeal(text) {
  const c = document.createElement("span");
  c.className = "hash-chip mono";
  c.textContent = text;
  return c;
}

function buildTealCard(card, hy) {
  card.hidden = false;
  cardHead(card, "Hybrid coupled model certified", "HYBRID");
  const par = hy.parity || {};
  const p = document.createElement("p");
  p.textContent = `${hy.domain} \u00B7 ${hy.coupling_mode}. Exact Q7 port bridges, the Tarjan-wired process system and a Rust-vs-Python differential check are sealed in PATHWAY_DOSSIER.md.`;
  card.appendChild(p);
  const grid = document.createElement("div");
  grid.className = "hybrid-grid";
  grid.append(
    stat("Parity (0x42)", par.passed ? `${par.n_points}/${par.n_points}` : `${par.n_points || 0} FAILED`, `max relative error ${fmt.formatError(par.max_rel_err)}`),
    stat("Q7 bridges", String(hy.n_bridges ?? "\u2014")),
    stat("Cyclic SCCs", String(hy.n_cyclic_sccs ?? 0), (hy.tear_variables || []).length ? `torn at ${hy.tear_variables.join(", ")}` : "feed-forward"),
    stat("Joint Pareto", String((hy.pareto && hy.pareto.points ? hy.pareto.points.length : 0))),
  );
  card.appendChild(grid);
  const ul = document.createElement("ul");
  for (const c of (hy.design && hy.design.constraints) || []) {
    const li = document.createElement("li");
    li.textContent = `${c.constraint_id}: ${fmt.formatMetric(c.value)} ${c.comparator} ${fmt.formatMetric(c.threshold)} ${c.satisfied ? "(satisfied)" : "(VIOLATED)"}`;
    ul.appendChild(li);
  }
  card.appendChild(ul);
  const seals = document.createElement("div");
  seals.className = "pill-group";
  seals.append(chipSeal(`contract 0x40 ${String(hy.contract_seal || "").slice(0, 10)}`), chipSeal(`parity 0x42 ${String(hy.parity_seal || "").slice(0, 10)}`), chipSeal(`sim 0x45 ${String(hy.sim_result_seal || "").slice(0, 10)}`));
  card.appendChild(seals);
}

function buildIndigoCard(card, hy) {
  card.hidden = false;
  const cert = hy.certificate || {};
  cardHead(card, "Certified infeasibility", String(cert.origin || "COUPLED_INTERFACE_INFEASIBLE"));
  const p = document.createElement("p");
  p.textContent = cert.detail || "No coupled operating point exists.";
  card.appendChild(p);
  const ul = document.createElement("ul");
  (cert.mus_labels || []).forEach((lb, i) => {
    const li = document.createElement("li");
    li.textContent = `${lb}: ${(cert.mus_expressions || [])[i] || ""}`;
    ul.appendChild(li);
  });
  card.appendChild(ul);
  const note = document.createElement("p");
  note.textContent = `Method ${cert.method || "Z3_QF_NRA_MUS"}. No simulator is archived for a certified-infeasible result.`;
  card.appendChild(note);
  const seals = document.createElement("div");
  seals.className = "pill-group";
  seals.append(chipSeal(`certificate 0x44 ${String(hy.certificate_seal || "").slice(0, 10)}`), chipSeal(`contract 0x40 ${String(hy.contract_seal || "").slice(0, 10)}`));
  card.appendChild(seals);
}

function buildHaltCard(card, hy) {
  card.hidden = false;
  cardHead(card, "Hybrid result inconclusive", "FAIL CLOSED");
  const p = document.createElement("p");
  p.textContent = hy.reason || "The coupled system could not be decided; nothing is certified.";
  card.appendChild(p);
}

function renderRefutations(proj, isHybrid) {
  const box = byId("log-refutations");
  box.textContent = "";
  const list = (proj.results && proj.results.refutations) || [];
  box.hidden = !isHybrid || list.length === 0;
  if (box.hidden) return;
  for (const r of list) {
    const row = document.createElement("div");
    row.className = "ref-row";
    const badge = document.createElement("span");
    const origin = String(r.origin || "MODEL");
    badge.className = `origin-badge origin-${origin.toLowerCase()}`;
    badge.textContent = origin;
    const txt = document.createElement("span");
    txt.textContent = `cycle ${r.cycle} \u00B7 ${r.cert_type} \u00B7 ${String(r.seal || "").slice(0, 12)}`;
    row.append(badge, txt);
    box.appendChild(row);
  }
}

function selectSpecSubtab(which) {
  document.querySelectorAll(".spec-subtab").forEach((b) => b.classList.toggle("active", b.dataset.spec === which));
  byId("spec-render").hidden = which !== "metabolic";
  byId("hybrid-spec-render").hidden = which !== "hybrid";
}

// Reload mid-run: re-attach to the persisted run; the SSE endpoint replays from the start and appendLogEntry de-dups by event id.
// R-08: after a reload, reopen the project that was on screen (an AWAITING_ASSUMPTIONS / paused / certified project has no live run to
// re-attach, so without this the page came back empty and the approval card needed a manual re-selection).
async function restoreSelectedProject() {
  let id = null;
  try { id = sessionStorage.getItem(SS_SELECTED); } catch { return; }
  if (!id || state.activeProjectId) return;
  if (!state.projects.some((p) => p.project_id === id)) {
    persistSelected(null);
    return;
  }
  try {
    await selectProject(id);
  } catch {
    persistSelected(null);
  }
}

async function reattachActiveRun() {
  let runId = null;
  let projectId = null;
  try {
    runId = sessionStorage.getItem(SS_RUN);
    projectId = sessionStorage.getItem(SS_PROJECT) || null;
  } catch { return; }
  if (!runId) return;
  try {
    const st = await api(`/api/v1/runs/${runId}`);
    if (projectId) await selectProject(projectId, { keepLogs: false });
    if (st.status === "AWAITING_ASSUMPTIONS" && st.result) {
      showAwaiting({ ...st.result, run_id: runId }, projectId);
      clearPersistedRun();
      return;
    }
    if (st.status !== "RUNNING") {
      if (st.status === "RUN_FAILED" && st.result) {
        showRunError({ code: st.result.code, message: st.result.message, hint: st.result.hint, spend_note: st.result.spend_note });
        setStageProgress("none", false, "Verify");
      }
      clearPersistedRun();
      return;
    }
    if (state.activeRunId !== runId || !state.eventSource) { // selectProject may already have attached this very run: never a second stream
      clearLiveLogs();
      const t0 = Number(st.started_at);
      if (Number.isFinite(t0) && t0 > 0) state.runStartMs = Math.min(Date.now(), Math.round(t0 * 1000));
      subscribeRunEvents(runId, projectId);
    }
  } catch {
    clearPersistedRun();
  }
}

// ---------------------------------------------------------------------------------------- plan review (Plan with Flash)
// The plan is advice: it never starts a run. A run needs the user to approve the exact ledger shown, and ANY later edit of a
// composer field clears that approval (the server also refuses a digest whose parameters diverge from the reviewed plan).
function composerSnapshot() {
  const c = readComposer();
  const h = state.hybrid.enabled ? [byId("hybrid-domain-select").value, byId("hybrid-limit-input").value.trim()] : null;
  return JSON.stringify([c.chassis, c.directive.trim(), c.aeration, c.feedstockName, c.uptake, c.target, c.mu, c.prodMin, c.budget, h]);
}

function setPlanActions() {
  const pl = state.plan;
  const stale = !pl || pl.stale || !state.planDigest;
  const resp = pl && pl.resp;
  const ready = Boolean(resp) && resp.status === "PLAN_READY";
  byId("plan-approve-btn").disabled = stale || !ready;
  byId("plan-apply-btn").disabled = !ready;
  byId("plan-approve-btn").title = stale ? "Your inputs changed after planning: re-plan with Flash to approve a fresh ledger." : "";
  const pill = byId("plan-review-pill");
  if (!pl || !ready) {
    pill.textContent = "NEEDS CLARIFICATION";
    pill.className = "unsealed-pill";
  } else if (stale) {
    pill.textContent = "APPROVAL CLEARED";
    pill.className = "unsealed-pill";
  } else if ((resp.assumptions_ledger || []).length === 0) {
    pill.textContent = "NO ASSUMPTIONS";
    pill.className = "seal-pill";
  } else {
    pill.textContent = "ASSUMPTIONS PENDING";
    pill.className = "unsealed-pill";
  }
}

function markPlanStale(reason, { inFlight = false } = {}) {
  if (!state.plan || state.plan.stale) return;
  state.plan.stale = true;
  state.planDigest = null;
  state.hybrid.plan = null;
  const banner = byId("plan-stale-banner");
  banner.textContent = `${reason}${inFlight ? "" : " after planning"}, so the earlier approval was cleared. Plan with Flash again to review a fresh ledger, or click Apply Plan to Inputs to restore the planned values.`;
  banner.hidden = false;
  byId("plan-review-card").classList.add("stale");
  setPlanActions();
}

// Called on every real edit (input/change events only; programmatic writes never fire them). `force` skips the snapshot comparison.
function onComposerEdit(reason = "A composer field changed", force = false) {
  if (state.applying) return;
  if (state.planFlight && !state.plan) { // R-04: an edit while /plan is in flight is remembered, so the arriving plan is born stale
    if (force || composerSnapshot() !== state.planFlight.baseline) state.planFlight.edited = true;
    return;
  }
  if (!state.plan || state.plan.stale) return;
  if (force || composerSnapshot() !== state.plan.baseline) markPlanStale(reason);
}

function hidePlanReview() {
  byId("plan-review-card").hidden = true;
  byId("plan-review-card").classList.remove("stale");
  byId("plan-stale-banner").hidden = true;
  renderClarifications(null);
}

function discardPlan(hide = true) {
  state.plan = null;
  state.planDigest = null;
  state.hybrid.plan = null;
  if (hide) hidePlanReview();
}

const PLAN_FIELD_ROWS = [
  ["feedstock", "Feedstock"],
  ["feedstock_uptake_max", "Uptake ceiling (mmol/gDW/h)"],
  ["target_product", "Target product"],
  ["aeration_regime", "Aeration regime"],
  ["mu_min", "Minimum growth \u03BCmin (1/h)"],
  ["prod_min", "Min product flux (mmol/gDW/h)"],
];

function fmtPlanValue(v) {
  if (v == null || v === "") return "\u2014";
  return typeof v === "number" ? fmt.formatExact(v) : String(v);
}

function renderPlanReview(plan) {
  const card = byId("plan-review-card");
  card.hidden = false;
  card.classList.remove("stale");
  byId("plan-stale-banner").hidden = true;
  const tbody = byId("plan-fields").querySelector("tbody");
  tbody.textContent = "";
  const ready = plan.status === "PLAN_READY";
  byId("plan-fields-wrap").hidden = !ready;
  byId("plan-ledger-list").parentElement.hidden = !ready;
  byId("plan-notes").hidden = true;
  if (ready) {
    for (const [key, label] of PLAN_FIELD_ROWS) {
      const pv = (plan.field_provenance || {})[key];
      if (!pv) continue;
      const tr = document.createElement("tr");
      const origin = document.createElement("span");
      origin.className = `origin-tag ${pv.origin === "USER" ? "origin-user" : "origin-llm"}`;
      origin.textContent = pv.origin === "USER" ? "YOUR INPUT" : "LLM-SUGGESTED";
      const cells = [label, fmtPlanValue(pv.requested), fmtPlanValue(pv.proposed)].map((t) => {
        const td = document.createElement("td");
        td.textContent = t;
        return td;
      });
      const tdo = document.createElement("td");
      tdo.appendChild(origin);
      tr.append(...cells, tdo);
      tbody.appendChild(tr);
    }
    for (const [name, val] of Object.entries(plan.hybrid_overrides || {})) {
      const tr = document.createElement("tr");
      const llm = (plan.assumptions_ledger || []).some((a) => a.key === `hybrid_override[${name}]` && a.source_tier === "LLM_INFERRED");
      const origin = document.createElement("span");
      origin.className = `origin-tag ${llm ? "origin-llm" : "origin-user"}`;
      origin.textContent = llm ? "LLM-SUGGESTED" : "YOUR INPUT";
      const tds = [`Hardware limit ${name}`, llm ? "\u2014" : fmtPlanValue(val), fmtPlanValue(val)].map((t) => {
        const td = document.createElement("td");
        td.textContent = t;
        return td;
      });
      const tdo = document.createElement("td");
      tdo.appendChild(origin);
      tr.append(...tds, tdo);
      tbody.appendChild(tr);
    }
    const ledger = plan.assumptions_ledger || [];
    renderAssumptionItems(ledger, { list: "plan-ledger-list", groups: "plan-ledger-groups" });
    byId("plan-ledger-count").textContent = String(ledger.length);
    const hybrid = Boolean(plan.hybrid);
    byId("plan-review-title").textContent = hybrid ? "Plan Review: metabolic and engineering assumptions" : "Plan Review & Assumptions";
    byId("plan-approve-btn").textContent = ledger.length ? "Approve Assumptions & Run" : "Run Planned Task";
    const notes = [plan.planner_notes, ...(plan.kept_user_values || []).map((k) => `Kept your value \u2014 ${k}`)].filter(Boolean);
    if (notes.length) {
      byId("plan-notes").textContent = notes.join(" \u00B7 ");
      byId("plan-notes").hidden = false;
    }
  }
  setPlanActions();
  card.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

function applyPlanToInputs() {
  const pl = state.plan;
  if (!pl || !pl.resp || pl.resp.status !== "PLAN_READY") return false;
  const f = pl.resp.fields;
  state.applying = true;
  byId("aeration-regime").value = f.aeration_regime;
  byId("feedstock-input").value = f.feedstock_name;
  byId("uptake-max").value = plainDecimal(f.feedstock_uptake_max);
  byId("target-product").value = f.target_product;
  if (!byId("mu-min").disabled) byId("mu-min").value = plainDecimal(f.physiological_constraints.mu_min);
  byId("prod-min").value = plainDecimal(f.physiological_constraints.min_product_flux);
  if (pl.resp.hybrid) applyHybridPlan(pl.resp);
  for (const id of [...COMPOSER_FIELDS, "proj-name"]) setFieldError(id, "");
  state.applying = false;
  pl.stale = false;
  pl.baseline = composerSnapshot();
  state.planDigest = pl.digest;
  byId("plan-review-card").classList.remove("stale");
  byId("plan-stale-banner").hidden = true;
  setPlanActions();
  return true;
}

function renderClarifications(items, message = "") {
  const box = byId("clarification-chips");
  box.textContent = "";
  if (!items || !items.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const head = document.createElement("div");
  head.className = "micro-label";
  head.textContent = message || "Clarify";
  box.appendChild(head);
  for (const it of items) {
    const q = document.createElement("div");
    q.className = "clar-question";
    q.textContent = it.question;
    box.appendChild(q);
    const row = document.createElement("div");
    row.className = "chip-row";
    for (const o of it.options || []) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip";
      chip.dataset.field = it.field;
      chip.dataset.symbol = o.symbol;
      chip.textContent = o.label;
      chip.title = `${o.symbol} \u2014 choosing a chip refines the plan with Flash (metered); it never starts a run`;
      chip.addEventListener("click", () => {
        const feed = it.field === "feedstock";
        byId(feed ? "feedstock-input" : "target-product").value = feed ? o.label.replace(/\s*\(.*$/, "").trim() : o.label;
        row.querySelectorAll(".chip").forEach((c) => c.classList.toggle("selected", c === chip));
        planWithFlash();
      });
      row.appendChild(chip);
    }
    box.appendChild(row);
  }
}

async function planWithFlash() {
  if (state.planning) return;
  showRunError(null);
  const v = validateComposer();
  if (!v.ok) {
    appendLogEntry({ stage: "SYSTEM", status: "warning", message: `Fix the highlighted fields before planning (nothing was sent, ${fmt.formatUsd(0)} spent).` });
    return;
  }
  state.planning = true;
  byId("plan-flash-btn").disabled = true;
  discardPlan();
  setProcessingState(true, "Understand", "PLANNING \u00B7 FLASH");
  appendLogEntry({ stage: "PLANNER", status: "active", message: "Calling Flash planner (live LLM, metered)..." });
  try {
    const c = v.values;
    const body = withHybridFields({
      chassis_profile: c.chassis,
      aeration_regime: c.aeration,
      feedstock: feedstockText(c),
      target_product: c.target,
      mu_min: c.mu,
      prod_min: c.prodMin,
      directive: c.directive,
      budget_cap_usd: c.budget,
    }, true);
    const baseline = composerSnapshot();
    state.planFlight = { baseline, edited: false };
    const plan = await api("/api/v1/plan", { method: "POST", body: JSON.stringify(body) });
    // R-04: anything the user changed while Flash was planning makes this plan stale on arrival (decided BEFORE the plan writes its own fields)
    const editedInFlight = Boolean(state.planFlight && state.planFlight.edited) || composerSnapshot() !== baseline;
    state.planFlight = null;
    const staleNow = () => markPlanStale("A composer field changed while Flash was planning", { inFlight: true });
    // the planner call is metered: its settled cost belongs on the HUD at once (it is the project's spend so far)
    setTelemetry({ reset: true, spent_usd: Number(plan.planner_cost_usd) || 0, cap_usd: c.budget, reserved_usd: 0 });
    state.plan = { resp: plan, digest: plan.assumptions_digest || null, baseline, stale: false };
    if (plan.status === "NEEDS_CLARIFICATION") {
      renderPlanReview(plan);
      renderClarifications(plan.clarifications, plan.message);
      appendLogEntry({ stage: "PLANNER", status: "warning", message: `Needs clarification (planner cost ${fmt.formatUsd(plan.planner_cost_usd)}): pick a sealed species chip` });
      return;
    }
    state.planDigest = plan.assumptions_digest;
    if (plan.hybrid && !editedInFlight) applyHybridPlan(plan); // never overwrite what the user just typed; "Apply Plan to Inputs" does it on request
    byId("assumptions-card").hidden = true; // the in-run pause card is separate and only belongs to a paused run
    renderClarifications(null);
    renderPlanReview(plan);
    if (editedInFlight) staleNow();
    else state.plan.baseline = composerSnapshot(); // the hybrid plan may have filled the form: that state is what the plan covers
    appendLogEntry({ stage: "PLANNER", status: "warning", message: `Plan ready (planner cost ${fmt.formatUsd(plan.planner_cost_usd)}); ${plan.assumptions_ledger.length} assumptions awaiting your approval \u2014 no run was started` });
  } catch (e) {
    showRunError({ code: e.code || "PLAN_FAILED", message: e.message, hint: e.hint });
    appendLogEntry({ stage: "PLANNER", status: "error", message: `${e.code || "ERROR"}: ${e.message}` });
  } finally {
    state.planning = false;
    state.planFlight = null;
    byId("plan-flash-btn").disabled = false;
    setProcessingState(false);
  }
}

async function approvePlanAndRun() {
  const pl = state.plan;
  if (!pl || pl.stale || !pl.digest || !pl.resp || pl.resp.status !== "PLAN_READY") {
    showRunError({ code: "PLAN_STALE", message: "The reviewed plan no longer matches your inputs. Plan with Flash again to review a fresh ledger." });
    return;
  }
  if (!applyPlanToInputs()) return;
  await launchRun({ digest: pl.digest });
}

// ------------------------------------------------------------------------------------------- parent project context
function parentContext() {
  const mode = byId("project-action-mode").value;
  const tags = [...byId("directive-input").value.matchAll(PROJECT_TAG_RE)].map((m) => m[1]);
  const tag = tags[0] || null;
  if (mode === "Auto" && !tag) return { active: false };
  const id = tag || state.activeProjectId;
  const eff = mode === "Auto" ? "Iterate" : mode;
  return { active: true, id, mode: eff, tagged: Boolean(tag), multiple: new Set(tags).size > 1 };
}

const PRIMARY_LABELS = { Resume: "Resume Run", Iterate: "Create Revision", Ask: `Ask (read-only, ${fmt.formatUsd(0)})` };

function updateParentPill() {
  const ctx = parentContext();
  const pill = byId("parent-pill");
  pill.hidden = !ctx.active;
  const run = byId("run-verification-btn");
  const plan = byId("plan-flash-btn");
  run.textContent = ctx.active ? PRIMARY_LABELS[ctx.mode] : "Run Verification";
  plan.disabled = ctx.active || Boolean(state.planning);
  plan.title = ctx.active ? "Plan with Flash structures a new task. Click Start fresh to leave the parent project." : "";
  if (!ctx.active) return;
  const proj = (state.projects || []).find((p) => p.project_id === ctx.id);
  byId("parent-pill-mode").textContent = ctx.mode.toUpperCase();
  byId("parent-pill-id").textContent = ctx.id ? `@project:${ctx.id}` : "no project selected";
  byId("parent-pill-name").textContent = ctx.multiple ? "Only one @project tag is allowed." : proj ? proj.name : ctx.id ? "(not in your project list)" : "Select a project in the rail or type @project:<id>.";
  pill.classList.toggle("warn", !ctx.id || ctx.multiple || (ctx.id && !proj));
}

function clearParentContext() {
  const ta = byId("directive-input");
  ta.value = ta.value.replace(PROJECT_TAG_RE, "").replace(/\s{2,}/g, " ").trim();
  document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.mode === "Auto"));
  byId("project-action-mode").value = "Auto";
  updateDirectiveCounter();
  updateParentPill();
  onComposerEdit("The task directive changed");
}

async function approveAwaitingRun() {
  const aw = state.awaiting;
  if (!aw) return;
  try {
    const res = await api(`/api/v1/runs/${aw.runId}/approve`, { method: "POST", body: JSON.stringify({ assumptions_digest: aw.digest }) });
    state.awaiting = null;
    appendLogEntry({ stage: "SYSTEM", status: "completed", message: "Assumptions approved; resuming from the checkpoint" });
    subscribeRunEvents(res.run_id, aw.projectId);
  } catch (e) {
    showRunError({ code: e.code || "APPROVE_FAILED", message: e.message, hint: e.hint });
  }
}

async function stopActiveRun() {
  if (!state.activeRunId) return;
  try {
    await api(`/api/v1/runs/${state.activeRunId}/stop`, { method: "POST" });
    appendLogEntry({ stage: "SYSTEM", status: "warning", message: "Stop requested; pausing at the next checkpoint boundary" });
  } catch (e) {
    showRunError({ code: e.code || "STOP_FAILED", message: e.message, hint: e.hint });
  }
}

async function resumePausedRun() {
  const rid = state.pausedRunId;
  if (!rid) return;
  try {
    const res = await api(`/api/v1/runs/${rid}/resume`, { method: "POST" });
    document.getElementById("resume-run-btn").hidden = true;
    state.pausedRunId = null;
    subscribeRunEvents(res.run_id, state.activeProjectId);
  } catch (e) {
    showRunError({ code: e.code || "RESUME_FAILED", message: e.message, hint: e.hint });
  }
}

function showIterateWarnings(warnings) {
  const box = byId("iterate-warning");
  box.replaceChildren();
  box.hidden = !warnings.length;
  if (!warnings.length) return;
  const head = document.createElement("strong");
  head.textContent = "This revision keeps its parent's numeric bounds:";
  const ul = document.createElement("ul");
  for (const w of warnings) {
    const li = document.createElement("li");
    li.textContent = fmt.formatText(w.message);
    ul.appendChild(li);
  }
  box.append(head, ul);
}

// "@project:<id> ..." (or the Resume/Iterate/Ask switcher with an active project) is dispatched server-side.
async function runIntent(mode) {
  const text = byId("directive-input").value;
  const ctx = parentContext();
  if (!ctx.id) throw Object.assign(new Error("Select a project in the rail or type @project:<id> in the directive."), { code: "NO_PARENT_PROJECT" });
  if (ctx.multiple) throw Object.assign(new Error("Only one @project:<id> tag may be used per request."), { code: "BAD_REQUEST" });
  const tagged = ctx.tagged ? text : `@project:${ctx.id} ${text}`;
  const res = await api("/api/v1/intents", { method: "POST", body: JSON.stringify({ mode: mode.toLowerCase(), directive: tagged }) });
  const out = byId("slash-output");
  out.hidden = false;
  if (res.mode === "ask") {
    out.textContent = fmt.formatJson(res.answer);
    appendLogEntry({ stage: "ASK", status: "completed", message: `Read-only answer for @project:${res.project_id} (${fmt.formatUsd(0)}, no run started)` });
  } else if (res.mode === "iterate") {
    appendLogEntry({ stage: "ITERATE", status: "completed", message: `Created linked revision ${res.project.project_id} of @project:${res.parent_project_id} (${res.inherited_refutations} refutations inherited)` });
    await refreshProjects();
    await selectProject(res.project.project_id);
    showIterateWarnings(res.warnings || []); // R-11: after the selection, which clears the previous project's notices
  } else if (res.run_id) {
    byId("resume-run-btn").hidden = true;
    subscribeRunEvents(res.run_id, state.activeProjectId);
  }
}

// The directive is the only field an @project intent needs: validate just that (a resume or iterate may leave it empty).
function validateIntentDirective() {
  const text = byId("directive-input").value;
  const lim = composerLimits();
  let err = "";
  if (text.length > lim.directive_max_chars) err = `The directive is too long (${text.length} of ${lim.directive_max_chars} characters).`;
  else if (CONTROL_RE.test(text)) err = "The directive contains control characters; remove them and retry.";
  setFieldError("directive-input", err);
  if (err) byId("directive-input").focus();
  return !err;
}

// Run Verification: uses ONLY the values currently in the form. No value is inferred for you, and no plan digest is ever attached here.
async function runVerification() {
  const ctx = parentContext();
  if (ctx.active) {
    showRunError(null);
    if (!validateIntentDirective()) return;
    clearLiveLogs();
    try {
      await runIntent(ctx.mode);
    } catch (e) {
      showRunError({ code: e.code || "REQUEST_FAILED", message: e.message, hint: e.hint });
    }
    return;
  }
  if (state.plan) appendLogEntry({ stage: "SYSTEM", status: "warning", message: "Plan discarded: running with exactly the values in the form." });
  discardPlan();
  await launchRun({});
}

async function launchRun({ digest = null } = {}) {
  const v = validateComposer();
  if (!v.ok) {
    showRunError({ code: "INVALID_INPUT", message: Object.values(v.errors)[0], hint: "Nothing was sent and nothing was spent." });
    return;
  }
  const cap = v.values.budget;
  clearLiveLogs();
  showRunError(null);
  setStageProgress("none", false);
  setProcessingState(true, "Understand", "STARTING \u00B7 PREFLIGHT");
  revealLiveLog();
  appendLogEntry({ stage: "Understand", status: "active", message: "Submitting project and run request\u2026" });
  try {
    const spec = specFromForm();
    if (digest) spec.assumptions_digest = digest;
    const proj = await api("/api/v1/projects", { method: "POST", body: JSON.stringify(spec) });
    state.activeProjectId = proj.project_id;
    persistSelected(proj.project_id);
    // the server-held digest of the /plan ledger the user explicitly approved (the server enforces it; the UI never self-approves)
    const runBody = { project_id: proj.project_id, budget_cap_usd: cap, assumptions_approved: Boolean(digest) };
    if (digest) runBody.assumptions_digest = digest;
    const run = await api("/api/v1/runs", { method: "POST", body: JSON.stringify(runBody) });
    discardPlan();
    setTelemetry({ reset: true, cycle: 0, spent_usd: 0, reserved_usd: 0, cap_usd: cap, mode: "EXPLORE" });
    await refreshProjects();
    subscribeRunEvents(run.run_id, proj.project_id);
  } catch (e) {
    setProcessingState(false);
    setStageProgress("none", false);
    syncBuildIndicator();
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
      const err = new Error(d.detail || d.error || `HTTP ${res.status}`);
      err.code = d.error;
      throw err;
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
    const el = document.getElementById("audit-output");
    if (e.code === "SIM_TARGET_NOT_BUILT") {
      const lang = (/lang=(\w+)/.exec(path) || [])[1] || "";
      el.textContent = `The ${lang} simulator is unbuilt. Compile it in Export & Build, then download the sealed zip.`;
      appendLogEntry({ stage: "SIM", status: "warning", message: `${lang} download needs a build first: compile it in Export & Build or with /sim compile ${lang}` });
      if (window.SimWB) {
        switchTab("pareto");
        SimWB.setMode("export");
      }
      return { unbuilt: true };
    }
    el.textContent = `EXPORT FAILED: ${e.message}`;
  }
  return null;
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
  initHybridPanel(state.caps || {});
  document.querySelectorAll(".spec-subtab").forEach((b) => b.addEventListener("click", () => selectSpecSubtab(b.dataset.spec)));
  window.setInterval(() => {
    if (!state.liveReady) recheckReadiness();
  }, 10000);
  window.addEventListener("focus", () => {
    if (!state.liveReady) recheckReadiness();
  });
  await refreshProjects();
  updateDirectiveCounter();
  updateParentPill();
  await reattachActiveRun();
  await restoreSelectedProject();

  document.getElementById("sidebar-toggle").addEventListener("click", toggleRail);
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") {
      e.preventDefault();
      toggleRail();
    }
  });

  byId("directive-input").addEventListener("input", () => {
    updateDirectiveCounter();
    clearFieldErrors("directive-input");
    updateParentPill();
    onComposerEdit("The task directive changed");
  });
  byId("mu-min").addEventListener("input", (e) => { e.target.dataset.touched = "1"; });
  for (const id of COMPOSER_FIELDS.filter((x) => x !== "directive-input")) {
    const el = byId(id);
    const evt = el.tagName === "SELECT" ? "change" : "input";
    el.addEventListener(evt, () => {
      clearFieldErrors(id);
      onComposerEdit("A composer field changed");
    });
  }
  byId("proj-name").addEventListener("input", () => clearFieldErrors("proj-name"));
  byId("parent-pill-clear").addEventListener("click", clearParentContext);

  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.getElementById("project-action-mode").value = btn.dataset.mode;
      updateParentPill();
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

  byId("plan-flash-btn").addEventListener("click", planWithFlash);
  byId("run-verification-btn").addEventListener("click", runVerification);
  byId("plan-apply-btn").addEventListener("click", () => {
    if (applyPlanToInputs()) appendLogEntry({ stage: "PLANNER", status: "completed", message: "Plan applied to the composer inputs; review them, then approve or edit." });
  });
  byId("plan-approve-btn").addEventListener("click", approvePlanAndRun);
  byId("plan-cancel-btn").addEventListener("click", () => {
    discardPlan();
    appendLogEntry({ stage: "PLANNER", status: "completed", message: "Plan cancelled; your inputs are unchanged." });
  });
  // the in-run pause card ONLY resumes a paused run with its own digest; it can never create or launch a project
  byId("approve-run-btn").addEventListener("click", async () => {
    if (!state.awaiting) return;
    byId("assumptions-card").hidden = true;
    await approveAwaitingRun();
  });
  document.getElementById("stop-run-btn").addEventListener("click", stopActiveRun);
  document.getElementById("resume-run-btn").addEventListener("click", resumePausedRun);

  document.getElementById("gen-spec-btn").addEventListener("click", async () => {
    if (!state.activeProjectId) return;
    try {
      const res = await api(`/api/v1/projects/${state.activeProjectId}/spec`, { method: "POST" });
      document.getElementById("spec-render").innerHTML = renderMarkdownWithKatex(res.content);
      if (res.hybrid_tech_spec) byId("hybrid-spec-render").innerHTML = renderMarkdownWithKatex(res.hybrid_tech_spec.content);
    } catch (e) {
      document.getElementById("spec-render").textContent = `SPEC UNAVAILABLE: ${e.message}`;
    }
  });

  document.getElementById("run-probe-btn").addEventListener("click", () => (window.SimWB && SimWB.isCertified() ? SimWB.runProbeMode() : runProbe(null)));
  document.getElementById("run-audit-btn").addEventListener("click", runAudit);
  document.getElementById("slash-run-btn").addEventListener("click", () => {
    handleSlashCommand(document.getElementById("slash-input").value);
  });
  document.getElementById("slash-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") handleSlashCommand(e.target.value);
  });

  document.getElementById("export-sbml-btn").addEventListener("click", () => downloadExport("export/sbml", "model.sbml.xml"));
  document.getElementById("export-bundle-btn").addEventListener("click", () => downloadExport("export/bundle", "bundle.zip"));
  for (const [id, lang] of [["export-sim-py-btn", "python"], ["export-sim-rs-btn", "rust"], ["export-sim-cpp-btn", "cpp20"]]) {
    document.getElementById(id).addEventListener("click", () => handleSlashCommand(`/export sim ${lang}`));
  }
});
