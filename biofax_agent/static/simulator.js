"use strict";
/* Simulator Workbench for biofax.sim_archive.v1: zero-token, zero-bundler, strict-CSP.
   All plots are local DOM/SVG built from sealed-model responses; no external requests, no inline handlers. */

const SimWB = (() => {
  const sim = {
    projectId: null,
    info: null,
    mode: "probe",
    explored: null, // bounds that triggered the guardrail: { glucose_uptake, mu_min }
    streams: new Map(),
  };
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const num = (v, d = 4) => {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "\u2014";
    const x = Number(v);
    if (x === 0) return "0";
    const a = Math.abs(x);
    return a >= 1e4 || a < 1e-3 ? x.toExponential(2) : Number(x.toPrecision(d)).toString();
  };
  const C = { teal: "#2DD4BF", amber: "#F59E0B", indigo: "#818CF8", rose: "#FB7185", ice: "#E2ECF5", mute: "#94A3B8", grid: "rgba(148,163,184,0.14)", axis: "rgba(148,163,184,0.35)" };
  const TARGETS = [["python", "Python"], ["rust", "Rust"], ["cpp20", "C++20"]];

  // ------------------------------------------------------------------------------------ plumbing
  function certified() {
    return sim.info && sim.info.ready === true;
  }

  function lock() {
    return (sim.info && sim.info.lock) || { uptake_max: 10, mu_min: 0.2 };
  }

  async function call(fn, args) {
    const res = await api(`/api/v1/projects/${sim.projectId}/simulator/run`, { method: "POST", body: JSON.stringify({ function: fn, args }) });
    return res;
  }

  function logSim(status, message) {
    if (typeof appendLogEntry === "function") appendLogEntry({ stage: "SIM", status, message });
  }

  function setMode(mode) {
    sim.mode = mode;
    document.querySelectorAll(".sim-mode-btn").forEach((b) => b.classList.toggle("active", b.dataset.simMode === mode));
    document.querySelectorAll(".sim-mode").forEach((p) => p.classList.toggle("active", p.id === `sim-mode-${mode}`));
    hideGuardrail();
    if (mode === "export") renderTargets();
  }

  function fnEnabled(name) {
    const f = ((sim.info && sim.info.functions) || []).find((x) => x.name === name);
    return !f || f.enabled;
  }

  // -------------------------------------------------------------------------- locked / non-certified state
  function showLocked(info, proj) {
    const status = String((proj && proj.status) || "");
    const box = $("sim-locked");
    const pill = $("sim-locked-pill");
    const title = $("sim-locked-title");
    const detail = $("sim-locked-detail");
    let kind = "amber";
    let pillText = "NO SIMULATOR";
    let head = "No verified simulator for this project";
    let body = (info && info.detail) || "Only certified feasible runs that pass the offline BLAKE3 audit are archived as simulators.";
    if (status.includes("INFEASIBILITY")) {
      kind = "indigo";
      pillText = "DEFINITIVE_INFEASIBILITY_CERTIFIED";
      head = "Nothing to simulate: infeasibility is machine-certified";
      body = "This project ends in an exact Farkas proof that no network in the sealed superset satisfies the locked requirements, so there is no feasible model to archive. Revise the INIT_LOCK requirements and start a new run.";
    } else if (info && ["AUDIT_FAILED", "ARCHIVE_TAMPERED", "ARCHIVE_STALE"].includes(info.code)) {
      kind = "rose";
      pillText = "TAMPER / AUDIT FAILED";
      head = "Simulator refused: the sealed workspace failed verification";
      body = `${info.detail}`;
    } else if (!proj || !proj.status) {
      head = "Select a certified project";
    } else if (status === "DRAFT" || status === "PENDING") {
      pillText = "UNVERIFIED DRAFT";
      head = "No verified run yet";
      body = "This project has not completed a verification run, so no model is sealed and no simulator exists. Run the pathway to a CERTIFIED_FEASIBLE verdict first.";
    } else if (status.includes("INCONCLUSIVE") || status.includes("FRONTIER") || status.includes("FALSIF") || status.includes("REFUSED") || status.includes("FAILED") || status.includes("PAUSED") || status.includes("AWAITING")) {
      pillText = "NOT CERTIFIED";
      head = "Not certified, so no simulator was archived";
      body = `Verdict ${status} carries no sealed feasible BioIR. ${body}`;
    }
    box.className = `sim-locked sim-locked-${kind}`;
    pill.textContent = pillText;
    title.textContent = head;
    detail.textContent = body;
    box.hidden = false;
    $("sim-wb").hidden = true;
  }

  // ------------------------------------------------------------------------------------ load / header
  async function load(projectId, proj) {
    sim.projectId = projectId;
    hideGuardrail();
    let info = null;
    try {
      info = await api(`/api/v1/projects/${projectId}/simulator`);
    } catch (e) {
      info = { ready: false, code: e.code || "ERROR", detail: e.message };
    }
    sim.info = info;
    if (!info || info.ready !== true) {
      showLocked(info, proj);
      return info;
    }
    $("sim-locked").hidden = true;
    $("sim-wb").hidden = false;
    $("sim-seal-chip").textContent = `manifest blake3:${String(info.manifest_seal).slice(0, 12)}`;
    const L = info.lock || {};
    $("sim-domain-chip").textContent = `certified: uptake \u2264 ${num(L.uptake_max)} \u00B7 \u03BCmin \u2265 ${num(L.mu_min)}`;
    const nat = info.native_runtime || {};
    $("sim-native-chip").textContent = nat.available ? `cross-check: ${nat.version}` : "cross-check: native runtime unavailable";
    resetInputs();
    renderScopeBanner(info);
    populateOverrides(info.reactions || []);
    const tb = $("sim-traj-btn");
    const trajOn = fnEnabled("trajectory");
    tb.classList.toggle("disabled", !trajOn);
    tb.setAttribute("aria-disabled", String(!trajOn));
    const tf = ((info.functions || []).find((f) => f.name === "trajectory") || {});
    tb.title = trajOn ? "Live MPRK22(1.0) positivity-preserving timecourse (ODE_PDE archetype active)" : (tf.reason || "Trajectory requires the ODE_PDE archetype.");
    const live = $("traj-live");
    live.hidden = !trajOn;
    const dis = $("traj-disabled");
    dis.hidden = trajOn;
    dis.textContent = trajOn ? "" : (tf.reason || "Trajectory requires the ODE_PDE archetype, which is not active for this certified model.");
    $("traj-run").disabled = !trajOn;
    if (sim.mode === "traj" && !trajOn) {
      // stay on a mode the model supports
    }
    renderTargets();
    return info;
  }

  // SIM-09 / SIM-11: say what the sealed answer does NOT cover (no growth model, LP-only evaluation of MILP / chemistry archetypes)
  function renderScopeBanner(info) {
    const notes = [];
    if (info && info.scope_caveat) notes.push(["LP-ONLY", info.scope_caveat]);
    if (info && info.growth_note) notes.push(["NO GROWTH MODEL", info.growth_note]);
    const box = $("sim-scope-banner");
    box.hidden = notes.length === 0;
    $("sim-scope-pill").textContent = notes.map((n) => n[0]).join(" \u00B7 ");
    $("sim-scope-text").innerHTML = notes.map((n) => `<p>${esc(n[1])}</p>`).join("");
    if (info && info.scope_qualifier) box.title = info.scope_qualifier;
  }

  function resetInputs() {
    const L = lock();
    const u = Number(L.uptake_max);
    const mu = Number(L.mu_min);
    $("probe-glc").value = String(u);
    $("probe-mu").value = String(mu);
    $("probe-ov-rxn").value = "";
    $("probe-ov-lo").value = "";
    $("probe-ov-hi").value = "";
    $("sw1-axis").value = "glucose_uptake";
    $("sw1-start").value = "0";
    $("sw1-stop").value = String(Number((u * 1.4).toPrecision(4)));
    $("sw1-steps").value = "15";
    $("sw2-xaxis").value = "glucose_uptake";
    $("sw2-xstart").value = "0";
    $("sw2-xstop").value = String(Number((u * 1.4).toPrecision(4)));
    $("sw2-xsteps").value = "8";
    $("sw2-yaxis").value = "mu_min";
    $("sw2-ystart").value = "0";
    $("sw2-ystop").value = String(Number((Math.max(mu * 2, 0.4)).toPrecision(3)));
    $("sw2-ysteps").value = "6";
    $("sens-glc").value = String(u);
    $("sens-mu").value = String(mu);
  }

  function populateOverrides(reactions) {
    const sel = $("probe-ov-rxn");
    sel.innerHTML = '<option value="">none</option>' + reactions.map((r) => `<option value="${esc(r)}">${esc(r)}</option>`).join("");
  }

  // ------------------------------------------------------------------------------------ guardrail
  function showGuardrail(resp, explored) {
    if (!resp || resp.domain_status !== "OUT_OF_CERTIFIED_DOMAIN") {
      hideGuardrail();
      return;
    }
    sim.explored = explored || null;
    const v = (resp.domain_check && resp.domain_check.violations) || [];
    $("sim-guardrail-list").innerHTML = v.map((x) => `<li>${esc(x)}</li>`).join("") || "<li>outside the certified domain</li>";
    $("sim-guardrail").hidden = false;
  }

  function hideGuardrail() {
    $("sim-guardrail").hidden = true;
    $("sim-guardrail-list").innerHTML = "";
  }

  async function resetToCertified() {
    resetInputs();
    // certified-only sweep ranges, so the re-run stays inside the sealed region
    const L = lock();
    $("sw1-stop").value = String(Number(L.uptake_max));
    $("sw2-xstop").value = String(Number(L.uptake_max));
    $("sw2-ystart").value = String(Number(L.mu_min));
    hideGuardrail();
    sim.explored = null;
    logSim("completed", `Reset to certified bounds (uptake \u2264 ${num(L.uptake_max)}, \u03BCmin \u2265 ${num(L.mu_min)}); zero tokens.`);
    await runCurrent();
  }

  function startNewRunWithBounds() {
    const L = lock();
    const ex = sim.explored || { glucose_uptake: Number($("probe-glc").value), mu_min: Number($("probe-mu").value) };
    const glc = Number.isFinite(ex.glucose_uptake) ? ex.glucose_uptake : Number(L.uptake_max);
    const mu = Number.isFinite(ex.mu_min) ? ex.mu_min : Number(L.mu_min);
    const feed = $("feedstock-input");
    const name = (feed.value.replace(/\(.*$/, "").trim()) || "D-Glucose";
    feed.value = `${name} (${num(glc, 6)} mmol/gDW/h)`;
    const muEl = $("mu-min");
    muEl.value = String(Number(mu.toPrecision(6)));
    muEl.dataset.touched = "1";
    logSim("warning", `Plan form prefilled with explored bounds (uptake ${num(glc)}, \u03BCmin ${num(mu)}); review it and click Plan with Flash \u2014 nothing was started.`);
    const card = document.querySelector(".plan-card");
    if (card) card.scrollIntoView({ block: "start", behavior: "smooth" });
    feed.focus();
  }

  // ------------------------------------------------------------------------------------ svg helpers
  const W = 620;
  const H = 290;
  const M = { l: 58, r: 18, t: 18, b: 44 };
  const px = (v, lo, hi) => M.l + ((v - lo) / (hi - lo || 1)) * (W - M.l - M.r);
  const py = (v, lo, hi) => H - M.b - ((v - lo) / (hi - lo || 1)) * (H - M.t - M.b);

  function axes(xlo, xhi, ylo, yhi, xlabel, ylabel) {
    let g = "";
    for (let i = 0; i <= 4; i += 1) {
      const fx = xlo + ((xhi - xlo) * i) / 4;
      const fy = ylo + ((yhi - ylo) * i) / 4;
      g += `<line x1="${px(fx, xlo, xhi).toFixed(1)}" y1="${M.t}" x2="${px(fx, xlo, xhi).toFixed(1)}" y2="${H - M.b}" stroke="${C.grid}" />`;
      g += `<line x1="${M.l}" y1="${py(fy, ylo, yhi).toFixed(1)}" x2="${W - M.r}" y2="${py(fy, ylo, yhi).toFixed(1)}" stroke="${C.grid}" />`;
      g += `<text class="tick" x="${px(fx, xlo, xhi).toFixed(1)}" y="${H - M.b + 15}" text-anchor="middle" fill="${C.mute}" font-size="10.5" font-family="monospace">${num(fx, 3)}</text>`;
      g += `<text class="tick" x="${M.l - 7}" y="${(py(fy, ylo, yhi) + 3.5).toFixed(1)}" text-anchor="end" fill="${C.mute}" font-size="10.5" font-family="monospace">${num(fy, 3)}</text>`;
    }
    g += `<line x1="${M.l}" y1="${H - M.b}" x2="${W - M.r}" y2="${H - M.b}" stroke="${C.axis}" /><line x1="${M.l}" y1="${M.t}" x2="${M.l}" y2="${H - M.b}" stroke="${C.axis}" />`;
    g += `<text x="${(M.l + W - M.r) / 2}" y="${H - 6}" text-anchor="middle" fill="${C.mute}" font-size="11.5" font-family="monospace">${esc(xlabel)}</text>`;
    g += `<text x="14" y="${(M.t + H - M.b) / 2}" text-anchor="middle" fill="${C.mute}" font-size="11.5" font-family="monospace" transform="rotate(-90 14 ${(M.t + H - M.b) / 2})">${esc(ylabel)}</text>`;
    return g;
  }

  // ------------------------------------------------------------------------------------ readouts
  function readout(items) {
    return items.map(([k, v, cls]) => `<div class="readout ${cls || ""}"><span class="micro-label">${esc(k)}</span><strong class="mono">${esc(v)}</strong></div>`).join("");
  }

  function domainChip(resp) {
    const ood = resp.domain_status === "OUT_OF_CERTIFIED_DOMAIN";
    return `<span class="domain-state ${ood ? "ood" : "ok"} mono">${ood ? "OUT_OF_CERTIFIED_DOMAIN" : "IN_CERTIFIED_DOMAIN"}</span>`;
  }

  // ------------------------------------------------------------------------------------ point probe
  async function runProbeMode() {
    const body = { glucose_uptake: parseFloat($("probe-glc").value), mu_min: parseFloat($("probe-mu").value) };
    if (!Number.isFinite(body.glucose_uptake) || !Number.isFinite(body.mu_min)) {
      $("probe-output").textContent = "PROBE FAILED: parameters must be finite numbers.";
      return { ok: false, message: "Parameters must be finite numbers" };
    }
    const rxn = $("probe-ov-rxn").value;
    if (rxn) {
      const lo = parseFloat($("probe-ov-lo").value);
      const hi = parseFloat($("probe-ov-hi").value);
      if (!Number.isFinite(lo) || !Number.isFinite(hi)) {
        $("probe-output").textContent = "PROBE FAILED: a bound override needs finite lb and ub.";
        return { ok: false, message: "Bound override needs finite lb and ub" };
      }
      body.bound_overrides = { [rxn]: [lo, hi] };
    }
    const out = $("probe-output");
    setProcessingState(true, "Simulate", "PROBING \u00B7 ZERO-TOKEN");
    try {
      const resp = await call("probe", body);
      const r = resp.result;
      const np = resp.native_parity || {};
      out.textContent = JSON.stringify(resp, null, 2);
      const feasible = r.fba_status === "OPTIMAL" && r.v_prod_max !== null;
      const ood = resp.domain_status === "OUT_OF_CERTIFIED_DOMAIN";
      $("probe-readout").innerHTML = domainChip(resp) + readout([
        ["v_prod_max", feasible ? num(r.v_prod_max, 6) : r.fba_status, feasible ? (ood ? "amber" : "teal") : "rose"],
        ["exact residual", r.residual === null || r.residual === undefined ? "\u2014" : num(r.residual, 3)],
        ["MDF (kJ/mol)", r.mdf_kj_mol === null || r.mdf_kj_mol === undefined ? (r.mdf_status || "\u2014") : num(r.mdf_kj_mol, 5)],
        ["parity \u0394 (HiGHS vs Rust)", np.available ? num(np.max_abs_err, 3) : "n/a"],
      ]);
      state.probePoint = feasible ? { mu: r.mu_min, v_prod: r.v_prod_max } : { mu: r.mu_min, v_prod: null, infeasible: true };
      renderParetoChart(state.paretoPoints);
      showGuardrail(resp, { glucose_uptake: body.glucose_uptake, mu_min: body.mu_min });
      const summary = feasible ? `v_prod_max=${num(r.v_prod_max, 6)}, MDF=${num(r.mdf_kj_mol, 5)} kJ/mol, ${resp.domain_status}` : `INFEASIBLE at glucose_uptake=${body.glucose_uptake}, mu_min=${body.mu_min}`;
      logSim(ood ? "warning" : feasible ? "completed" : "warning", `Point probe on sealed model ${String(resp.model_seal).slice(0, 12)}: ${summary}`);
      return { ok: true, message: summary };
    } catch (e) {
      out.textContent = `PROBE FAILED: ${e.message}${e.hint ? `\n${e.hint}` : ""}`;
      return { ok: false, message: e.message };
    } finally {
      setProcessingState(false);
    }
  }

  // ------------------------------------------------------------------------------------ 1D sweep
  function plot1d(resp) {
    const r = resp.result;
    const pts = r.points;
    const xs = pts.map((p) => p.x);
    const xlo = Math.min(...xs);
    const xhi = Math.max(...xs);
    const vs = pts.filter((p) => p.v_prod_max !== null).map((p) => p.v_prod_max);
    const yhi = Math.max(1e-9, ...vs) * 1.12;
    const bnd = r.certified_boundary;
    let g = axes(xlo, xhi, 0, yhi, r.axis, "v_prod_max (mmol/gDW/h)");
    if (bnd !== null && bnd !== undefined && bnd >= xlo && bnd <= xhi) {
      const bx = px(bnd, xlo, xhi);
      const x0 = r.boundary_kind === "upper" ? bx : M.l;
      const x1 = r.boundary_kind === "upper" ? W - M.r : bx;
      g += `<rect class="ood-region" x="${x0.toFixed(1)}" y="${M.t}" width="${(x1 - x0).toFixed(1)}" height="${H - M.t - M.b}" fill="rgba(245,158,11,0.10)" />`;
      g += `<line class="cert-boundary" x1="${bx.toFixed(1)}" y1="${M.t}" x2="${bx.toFixed(1)}" y2="${H - M.b}" stroke="${C.amber}" stroke-width="1.6" stroke-dasharray="6,4" />`;
      g += `<text x="${(bx + (r.boundary_kind === "upper" ? -6 : 6)).toFixed(1)}" y="${M.t + 12}" text-anchor="${r.boundary_kind === "upper" ? "end" : "start"}" fill="${C.amber}" font-size="10.5" font-family="monospace">INIT_LOCK ${num(bnd)} \u00B7 certified side</text>`;
    }
    for (let i = 1; i < pts.length; i += 1) {
      const a = pts[i - 1];
      const b = pts[i];
      if (a.v_prod_max === null || b.v_prod_max === null) continue;
      const col = a.domain_status === "OUT_OF_CERTIFIED_DOMAIN" || b.domain_status === "OUT_OF_CERTIFIED_DOMAIN" ? C.amber : C.teal;
      g += `<line class="curve" x1="${px(a.x, xlo, xhi).toFixed(1)}" y1="${py(a.v_prod_max, 0, yhi).toFixed(1)}" x2="${px(b.x, xlo, xhi).toFixed(1)}" y2="${py(b.v_prod_max, 0, yhi).toFixed(1)}" stroke="${col}" stroke-width="2.2" />`;
    }
    for (const p of pts) {
      const ood = p.domain_status === "OUT_OF_CERTIFIED_DOMAIN";
      const cx = px(p.x, xlo, xhi).toFixed(1);
      if (p.v_prod_max === null) {
        const cy = (H - M.b - 7).toFixed(1);
        g += `<g class="pt-infeasible"><path d="M ${(cx - 4).toString()} ${(cy - 4).toString()} l 8 8 M ${(cx - 4).toString()} ${(Number(cy) + 4).toString()} l 8 -8" stroke="${C.rose}" stroke-width="1.8" /><title>x=${num(p.x)}: ${esc(p.fba_status)}${ood ? " \u00B7 out of certified domain" : ""}</title></g>`;
      } else {
        g += `<circle class="pt" cx="${cx}" cy="${py(p.v_prod_max, 0, yhi).toFixed(1)}" r="4" fill="${ood ? C.amber : C.teal}" stroke="#070B12" stroke-width="1.4"><title>x=${num(p.x)}, v_prod_max=${num(p.v_prod_max, 5)}${ood ? " \u00B7 OUT_OF_CERTIFIED_DOMAIN" : ""}</title></circle>`;
      }
    }
    return `<svg class="sim-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="1D sweep of maximum product flux">${g}</svg>`;
  }

  function tableRows(pts, cols) {
    const head = cols.map((c) => `<th>${esc(c[0])}</th>`).join("");
    const body = pts.map((p) => `<tr class="${p.domain_status === "OUT_OF_CERTIFIED_DOMAIN" ? "ood-row" : ""}">${cols.map((c) => `<td>${esc(c[1](p))}</td>`).join("")}</tr>`).join("");
    return `<table class="sim-table mono"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
  }

  async function runSweep1d(override) {
    const a = override || { axis: $("sw1-axis").value, start: parseFloat($("sw1-start").value), stop: parseFloat($("sw1-stop").value), steps: parseInt($("sw1-steps").value, 10) };
    if (override) {
      $("sw1-axis").value = a.axis;
      $("sw1-start").value = String(a.start);
      $("sw1-stop").value = String(a.stop);
      $("sw1-steps").value = String(a.steps);
    }
    const box = $("sw1-result");
    if (![a.start, a.stop, a.steps].every(Number.isFinite)) {
      box.innerHTML = '<div class="sim-error">1D sweep needs numeric start, stop and steps.</div>';
      return { ok: false, message: "invalid sweep arguments" };
    }
    setProcessingState(true, "Simulate", "SWEEPING \u00B7 ZERO-TOKEN");
    try {
      const resp = await call("sweep_1d", a);
      const r = resp.result;
      const np = resp.native_parity || {};
      const nOod = r.points.filter((p) => p.domain_status === "OUT_OF_CERTIFIED_DOMAIN").length;
      const nInf = r.points.filter((p) => p.fba_status !== "OPTIMAL").length;
      box.innerHTML = `<div class="sim-meta">${domainChip(resp)}<span class="mono">${r.points.length} points \u00B7 ${nOod} out-of-domain \u00B7 ${nInf} infeasible \u00B7 parity \u0394 ${np.available ? num(np.max_abs_err, 3) : "n/a"}</span></div>${plot1d(resp)}
        <details class="sim-details"><summary>Tabular values</summary>${tableRows(r.points, [[r.axis, (p) => num(p.x, 5)], ["status", (p) => p.fba_status], ["v_prod_max", (p) => num(p.v_prod_max, 6)], ["domain", (p) => p.domain_status]])}</details>`;
      const ood = resp.domain_status === "OUT_OF_CERTIFIED_DOMAIN";
      let far = null;
      for (const p of r.points) {
        if (p.domain_status === "OUT_OF_CERTIFIED_DOMAIN") {
          if (far === null || (r.boundary_kind === "upper" ? p.x > far : p.x < far)) far = p.x;
        }
      }
      const ex = { glucose_uptake: Number(lock().uptake_max), mu_min: Number(lock().mu_min) };
      if (far !== null) ex[r.axis] = far;
      showGuardrail(resp, ex);
      const msg = `1D sweep ${r.axis} ${num(a.start)}\u2192${num(a.stop)} (${a.steps} pts): ${nOod} out-of-domain, ${nInf} infeasible`;
      logSim(ood ? "warning" : "completed", msg);
      return { ok: true, message: msg };
    } catch (e) {
      box.innerHTML = `<div class="sim-error">SWEEP FAILED: ${esc(e.message)}</div>`;
      return { ok: false, message: e.message };
    } finally {
      setProcessingState(false);
    }
  }

  // ------------------------------------------------------------------------------------ 2D sweep
  function heat2d(resp) {
    const r = resp.result;
    const nx = r.xs.length;
    const ny = r.ys.length;
    const vmax = Math.max(1e-9, ...r.cells.filter((c) => c.v_prod_max !== null).map((c) => c.v_prod_max));
    const left = 62;
    const top = 16;
    const gw = W - left - 20;
    const gh = H - top - 48;
    const cw = gw / nx;
    const ch = gh / ny;
    let g = '<defs><pattern id="hatch" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="7" height="7" fill="#0D1524" /><line x1="0" y1="0" x2="0" y2="7" stroke="#334155" stroke-width="2.2" /></pattern></defs>';
    const cx = (i) => left + i * cw;
    const cy = (j) => top + (ny - 1 - j) * ch;
    r.cells.forEach((c) => {
      const i = r.xs.findIndex((x) => Math.abs(x - c.x) < 1e-12);
      const j = r.ys.findIndex((y) => Math.abs(y - c.y) < 1e-12);
      const ood = c.domain_status === "OUT_OF_CERTIFIED_DOMAIN";
      const feasible = c.v_prod_max !== null;
      const fill = feasible ? `rgba(45,212,191,${(0.14 + 0.82 * (c.v_prod_max / vmax)).toFixed(3)})` : "url(#hatch)";
      const stroke = ood ? `stroke="${C.amber}" stroke-width="1.6"` : 'stroke="#070B12" stroke-width="0.8"';
      g += `<rect class="cell ${feasible ? "feasible" : "infeasible"} ${ood ? "ood" : ""}" x="${cx(i).toFixed(1)}" y="${cy(j).toFixed(1)}" width="${(cw - 0.5).toFixed(1)}" height="${(ch - 0.5).toFixed(1)}" fill="${fill}" ${stroke}><title>${esc(r.x_axis)}=${num(c.x)}, ${esc(r.y_axis)}=${num(c.y)}: ${feasible ? `v_prod_max=${num(c.v_prod_max, 5)}` : esc(c.fba_status)}${ood ? " \u00B7 OUT_OF_CERTIFIED_DOMAIN" : ""}</title></rect>`;
    });
    const pos = (arr, b) => {
      const lo = arr[0];
      const hi = arr[arr.length - 1];
      return ((b - lo) / (hi - lo || 1)) * (arr.length - 1) + 0.5;
    };
    if (r.x_boundary !== null && r.x_boundary !== undefined && r.x_boundary >= r.xs[0] && r.x_boundary <= r.xs[nx - 1]) {
      const bx = left + pos(r.xs, r.x_boundary) * cw;
      g += `<line class="cert-boundary" x1="${bx.toFixed(1)}" y1="${top - 4}" x2="${bx.toFixed(1)}" y2="${top + gh + 4}" stroke="${C.amber}" stroke-width="2" stroke-dasharray="6,4" />`;
    }
    if (r.y_boundary !== null && r.y_boundary !== undefined && r.y_boundary >= r.ys[0] && r.y_boundary <= r.ys[ny - 1]) {
      const by = top + (ny - pos(r.ys, r.y_boundary)) * ch;
      g += `<line class="cert-boundary" x1="${left - 4}" y1="${by.toFixed(1)}" x2="${left + gw + 4}" y2="${by.toFixed(1)}" stroke="${C.amber}" stroke-width="2" stroke-dasharray="6,4" />`;
    }
    const stepX = Math.max(1, Math.ceil(nx / 8));
    r.xs.forEach((x, i) => {
      if (i % stepX === 0) g += `<text class="tick" x="${(cx(i) + cw / 2).toFixed(1)}" y="${top + gh + 15}" text-anchor="middle" fill="${C.mute}" font-size="10.5" font-family="monospace">${num(x, 3)}</text>`;
    });
    const stepY = Math.max(1, Math.ceil(ny / 8));
    r.ys.forEach((y, j) => {
      if (j % stepY === 0) g += `<text class="tick" x="${left - 7}" y="${(cy(j) + ch / 2 + 3.5).toFixed(1)}" text-anchor="end" fill="${C.mute}" font-size="10.5" font-family="monospace">${num(y, 3)}</text>`;
    });
    g += `<text x="${(left + gw / 2).toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="${C.mute}" font-size="11.5" font-family="monospace">${esc(r.x_axis)}</text>`;
    g += `<text x="14" y="${(top + gh / 2).toFixed(1)}" text-anchor="middle" fill="${C.mute}" font-size="11.5" font-family="monospace" transform="rotate(-90 14 ${(top + gh / 2).toFixed(1)})">${esc(r.y_axis)}</text>`;
    return `<svg class="sim-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="2D sweep heatmap of maximum product flux">${g}</svg>
      <div class="legend mono"><span class="lg lg-teal"></span>v_prod_max (0 \u2192 ${num(vmax, 4)})<span class="lg lg-hatch"></span>infeasible<span class="lg lg-amber"></span>out of certified domain<span class="lg lg-dash"></span>INIT_LOCK boundary</div>`;
  }

  async function runSweep2d() {
    const a = {
      x_axis: $("sw2-xaxis").value, x_start: parseFloat($("sw2-xstart").value), x_stop: parseFloat($("sw2-xstop").value), x_steps: parseInt($("sw2-xsteps").value, 10),
      y_axis: $("sw2-yaxis").value, y_start: parseFloat($("sw2-ystart").value), y_stop: parseFloat($("sw2-ystop").value), y_steps: parseInt($("sw2-ysteps").value, 10),
    };
    const box = $("sw2-result");
    if (![a.x_start, a.x_stop, a.x_steps, a.y_start, a.y_stop, a.y_steps].every(Number.isFinite) || a.x_axis === a.y_axis) {
      box.innerHTML = '<div class="sim-error">2D sweep needs numeric ranges and two different axes.</div>';
      return { ok: false, message: "invalid 2D sweep arguments" };
    }
    setProcessingState(true, "Simulate", "SWEEPING \u00B7 ZERO-TOKEN");
    try {
      const resp = await call("sweep_2d", a);
      const r = resp.result;
      const np = resp.native_parity || {};
      const nOod = r.cells.filter((c) => c.domain_status === "OUT_OF_CERTIFIED_DOMAIN").length;
      const nInf = r.cells.filter((c) => c.v_prod_max === null).length;
      box.innerHTML = `<div class="sim-meta">${domainChip(resp)}<span class="mono">${r.cells.length} cells \u00B7 ${nOod} out-of-domain \u00B7 ${nInf} infeasible \u00B7 parity \u0394 ${np.available ? num(np.max_abs_err, 3) : "n/a"}</span></div>${heat2d(resp)}
        <details class="sim-details"><summary>Tabular values</summary>${tableRows(r.cells, [[r.x_axis, (p) => num(p.x, 5)], [r.y_axis, (p) => num(p.y, 5)], ["status", (p) => p.fba_status], ["v_prod_max", (p) => num(p.v_prod_max, 6)], ["domain", (p) => p.domain_status]])}</details>`;
      const ex = { glucose_uptake: Number(lock().uptake_max), mu_min: Number(lock().mu_min) };
      for (const c of r.cells) {
        if (c.domain_status === "OUT_OF_CERTIFIED_DOMAIN") {
          if (r.x_axis === "glucose_uptake") ex.glucose_uptake = Math.max(ex.glucose_uptake, c.x);
          if (r.y_axis === "glucose_uptake") ex.glucose_uptake = Math.max(ex.glucose_uptake, c.y);
          if (r.x_axis === "mu_min" && c.x < ex.mu_min) ex.mu_min = c.x;
          if (r.y_axis === "mu_min" && c.y < ex.mu_min) ex.mu_min = c.y;
        }
      }
      showGuardrail(resp, ex);
      const msg = `2D sweep ${r.x_axis} \u00D7 ${r.y_axis} (${r.cells.length} cells): ${nOod} out-of-domain, ${nInf} infeasible`;
      logSim(resp.domain_status === "OUT_OF_CERTIFIED_DOMAIN" ? "warning" : "completed", msg);
      return { ok: true, message: msg };
    } catch (e) {
      box.innerHTML = `<div class="sim-error">SWEEP FAILED: ${esc(e.message)}</div>`;
      return { ok: false, message: e.message };
    } finally {
      setProcessingState(false);
    }
  }

  // ------------------------------------------------------------------------------------ bound scan
  function parseLevels(text) {
    const parts = String(text).replace(/[\[\]]/g, "").split(/[\s,]+/).filter(Boolean);
    const lv = parts.map(Number);
    if (!lv.length || lv.some((x) => !Number.isFinite(x) || x < 0 || x >= 1)) return null;
    return lv;
  }

  async function runScan(levelsText) {
    if (levelsText !== undefined) $("scan-levels").value = levelsText;
    const lv = parseLevels($("scan-levels").value);
    const box = $("scan-result");
    if (!lv) {
      box.innerHTML = '<div class="sim-error">Capacity levels must be numbers in [0, 1), e.g. 0, 0.25, 0.5.</div>';
      return { ok: false, message: "invalid levels" };
    }
    setProcessingState(true, "Simulate", "SCANNING \u00B7 ZERO-TOKEN");
    try {
      const resp = await call("bound_scan", { levels: lv, glucose_uptake: Number(lock().uptake_max), mu_min: Number(lock().mu_min) });
      const r = resp.result;
      const head = r.levels.map((l) => `<th>${num(l * 100, 3)}% capacity</th>`).join("");
      const rows = r.reactions.map((x) => {
        const cells = x.cells.map((c) => {
          if (c.fba_status !== "OPTIMAL" || c.retention === null) return `<td class="scan-infeasible mono" title="${esc(c.fba_status)} at ${num(c.level * 100, 3)}% capacity">INFEASIBLE</td>`;
          const w = Math.max(0, Math.min(1, c.retention)) * 56;
          return `<td class="scan-ok mono" title="v_prod_max=${num(c.v_prod_max, 5)}"><svg class="mini-bar" viewBox="0 0 60 8" aria-hidden="true"><rect x="0" y="1" width="56" height="6" rx="2" fill="rgba(148,163,184,0.18)" /><rect x="0" y="1" width="${w.toFixed(1)}" height="6" rx="2" fill="${C.teal}" /></svg>${num(c.retention * 100, 4)}%</td>`;
        }).join("");
        return `<tr class="${x.essential ? "essential" : ""}"><th scope="row" class="mono">${esc(x.rxn_id)}${x.essential ? ' <span class="ess-tag">ESSENTIAL</span>' : ""}</th><td class="mono">${num(x.reference_flux, 4)}</td>${cells}</tr>`;
      }).join("");
      const nEss = r.reactions.filter((x) => x.essential).length;
      box.innerHTML = `<div class="sim-meta">${domainChip(resp)}<span class="mono">baseline v_prod_max=${num(r.baseline_v_prod_max, 5)} \u00B7 ${r.reactions.length} reactions \u00B7 ${nEss} essential</span></div>
        <div class="scan-wrap"><table class="sim-table scan-table"><thead><tr><th>Reaction</th><th>Ref. flux</th>${head}</tr></thead><tbody>${rows}</tbody></table></div>
        <p class="sim-note">${esc(r.attenuation)}. Retention = v_prod_max(limited) / v_prod_max(baseline); essential = infeasible at 0% capacity.</p>`;
      showGuardrail(resp, null);
      const msg = `Bound scan (${r.levels.join(", ")}): ${nEss}/${r.reactions.length} reactions essential`;
      logSim("completed", msg);
      return { ok: true, message: msg };
    } catch (e) {
      box.innerHTML = `<div class="sim-error">SCAN FAILED: ${esc(e.message)}</div>`;
      return { ok: false, message: e.message };
    } finally {
      setProcessingState(false);
    }
  }

  // ------------------------------------------------------------------------------------ sensitivity
  function barChart(rows, title, color) {
    if (!rows.length) return `<div class="sim-note">${esc(title)}: none</div>`;
    const bw = 620;
    const rh = 22;
    const lab = 168;
    const vmax = Math.max(1e-12, ...rows.map((r) => Math.abs(r.value)));
    const h = rows.length * rh + 26;
    let g = `<text x="0" y="12" fill="${C.ice}" font-size="11.5" font-family="monospace">${esc(title)}</text>`;
    rows.forEach((r, i) => {
      const y = 22 + i * rh;
      const w = (Math.abs(r.value) / vmax) * (bw - lab - 90);
      g += `<text x="${lab - 8}" y="${y + 13}" text-anchor="end" fill="${C.mute}" font-size="11" font-family="monospace">${esc(r.label)}</text>`;
      g += `<rect class="bar" x="${lab}" y="${y + 2}" width="${Math.max(w, 1.5).toFixed(1)}" height="14" rx="2" fill="${r.color || color}"><title>${esc(r.label)} = ${num(r.value, 6)}</title></rect>`;
      g += `<text x="${(lab + Math.max(w, 1.5) + 7).toFixed(1)}" y="${y + 13}" fill="${C.ice}" font-size="11" font-family="monospace">${num(r.value, 4)}</text>`;
    });
    return `<svg class="sim-svg bars" viewBox="0 0 ${bw} ${h}" role="img" aria-label="${esc(title)}">${g}</svg>`;
  }

  async function runSens() {
    const args = { glucose_uptake: parseFloat($("sens-glc").value), mu_min: parseFloat($("sens-mu").value) };
    const box = $("sens-result");
    if (![args.glucose_uptake, args.mu_min].every(Number.isFinite)) {
      box.innerHTML = '<div class="sim-error">Sensitivity needs a numeric operating point.</div>';
      return { ok: false, message: "invalid operating point" };
    }
    setProcessingState(true, "Simulate", "SENSITIVITY \u00B7 ZERO-TOKEN");
    try {
      const resp = await call("sensitivity", args);
      const r = resp.result;
      const lin = [
        { label: "\u2202v_prod / \u2202u_feed", value: r.dv_du ?? 0 },
        { label: "\u2202v_prod / \u2202\u03BCmin", value: r.dv_dmu ?? 0 },
      ].sort((a, b) => Math.abs(b.value) - Math.abs(a.value));
      const sp = Object.entries(r.mdf_shadow_prices || {}).map(([k, v]) => ({ label: k, value: v })).sort((a, b) => Math.abs(b.value) - Math.abs(a.value)).slice(0, 10);
      const binding = (r.binding_constraints || []).map((b) => `<li class="mono"><strong>${esc(b.reaction)}</strong> ${esc(b.kind)} bound ${num(b.bound)} binding (flux ${num(b.flux)})</li>`).join("") || "<li class=\"mono\">no bound is active</li>";
      box.innerHTML = `<div class="sim-meta">${domainChip(resp)}<span class="mono">${esc(r.fba_status)} \u00B7 v_prod_max=${num(r.v_prod_max, 5)} \u00B7 MDF=${num(r.mdf_kj_mol, 5)} kJ/mol \u00B7 ${esc(r.method || "")}</span></div>
        ${barChart(lin, "Product-flux sensitivities (ranked by magnitude)", C.teal)}
        <div class="sim-sub micro-label">Active binding constraints</div><ul class="binding-list">${binding}</ul>
        ${barChart(sp, "MDF shadow prices (kJ/mol per kJ/mol of \u0394G\u00B0\u2032), top 10", "#22D3EE")}`;
      showGuardrail(resp, { glucose_uptake: args.glucose_uptake, mu_min: args.mu_min });
      const msg = `Sensitivity at uptake ${num(args.glucose_uptake)}: dv/du=${num(r.dv_du, 4)}, dv/d\u03BCmin=${num(r.dv_dmu, 4)}, ${(r.binding_constraints || []).length} binding constraint(s)`;
      logSim("completed", msg);
      return { ok: true, message: msg };
    } catch (e) {
      box.innerHTML = `<div class="sim-error">SENSITIVITY FAILED: ${esc(e.message)}</div>`;
      return { ok: false, message: e.message };
    } finally {
      setProcessingState(false);
    }
  }

  // ------------------------------------------------------------------------------------ trajectory
  const TRAJ_COLORS = ["#2DD4BF", "#22D3EE", "#38BDF8", "#C4B5FD", "#CBD5E1", "#A3E635"];

  async function runTraj() {
    const box = $("traj-result");
    if (!fnEnabled("trajectory")) {
      box.innerHTML = "";
      return { ok: false, message: "trajectory is disabled for this model (ODE_PDE archetype not active)" };
    }
    const args = { t_end_h: parseFloat($("traj-tend").value), steps: parseInt($("traj-steps").value, 10), perturbation: parseFloat($("traj-pert").value) };
    setProcessingState(true, "Simulate", "TRAJECTORY \u00B7 ZERO-TOKEN");
    try {
      const resp = await call("trajectory", args);
      const r = resp.result;
      const names = Object.keys(r.series);
      const ref = r.reference_mM;
      let ylo = Infinity;
      let yhi = -Infinity;
      names.forEach((n) => r.series[n].forEach((v) => {
        const q = v / ref[n];
        ylo = Math.min(ylo, q);
        yhi = Math.max(yhi, q);
      }));
      if (!(yhi > ylo)) {
        ylo -= 0.5;
        yhi += 0.5;
      }
      const t0 = r.times_h[0];
      const t1 = r.times_h[r.times_h.length - 1];
      let g = axes(t0, t1, ylo, yhi, "time (h)", "pool / reference");
      names.forEach((n, k) => {
        const pts = r.series[n].map((v, i) => `${px(r.times_h[i], t0, t1).toFixed(1)},${py(v / ref[n], ylo, yhi).toFixed(1)}`).join(" ");
        g += `<polyline class="traj-line" fill="none" stroke="${TRAJ_COLORS[k % TRAJ_COLORS.length]}" stroke-width="2" points="${pts}"><title>${esc(n)}</title></polyline>`;
      });
      box.innerHTML = `<div class="sim-meta">${domainChip(resp)}<span class="live-badge mono">LIVE \u00B7 ${esc(r.integrator)}</span></div>
        <div class="readout-grid">${readout([
          ["min rho_conv", num(r.min_rho_conv, 4), r.rho_conv_ok ? "teal" : "rose"],
          ["positivity", r.positivity_ok ? "PRESERVED" : "VIOLATED", r.positivity_ok ? "teal" : "rose"],
          ["min pool conc.", `${num(r.min_value_mM, 3)} mM`],
          ["max rel. deviation", num(r.max_rel_deviation_final, 3)],
          ["steady-state residual", num(r.steady_state_residual_mM_h, 3)],
        ])}</div>
        <svg class="sim-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="MPRK22 pool timecourse">${g}</svg>
        <div class="legend mono">${names.map((n, k) => `<span class="lg-swatch swatch-${k % TRAJ_COLORS.length}"></span>${esc(n)}`).join("")}</div>`;
      showGuardrail(resp, null);
      const msg = `Trajectory MPRK22(1.0): min \u03C1_conv=${num(r.min_rho_conv, 4)}, positivity ${r.positivity_ok ? "preserved" : "VIOLATED"}`;
      logSim(r.positivity_ok && r.rho_conv_ok ? "completed" : "warning", msg);
      return { ok: true, message: msg };
    } catch (e) {
      box.innerHTML = `<div class="sim-error">TRAJECTORY FAILED: ${esc(e.message)}</div>`;
      return { ok: false, message: e.message };
    } finally {
      setProcessingState(false);
    }
  }

  // ------------------------------------------------------------------------------------ build strip
  function statusClass(s) {
    return ({ READY: "ready", COMPILING: "compiling", NOT_BUILT: "notbuilt", UNSUPPORTED_TOOLCHAIN: "unsupported", UNSUPPORTED_ARCHETYPE: "unsupported", FAILED: "failed", TIMEOUT: "failed", INTERRUPTED: "failed" }[s]) || "notbuilt";
  }

  function targetCard(lang, label, t) {
    const st = (t && t.status) || "NOT_BUILT";
    const par = t && t.parity;
    const allMatch = par && par.status_match === par.status_total;
    const delta = par ? (par.max_abs_err === 0 ? "0.0" : num(par.max_abs_err, 3)) : "";
    const badge = par
      ? `<span class="parity-badge mono ${par.passed ? "ok" : "bad"}" title="${par.status_match}/${par.status_total} comparisons matched (${par.n_probe_points} probes + sweep + bound scan); max |\u0394| ${num(par.max_abs_err, 3)}">${allMatch ? `${par.n_probe_points}/${par.n_probe_points}` : `${par.status_match}/${par.status_total}`} \u00B7 \u0394=${delta}</span>`
      : "";
    const probes = par ? `<span class="mono tgt-line">${par.n_probe_points} probes (${par.n_in_domain} in / ${par.n_out_of_domain} out) \u00B7 ${par.n_sweep_points} sweep pts \u00B7 ${par.n_bound_scan_cells} scan cells</span>` : "";
    const dur = t && t.build_seconds != null ? `<span class="mono tgt-line">build ${num(t.build_seconds, 3)} s \u00B7 ${esc(t.toolchain || "")}</span>` : "";
    const detail = t && t.detail && st !== "READY" ? `<span class="tgt-detail">${esc(t.detail)}</span>` : "";
    const prog = st === "COMPILING" ? `<span class="mono tgt-line" id="tgt-progress-${lang}">${t.stage ? esc(t.stage) : "compiling"}${t.pct != null ? ` \u00B7 ${Math.round(t.pct * 100)}%` : ""}</span>` : "";
    const canCompile = !["UNSUPPORTED_ARCHETYPE", "UNSUPPORTED_TOOLCHAIN", "COMPILING"].includes(st);
    const compileLabel = st === "READY" ? "Rebuild" : "Compile";
    const canDownload = st === "READY" || lang === "python";
    return `<div class="target-card ${statusClass(st)}" data-lang="${lang}">
      <div class="tgt-head"><strong>${esc(label)}</strong><span class="status-pill mono ${statusClass(st)}">${esc(st)}</span></div>
      ${badge}${dur}${probes}${prog}${detail}
      <div class="btn-row">
        <button type="button" class="btn-ghost btn-sm" data-act="compile" data-lang="${lang}" ${canCompile ? "" : "disabled"}>${compileLabel}</button>
        <button type="button" class="btn-ghost btn-sm" data-act="download" data-lang="${lang}" ${canDownload ? "" : "disabled"}>Download .zip</button>
      </div></div>`;
  }

  function renderTargets() {
    const box = $("sim-targets");
    if (!box) return;
    if (!certified()) {
      box.innerHTML = "";
      return;
    }
    const tg = sim.info.targets || {};
    box.innerHTML = TARGETS.map(([lang, label]) => targetCard(lang, label, tg[lang])).join("");
  }

  async function refreshTargets() {
    if (!sim.projectId) return;
    try {
      sim.info = await api(`/api/v1/projects/${sim.projectId}/simulator`);
    } catch (e) {
      logSim("error", `Simulator refresh failed: ${e.message}`);
    }
    renderTargets();
  }

  function streamCompile(lang, streamId) {
    const old = sim.streams.get(lang);
    if (old) old.close();
    const es = new EventSource(`/api/v1/runs/${streamId}/events`);
    sim.streams.set(lang, es);
    const parse = (ev) => {
      try {
        return JSON.parse(ev.data);
      } catch {
        return null;
      }
    };
    const finish = async () => {
      es.close();
      sim.streams.delete(lang);
      await refreshTargets();
    };
    es.addEventListener("sim_compile_started", () => {
      logSim("active", `${lang}: compile started (bounded subprocess, process-group guarded)`);
      if (sim.info && sim.info.targets && sim.info.targets[lang]) sim.info.targets[lang].status = "COMPILING";
      renderTargets();
    });
    es.addEventListener("sim_compile_progress", (ev) => {
      const d = parse(ev);
      if (!d) return;
      const el = $(`tgt-progress-${lang}`);
      if (el) el.textContent = `${d.stage} \u00B7 ${Math.round((d.pct || 0) * 100)}%`;
      else if (sim.info && sim.info.targets && sim.info.targets[lang]) {
        Object.assign(sim.info.targets[lang], { status: "COMPILING", stage: d.stage, pct: d.pct });
        renderTargets();
      }
      logSim("active", `${lang}: ${d.detail || d.stage}`);
    });
    es.addEventListener("sim_compile_completed", async (ev) => {
      const d = parse(ev) || {};
      const p = d.parity || {};
      logSim("proof", `${lang}: READY \u00B7 parity ${p.status_match}/${p.status_total} \u00B7 \u0394=${num(p.max_abs_err, 2)} \u00B7 ${num(d.build_seconds, 3)} s \u00B7 zip blake3:${String(d.zip_seal || "").slice(0, 12)}`);
      await finish();
    });
    es.addEventListener("sim_compile_failed", async (ev) => {
      const d = parse(ev) || {};
      logSim("error", `${lang}: ${d.code || "FAILED"}: ${d.message || ""}`);
      await finish();
    });
    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) sim.streams.delete(lang);
    };
  }

  async function compile(lang, force = false) {
    if (!sim.projectId) return { ok: false, message: "No active project" };
    try {
      const body = { target: lang };
      if (force) body.force_rebuild = true;
      const res = await api(`/api/v1/projects/${sim.projectId}/simulator/compile`, { method: "POST", body: JSON.stringify(body) });
      if (res.cache_hit) {
        // same sealed model + toolchain + emitter version: the parity-checked zip is already built (use Rebuild to force)
        logSim("proof", `${lang}: READY (cache hit) \u00B7 sealed zip unchanged; use Rebuild to force a fresh build`);
        await refreshTargets();
        return { ok: true, message: `${lang} already built (cache hit)` };
      }
      logSim("active", `${lang}: compile queued (${res.job_id})`);
      if (sim.info && sim.info.targets && sim.info.targets[lang]) sim.info.targets[lang].status = "COMPILING";
      renderTargets();
      streamCompile(lang, res.stream_id);
      return { ok: true, message: `compile queued for ${lang} (${res.job_id})`, stream_id: res.stream_id };
    } catch (e) {
      logSim("error", `${lang}: ${e.code || "ERROR"}: ${e.message}`);
      return { ok: false, message: `${e.code || "ERROR"}: ${e.message}` };
    }
  }

  async function download(lang) {
    if (!sim.projectId) return;
    try {
      const res = await fetch(`/api/v1/projects/${sim.projectId}/simulator/download/${lang}`);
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
      a.download = m ? m[1] : `sim_${lang}.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(a.href), 2000);
      logSim("completed", `Downloaded ${a.download} (${blob.size} bytes, sealed BLAKE3 0x34)`);
      await refreshTargets();
    } catch (e) {
      logSim("error", `${lang} download failed: ${e.message}`);
    }
  }

  // ------------------------------------------------------------------------------------ slash commands
  async function runCurrent() {
    if (sim.mode === "probe") return runProbeMode();
    if (sim.mode === "sweep1d") return runSweep1d();
    if (sim.mode === "sweep2d") return runSweep2d();
    if (sim.mode === "scan") return runScan();
    if (sim.mode === "sens") return runSens();
    if (sim.mode === "traj") return runTraj();
    return { ok: true, message: "ready" };
  }

  async function statusText() {
    if (!sim.projectId) return "SIM STATUS: select a project first.";
    await refreshTargets();
    const i = sim.info;
    if (!i || i.ready !== true) return `SIM STATUS: LOCKED \u2014 ${(i && i.detail) || "no verified simulator"}`;
    const t = Object.entries(i.targets || {}).map(([k, v]) => `${k}=${v.status}${v.parity ? ` (${v.parity.status_match}/${v.parity.status_total}, \u0394=${num(v.parity.max_abs_err, 2)})` : ""}`).join("  ");
    const fns = (i.functions || []).filter((f) => f.enabled).map((f) => f.name).join(", ");
    return `SIM STATUS: SEALED manifest blake3:${String(i.manifest_seal).slice(0, 12)} \u00B7 functions: ${fns} \u00B7 ${t}`;
  }

  async function slash(args) {
    const sub = (args[0] || "status").toLowerCase();
    if (!state.activeProjectId) return "SIM: select a project first.";
    if (sim.projectId !== state.activeProjectId) await load(state.activeProjectId, state.projects.find((p) => p.project_id === state.activeProjectId));
    switchTab("pareto");
    if (!certified()) return `SIM: ${(sim.info && sim.info.detail) || "this project has no verified simulator (not certified)."}`;
    if (sub === "status") {
      const t = await statusText();
      logSim("completed", t);
      return t;
    }
    if (sub === "compile") {
      const lang = (args[1] || "python").toLowerCase();
      if (!["python", "rust", "cpp20"].includes(lang)) return `SIM ERROR: unknown target '${args[1]}' (python | rust | cpp20)`;
      setMode("export");
      const r = await compile(lang);
      return r.ok ? `SIM: ${r.message} (zero tokens; watch the Processing Log and the Export & Build cards)` : `SIM COMPILE FAILED: ${r.message}`;
    }
    if (sub === "sweep") {
      const axisAlias = { glucose_uptake: "glucose_uptake", glc: "glucose_uptake", uptake: "glucose_uptake", mu_min: "mu_min", mu: "mu_min" };
      const axis = axisAlias[(args[1] || "").toLowerCase()];
      const start = Number(args[2]);
      const stop = Number(args[3]);
      const steps = args[4] === undefined ? 15 : Number(args[4]);
      if (!axis || ![start, stop, steps].every(Number.isFinite) || args[2] === undefined || args[3] === undefined) {
        return "SIM SWEEP ERROR: usage /sim sweep <glucose_uptake|mu_min> <start> <stop> [steps]";
      }
      setMode("sweep1d");
      const r = await runSweep1d({ axis, start, stop, steps });
      return r.ok ? `SIM SWEEP OK (zero tokens): ${r.message}` : `SIM SWEEP FAILED: ${r.message}`;
    }
    if (sub === "scan") {
      setMode("scan");
      const r = await runScan(args[1] !== undefined ? args.slice(1).join(" ") : undefined);
      return r.ok ? `SIM SCAN OK (zero tokens): ${r.message}` : `SIM SCAN FAILED: ${r.message}`;
    }
    return "SIM ERROR: unknown subcommand. Use /sim status | compile python|rust|cpp20 | sweep <axis> <start> <stop> [steps] | scan [0,0.25,0.5]";
  }

  // ------------------------------------------------------------------------------------ wiring
  function init() {
    document.querySelectorAll(".sim-mode-btn").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.simMode)));
    $("sim-reset-bounds").addEventListener("click", resetToCertified);
    $("sim-new-run").addEventListener("click", startNewRunWithBounds);
    $("sw1-run").addEventListener("click", () => runSweep1d());
    $("sw2-run").addEventListener("click", runSweep2d);
    $("scan-run").addEventListener("click", () => runScan());
    $("sens-run").addEventListener("click", runSens);
    $("traj-run").addEventListener("click", runTraj);
    $("sim-refresh-targets").addEventListener("click", refreshTargets);
    $("sim-targets").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn || btn.disabled) return;
      if (btn.dataset.act === "compile") compile(btn.dataset.lang, btn.textContent.trim() === "Rebuild");
      else download(btn.dataset.lang);
    });
  }

  return { init, load, slash, runProbeMode, setMode, isCertified: certified, compile, download };
})();

window.SimWB = SimWB;
window.addEventListener("DOMContentLoaded", () => SimWB.init());
