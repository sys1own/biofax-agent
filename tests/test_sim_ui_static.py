"""Static hygiene of the Simulator Workbench UI (the live browser run is exercised separately with Playwright)."""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "biofax_agent" / "static"
JS = (STATIC / "simulator.js").read_text(encoding="utf-8")
APP = (STATIC / "app.js").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
CSS = (STATIC / "styles.css").read_text(encoding="utf-8")


def test_workbench_is_zero_bundler_strict_csp() -> None:
    assert '<script defer src="/simulator.js"></script>' in HTML
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", HTML), "inline <script> is forbidden by the CSP"
    for text in (JS, APP, HTML):
        assert not re.findall(r"https?://(?!127\.0\.0\.1|localhost)", text), "external URL in the UI"
    assert not re.search(r"<[a-z][^>]*\son[a-z]+\s*=", HTML + JS, re.I), "inline on*= handler"
    assert not re.search(r"\b(eval|new Function)\s*\(", JS)
    assert "document.write" not in JS


def test_every_element_id_the_workbench_reads_exists_in_the_html() -> None:
    ids_used = set(re.findall(r'\$\("([a-z0-9-]+)"\)', JS))
    dynamic_ok = {"tgt-progress"}  # built at runtime
    html_ids = set(re.findall(r'id="([^"]+)"', HTML))
    missing = sorted(i for i in ids_used if i not in html_ids and i not in dynamic_ok)
    assert not missing, f"simulator.js reads ids that index.html does not define: {missing}"


def test_workbench_keeps_legacy_pareto_probe_dom_and_semantic_colours() -> None:
    for i in ("pareto-chart", "probe-glc", "probe-mu", "run-probe-btn", "probe-output", "stop-run-btn", "resume-run-btn", "clarification-chips"):
        assert f'id="{i}"' in HTML, i
    assert "Simulator Workbench" in HTML and "Pareto &amp; Probe" not in HTML.split('data-tab="pareto"')[1][:80]
    for needle in ("Reset to Certified Bounds", "Start New Verification Run with These Bounds", "OUT_OF_CERTIFIED_DOMAIN", "INIT_LOCK"):
        assert needle in JS or needle in HTML, needle
    assert "#2DD4BF" in JS and "#F59E0B" in JS  # Bio-Teal sealed, Amber out-of-domain
    assert "SIM READY" in APP and "p.simulator && p.simulator.ready === true" in APP
    for cmd in ("/sim", "status", "compile", "sweep", "scan"):
        assert cmd in JS or cmd in APP
    assert not re.search(r"artifax|\bshbt\b|physics", JS + CSS, re.I)


def test_no_inline_style_attributes_in_generated_markup() -> None:
    assert not re.search(r"""style=["']""", JS), "inline style attributes would violate the strict CSP intent"


def test_rail_renders_a_crimson_tampered_pill_and_never_sim_ready_for_tampered_projects() -> None:
    assert 'p.integrity === "TAMPERED"' in APP and "p.simulator.tampered" in APP
    assert 'pill.textContent = tampered ? "TAMPERED"' in APP
    assert "!tampered && p.simulator && p.simulator.ready === true" in APP  # SIM READY is unreachable for a tampered card
    assert ".verdict-pill.tampered" in CSS and "--verdict-err-bg" in CSS.split(".verdict-pill.tampered")[1][:200]


def test_workbench_renders_scope_banners_and_cache_aware_compile() -> None:
    assert 'id="sim-scope-banner"' in HTML and 'id="sim-scope-text"' in HTML
    assert "info.scope_caveat" in JS and "info.growth_note" in JS and "renderScopeBanner(info)" in JS
    assert ".scope-banner" in CSS and "--verdict-warn-bg" in CSS.split(".scope-banner")[1][:200]  # Amber, never the Bio-Teal certified colour
    assert "res.cache_hit" in JS and "force_rebuild" in JS and '"Rebuild"' in JS
    # SIM-16: every Audit & Export simulator button downloads the sealed zip
    for name in ("sim_python.zip", "sim_rust.zip", "sim_cpp20.zip"):
        assert name in APP
    assert "SIM_TARGET_NOT_BUILT" in APP
