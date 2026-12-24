"use strict";

const state = {
  projects: [],
  activeProjectId: null,
  lastTrashedId: null,
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  return data;
}

function renderMarkdownWithKatex(md) {
  let html = window.marked ? window.marked.parse(md || "") : (md || "");
  if (window.katex) {
    html = html.replace(/\$\$([^$]+)\$\$/g, (_, tex) => {
      try {
        return window.katex.renderToString(tex.trim(), { displayMode: true, throwOnError: false });
      } catch {
        return tex;
      }
    });
  }
  return html;
}

function renderParetoChart(points) {
  const svg = document.getElementById("pareto-chart");
  const pts = points && points.length ? points : [{ mu: 0.2, v_prod: 18 }, { mu: 0.5, v_prod: 15 }, { mu: 0.8, v_prod: 12 }];
  const maxMu = Math.max(...pts.map((p) => p.mu), 1.0);
  const maxV = Math.max(...pts.map((p) => p.v_prod), 20.0);
  const coords = pts.map((p) => ({
    x: 45 + (p.mu / maxMu) * 340,
    y: 185 - (p.v_prod / maxV) * 150,
    p,
  }));
  const poly = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
  const circles = coords
    .map((c) => `<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="5" fill="#38bdf8"><title>mu=${c.p.mu}, v_prod=${c.p.v_prod}</title></circle>`)
    .join("");
  svg.innerHTML = `
    <line x1="45" y1="185" x2="395" y2="185" stroke="#475569" />
    <line x1="45" y1="25" x2="45" y2="185" stroke="#475569" />
    <text x="200" y="210" fill="#94a3b8" font-size="11">Growth Rate mu (h^-1)</text>
    <text x="8" y="105" fill="#94a3b8" font-size="11" transform="rotate(-90 12 105)">v_prod</text>
    <polyline fill="none" stroke="#38bdf8" stroke-width="2" points="${poly}" />
    ${circles}
  `;
}

async function loadCapabilities() {
  const caps = await api("/api/v1/capabilities");
  const sel = document.getElementById("chassis-select");
  sel.innerHTML = caps.chassis_profiles
    .map((p) => `<option value="${p}">${p}</option>`)
    .join("");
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
    const info = document.createElement("span");
    const strong = document.createElement("strong");
    strong.textContent = p.name;
    const br = document.createElement("br");
    const small = document.createElement("small");
    small.textContent = `@project:${p.project_id} [${p.status}]`;
    info.append(strong, br, small);
    li.appendChild(info);
    const trashBtn = document.createElement("button");
    trashBtn.textContent = "Trash";
    trashBtn.onclick = async (e) => {
      e.stopPropagation();
      await api(`/api/v1/projects/${p.project_id}/trash`, { method: "POST" });
      state.lastTrashedId = p.project_id;
      document.getElementById("undo-trash-btn").hidden = false;
      await refreshProjects();
    };
    li.appendChild(trashBtn);
    li.onclick = () => selectProject(p.project_id);
    ul.appendChild(li);
  }
}

async function selectProject(projectId) {
  state.activeProjectId = projectId;
  const proj = await api(`/api/v1/projects/${projectId}`);
  document.getElementById("dossier-render").innerHTML = renderMarkdownWithKatex(proj.dossier_md);
  document.getElementById("spec-render").innerHTML = renderMarkdownWithKatex(proj.metabolic_spec_md || "*Click Generate / Refresh Spec*");
  document.getElementById("log-render").textContent = proj.progress_log_md || "No log entries yet.";
  renderParetoChart(proj.pareto_points);
  await runAudit();
  await refreshProjects();
}

async function runAudit() {
  if (!state.activeProjectId) return;
  const res = await api(`/api/v1/projects/${state.activeProjectId}/audit`);
  const badge = document.getElementById("audit-badge");
  badge.textContent = res.ok ? "Audit: VERIFIED (0x16)" : "Audit: TAMPER / MISSING";
  badge.className = `audit-badge ${res.ok ? "ok" : "fail"}`;
  document.getElementById("audit-output").textContent = JSON.stringify(res, null, 2);
}

