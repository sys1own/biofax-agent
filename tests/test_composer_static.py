"""Static guarantees for the task composer: no auto-fill launch path exists, approval is never self-issued, edits clear approvals."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "biofax_agent" / "static"


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def test_no_autofill_launch_path_remains_in_active_code_ui_docs_or_cli() -> None:
    pat = re.compile(r"auto[\s_-]?fill", re.IGNORECASE)
    scanned = [*STATIC.glob("*"), *(ROOT / "biofax_agent").rglob("*.py"), ROOT / "README.md", ROOT / "pyproject.toml"]
    hits = [str(p.relative_to(ROOT)) for p in scanned if p.is_file() and pat.search(p.read_text(encoding="utf-8", errors="ignore"))]
    assert hits == []
    assert 'id="autofill-run-btn"' not in _read("index.html")


def test_primary_and_secondary_actions_are_distinct_and_labelled() -> None:
    html = _read("index.html")
    assert re.search(r'id="run-verification-btn"[^>]*>\s*Run Verification', html)
    assert re.search(r'id="plan-flash-btn"[^>]*>\s*Plan with Flash', html)
    for label, bid in (("Apply Plan to Inputs", "plan-apply-btn"), ("Approve Assumptions &amp; Run", "plan-approve-btn"), ("Cancel Plan", "plan-cancel-btn")):
        assert re.search(rf'id="{bid}"[^>]*>\s*{label}', html), bid


def test_plan_is_advice_only_and_the_direct_run_never_attaches_a_digest() -> None:
    js = _read("app.js")
    plan_fn = js[js.index("async function planWithFlash()"):js.index("async function approvePlanAndRun()")]
    assert "/api/v1/runs" not in plan_fn and "/api/v1/projects" not in plan_fn and "launchRun" not in plan_fn
    direct = js[js.index("async function runVerification()"):js.index("async function launchRun(")]
    assert "launchRun({})" in direct and "digest" not in direct.replace("assumptions_digest", "")
    launch = js[js.index("async function launchRun("):js.index("async function downloadExport(")]
    assert "if (digest) spec.assumptions_digest = digest" in launch
    approve = js[js.index("async function approvePlanAndRun()"):js.index("// ----", js.index("async function approvePlanAndRun()"))]
    assert "pl.stale" in approve and "launchRun({ digest: pl.digest })" in approve
    # the in-run pause card can only resume a paused run, never create one
    handler = js[js.index('byId("approve-run-btn").addEventListener'):]
    handler = handler[:handler.index("});")]
    assert "approveAwaitingRun()" in handler and "launchRun" not in handler and "/api/v1/projects" not in handler


def test_every_composer_field_edit_invalidates_the_plan_digest() -> None:
    js = _read("app.js")
    fields = re.search(r"const COMPOSER_FIELDS = \[(.*?)\];", js, re.S).group(1)
    assert "onComposerEdit(" in js[js.index("function applyChassisCapability"):][:1800]  # chassis changes (top-bar selector) clear approvals too
    for fid in ("directive-input", "feedstock-input", "uptake-max", "target-product", "aeration-regime", "mu-min", "prod-min", "budget-cap"):
        assert f'"{fid}"' in fields, fid
    stale = js[js.index("function markPlanStale("):js.index("// Called on every real edit")]
    assert "state.planDigest = null" in stale and "plan-approve-btn" in js
    assert "onComposerEdit(" in js[js.index("function invalidateHybridPlan"):][:400]
    assert "discardPlan(false)" in js[js.index("function applyPlanBounds"):][:2500]  # the Workbench prefill drops any stale approval
    snap = js[js.index("function composerSnapshot()"):js.index("function setPlanActions()")]
    assert "hybrid-domain-select" in snap and "hybrid-limit-input" in snap


def test_every_units_label_is_explicit_on_numeric_controls() -> None:
    html = _read("index.html")
    for fid in ("uptake-max", "mu-min", "prod-min", "budget-cap"):
        label = re.search(rf'<label[^>]*>(?:(?!</label>).)*?id="{fid}"', html, re.S)
        assert label and "micro-label" in label.group(0), fid
    assert "USD" in html and "8000" in html and 'id="directive-counter"' in html


def test_release_audit_ui_guards_exist_in_the_shipped_assets() -> None:
    """Cheap, browser-free locks for R-04 / R-06 / R-07 / R-08 / R-12 / R-13 (the behaviour is covered in test_release_ui_fixes.py)."""
    js, html, css = _read("app.js"), _read("index.html"), _read("styles.css")
    plan = js[js.index("async function planWithFlash"):js.index("async function approvePlanAndRun")]
    assert "state.planFlight = " in plan and "composerSnapshot() !== baseline" in plan and "markPlanStale(" in plan  # R-04
    assert "state.planFlight" in js[js.index("function onComposerEdit"):][:500]
    assert 'persistSelected(' in js and "restoreSelectedProject" in js and "biofax.selectedProjectId" in js  # R-08
    assert "started_at" in js[js.index("async function reattachActiveRun"):][:1500] and "--:--" in js and "--:--" in html  # R-06
    assert 'id="hud-status"' in html and "function hudStateFor" in js and 'MODE: &mdash;' in html and ".hud-status[data-state" in css  # R-07
    bounds = js[js.index("function applyPlanBounds"):][:2200]
    assert "prefillFromSourceProject" in bounds and "hidePlanReview()" in bounds and "(Re-verify)" in js  # R-12
    assert "spend_note" in js[js.index("function showRunError"):][:1500] and ".run-error-note" in css  # R-13
