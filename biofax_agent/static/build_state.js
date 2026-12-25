"use strict";
/* Pure state mapping of the command-bar build indicator: (opened project, simulator status) -> what to show and what a click may do.
   It only ever offers a compile the server will accept: a certified, audit-clean archive and a target that is supported there. */
(function (root) {
  const LABELS = { rust: "Rust", python: "Python", cpp20: "C++20" };
  const PREFERENCE = ["rust", "python", "cpp20"]; // the compiled runtime first, then the always-available Python target
  const ACTIVE = ["COMPILING", "QUEUED"];
  const RETRYABLE = { FAILED: "failed", TIMEOUT: "timed out", INTERRUPTED: "was interrupted" };
  const TAMPER_CODES = ["AUDIT_FAILED", "ARCHIVE_TAMPERED", "ARCHIVE_STALE"];
  const NOT_YET = ["DRAFT", "PENDING", "PAUSED", "AWAITING", "FAILED", "INCONCLUSIVE", "REFUSED", "STALL", "BREAKER"];

  const view = (state, label, title, target = null) => ({ state, label, title, target });
  const idle = (title) => view("ineligible", "No build", title);

  function parityText(t) {
    const p = t && t.parity;
    if (!p) return "";
    return p.status_match === p.status_total ? ` (${p.n_probe_points}/${p.n_probe_points} parity)` : ` (${p.status_match}/${p.status_total} parity)`;
  }

  /* ctx: { projectId, project, runActive, info, pending, failure }
     project  rail / detail payload of the OPENED project (null when it is not listed, e.g. trashed)
     info     GET /simulator payload of that same project (null while loading)
     pending  a compile request is on its way;  failure  {lang, message} of the last failed attempt in this session */
  function deriveBuildIndicator(ctx) {
    const { projectId, project, runActive, info, pending, failure } = ctx || {};
    if (!projectId || !project) return view("hidden", "", "");
    const status = String(project.status || "");
    if (runActive || status === "RUNNING") return idle("Build available after this run finishes with a certified feasible verdict");
    const tampered = project.integrity === "TAMPERED" || Boolean(project.simulator && project.simulator.tampered)
      || Boolean(info && TAMPER_CODES.includes(info.code));
    if (tampered) return idle("Sealed workspace failed verification \u2014 no build");
    if (status.includes("INFEASIBILITY")) return idle("Infeasible proof \u2014 no simulator");
    if (!status || NOT_YET.some((k) => status.includes(k))) return idle("Build available after certified feasible run");
    if (!info) return view("checking", "Checking\u2026", "Verifying the sealed simulator archive of the opened project");
    if (info.ready !== true) return idle(info.detail || "Build available after certified feasible run");

    const targets = info.targets || {};
    const statusOf = (lang) => (targets[lang] && targets[lang].status) || "UNSUPPORTED_ARCHETYPE";
    const supported = PREFERENCE.filter((l) => statusOf(l) !== "UNSUPPORTED_ARCHETYPE");
    if (!supported.length) {
      const why = Object.values(targets).map((t) => t.detail).find(Boolean);
      return idle(`No standalone simulator for this model archetype${why ? ` \u2014 ${why}` : ""}`);
    }
    const primary = supported.find((l) => statusOf(l) !== "UNSUPPORTED_TOOLCHAIN");
    if (!primary) return idle("No toolchain on this server can build this simulator");

    const name = LABELS[primary];
    const ready = PREFERENCE.filter((l) => statusOf(l) === "READY");
    const readyText = ready.map((l) => `${LABELS[l]}${parityText(targets[l])}`).join(" \u00B7 ");
    const compiling = ACTIVE.includes(statusOf(primary)) ? primary : PREFERENCE.find((l) => ACTIVE.includes(statusOf(l)));
    const building = (lang) => view("building", "Building\u2026", `Building the ${LABELS[lang]} simulator (compile + parity check)`, lang);
    if (pending) return building(primary);
    if (compiling === primary) return building(primary);
    if (statusOf(primary) === "READY") return view("built", "Built", `Built \u00B7 ${readyText}\nClick to open Export & Build`, primary);
    if (compiling) return building(compiling); // the compile queue is serial: never offer a second job while one is in flight

    const also = readyText ? `\nAlready built: ${readyText}` : "";
    const local = failure && failure.lang === primary ? failure.message : "";
    if (RETRYABLE[statusOf(primary)] || local) {
      const what = RETRYABLE[statusOf(primary)] || "failed";
      const detail = local || targets[primary].detail || "";
      return view("failed", "Retry build", `${name} build ${what} \u2014 click to retry${detail ? `\n${detail}` : ""}${also}`, primary);
    }
    return view("unbuilt", "Unbuilt", `Simulator unbuilt \u2014 click to build the active project (${name})${also}`, primary);
  }

  const api = { deriveBuildIndicator };
  root.BiofaxBuild = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