async function runProbe() {
  if (!state.activeProjectId) return;
  const glc = parseFloat(document.getElementById("probe-glc").value || "10.0");
  const mu = parseFloat(document.getElementById("probe-mu").value || "0.2");
  const res = await api(`/api/v1/projects/${state.activeProjectId}/probe`, {
    method: "POST",
    body: JSON.stringify({ glucose_uptake: glc, mu_min: mu }),
  });
  document.getElementById("probe-output").textContent = JSON.stringify(res, null, 2);
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
}

async function handleSlashCommand(raw) {
  const cmd = (raw || "").trim().split(/\s+/)[0];
  const out = document.getElementById("slash-output");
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
    out.textContent = "Use Export buttons in Audit & Export tab.";
  } else {
    out.textContent = `Unknown slash command: ${cmd}`;
  }
}

async function createAndRunProject() {
  const proj = await api("/api/v1/projects", {
    method: "POST",
    body: JSON.stringify({
      name: document.getElementById("proj-name").value,
      chassis_profile: document.getElementById("chassis-select").value,
      directive: document.getElementById("directive-input").value,
    }),
  });
  await api("/api/v1/runs", {
    method: "POST",
    body: JSON.stringify({
      project_id: proj.project_id,
      budget_cap_usd: parseFloat(document.getElementById("budget-cap").value || "2.5"),
      assumptions_approved: true,
    }),
  });
  await selectProject(proj.project_id);
}

window.addEventListener("DOMContentLoaded", async () => {
  await loadCapabilities();
  await refreshProjects();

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

  document.getElementById("plan-flash-btn").addEventListener("click", async () => {
    const plan = await api("/api/v1/plan", {
      method: "POST",
      body: JSON.stringify({
        chassis_profile: document.getElementById("chassis-select").value,
        aeration_regime: document.getElementById("aeration-regime").value,
        feedstock: document.getElementById("feedstock-input").value,
        target_product: document.getElementById("target-product").value,
        mu_min: parseFloat(document.getElementById("mu-min").value || "0.2"),
        directive: document.getElementById("directive-input").value,
        budget_cap_usd: parseFloat(document.getElementById("budget-cap").value || "2.5"),
      }),
    });
    const ul = document.getElementById("assumptions-list");
    ul.innerHTML = plan.assumptions_ledger
      .map((a) => `<li><code>${a.key}</code> = ${a.value} (${a.source_tier})</li>`)
      .join("");
    document.getElementById("assumptions-card").hidden = false;
  });

  document.getElementById("autofill-run-btn").addEventListener("click", createAndRunProject);
  document.getElementById("approve-run-btn").addEventListener("click", async () => {
    document.getElementById("assumptions-card").hidden = true;
    await createAndRunProject();
  });

  document.getElementById("gen-spec-btn").addEventListener("click", async () => {
    if (!state.activeProjectId) return;
    const res = await api(`/api/v1/projects/${state.activeProjectId}/spec`, { method: "POST" });
    document.getElementById("spec-render").innerHTML = renderMarkdownWithKatex(res.content);
  });

  document.getElementById("run-probe-btn").addEventListener("click", runProbe);
  document.getElementById("run-audit-btn").addEventListener("click", runAudit);
  document.getElementById("slash-run-btn").addEventListener("click", () => {
    handleSlashCommand(document.getElementById("slash-input").value);
  });

  document.getElementById("export-sbml-btn").addEventListener("click", () => {
    if (state.activeProjectId) window.open(`/api/v1/projects/${state.activeProjectId}/export/sbml`, "_blank");
  });
  document.getElementById("export-bundle-btn").addEventListener("click", () => {
    if (state.activeProjectId) window.open(`/api/v1/projects/${state.activeProjectId}/export/bundle`, "_blank");
  });
  document.getElementById("export-sim-py-btn").addEventListener("click", () => {
    if (state.activeProjectId) window.open(`/api/v1/projects/${state.activeProjectId}/export/sim?lang=python`, "_blank");
  });
  document.getElementById("export-sim-rs-btn").addEventListener("click", () => {
    if (state.activeProjectId) window.open(`/api/v1/projects/${state.activeProjectId}/export/sim?lang=rust`, "_blank");
  });
  document.getElementById("export-sim-cpp-btn").addEventListener("click", () => {
    if (state.activeProjectId) window.open(`/api/v1/projects/${state.activeProjectId}/export/sim?lang=cpp20`, "_blank");
  });
});
