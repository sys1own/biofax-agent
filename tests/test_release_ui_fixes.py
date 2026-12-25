"""Browser regressions for the release-readiness UI fixes R-01 (tamper error in the UI), R-04, R-06, R-07, R-08, R-12, R-13.

Real Chromium against a real uvicorn server backed by the scripted provider: zero tokens, localhost only. Every test runs at both
1440x900 and 1280x800 and fails on any console error, page error, 5xx or external request. Skipped when Playwright is absent."""

from __future__ import annotations

import json
import re
import shutil
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402

from tests.support_llm import MIXED_ACID_NETWORK, ScriptedProvider  # noqa: E402
from tests.support_sim_archive import flip_one_byte  # noqa: E402
from tests.test_live_run_pipeline import Harness  # noqa: E402
from tests.test_m6_browser import VIEWPORTS, Page, browser, until  # noqa: E402, F401
from tests.test_task_composer_api import PLANNER  # noqa: E402

pytestmark = pytest.mark.usefixtures("native_runtime")


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """One certified project, one parked at AWAITING_ASSUMPTIONS and one DRAFT, produced through the real API."""
    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path_factory.mktemp("uisimcache")))
    root = tmp_path_factory.mktemp("uifix")
    h = Harness(root / "h", [MIXED_ACID_NETWORK] * 6, fast_payload=PLANNER)
    certified = h.project(name="Certified Route")
    h.run(certified)
    awaiting = h.project(name="Awaiting Route")
    h.run(awaiting, approve=False)
    draft = h.project(name="Draft Route")
    yield {"dir": h.projects, "certified": certified, "awaiting": awaiting, "draft": draft, "harness": h}
    mp.undo()


@pytest.fixture()
def ui(base: dict[str, Any], tmp_path: Path) -> Iterator[dict[str, Any]]:
    """A fresh server on a private copy of the projects dir (so tamper / failure fixtures never leak between tests)."""
    from biofax_agent.service.run_manager import LiveConfig
    from biofax_agent.web.app import create_app

    dest = tmp_path / "projects"
    shutil.copytree(base["dir"], dest)
    h: Harness = base["harness"]
    live = LiveConfig(provider_factory=lambda gov: ScriptedProvider(gov, [MIXED_ACID_NETWORK] * 3, fast_payload=PLANNER))
    assert h  # the harness only produced the workspaces; this server runs its own scripted provider
    app = create_app(projects_dir=dest, max_run_usd=5.0, live=live, auto_compile_sim="none")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield {"url": f"http://127.0.0.1:{port}", "dest": dest, "ids": {k: base[k] for k in ("certified", "awaiting", "draft")}}
    srv.should_exit = True
    t.join(timeout=10)


@pytest.fixture(params=VIEWPORTS, ids=lambda v: f"{v[0]}x{v[1]}")
def pg(request: pytest.FixtureRequest, browser: Any, ui: dict[str, Any]) -> Iterator[Page]:  # noqa: F811
    p = Page(browser, ui["url"], request.param)
    yield p
    assert p.external == [], f"external requests: {p.external}"
    assert p.errors == [], f"console / page errors: {p.errors}"
    p.close()


def _clone(ui: dict[str, Any], src: str, suffix: str) -> str:
    dst = ui["dest"] / f"{src}_{suffix}"
    shutil.copytree(ui["dest"] / src, dst)
    meta = json.loads((dst / "project_meta.json").read_text(encoding="utf-8"))
    meta.update(project_id=dst.name, name=f"{meta['name']} ({suffix})")
    (dst / "project_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return dst.name


# --------------------------------------------------------------------------------------------------- R-01
def test_r01_probe_slash_on_a_tampered_project_shows_a_tamper_error_not_a_computed_result(pg: Page, ui: dict[str, Any]) -> None:
    tid = _clone(ui, ui["ids"]["certified"], "tampered")
    flip_one_byte(ui["dest"] / tid / "model" / "bioir.json")
    pg.page.reload()
    pg.page.wait_for_selector("#projects-list li")
    pg.select(tid)
    until(lambda: "TAMPER" in pg.page.locator("#audit-badge-text").inner_text(), what="tamper badge")
    pg.page.fill("#slash-input", "/probe glucose_uptake=8")
    pg.page.press("#slash-input", "Enter")
    until(lambda: "PROBE FAILED" in pg.page.locator("#slash-output").inner_text(), what="probe failure text")
    out = pg.page.locator("#slash-output").inner_text() + pg.page.locator("#probe-output").inner_text()
    assert "Probe OK" not in out and "v_prod_max" not in out and "INFEASIBLE at" not in out
    assert "PROBE FAILED" in pg.page.locator("#probe-output").inner_text()
    # Chromium logs the deliberate HTTP 409 as a console error; it is the expected fail-closed answer, nothing else may appear
    assert [e for e in pg.errors if "409" in e] and not [e for e in pg.errors if "409" not in e], pg.errors
    pg.errors.clear()


# --------------------------------------------------------------------------------------------------- R-04
def test_r04_editing_the_composer_while_plan_is_in_flight_makes_the_plan_stale(pg: Page) -> None:
    p = pg.page
    held: list[Any] = []
    p.route("**/api/v1/plan", lambda route: held.append(route))
    p.click("#plan-flash-btn")
    until(lambda: len(held) == 1, what="plan request held")
    p.fill("#mu-min", "0.3")  # a real edit while Flash is "thinking"
    held[0].continue_()
    p.wait_for_selector("#plan-review-card:not([hidden])")
    until(lambda: p.locator("#plan-stale-banner").is_visible(), what="stale banner")
    assert p.locator("#plan-approve-btn").is_disabled()
    assert "while Flash was planning" in p.locator("#plan-stale-banner").inner_text()
    assert p.locator("#plan-review-pill").inner_text().strip() == "APPROVAL CLEARED"
    p.unroute("**/api/v1/plan")
    # control: with no edit in flight the same plan is approvable
    p.click("#plan-cancel-btn")
    p.fill("#mu-min", "0.2")
    p.click("#plan-flash-btn")
    p.wait_for_selector("#plan-review-card:not([hidden])")
    until(lambda: not p.locator("#plan-approve-btn").is_disabled(), what="approve enabled for a fresh plan")
    assert p.locator("#plan-stale-banner").is_hidden()
    p.fill("#mu-min", "0.35")  # an edit after the plan arrived still clears the approval (unchanged behaviour)
    until(lambda: p.locator("#plan-approve-btn").is_disabled(), what="approve disabled after a later edit")


# --------------------------------------------------------------------------------------------------- R-06
def test_r06_reload_mid_run_never_flashes_a_zero_elapsed_clock(pg: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    orig = ScriptedProvider.two_stage_json

    def slow(self: Any, **kw: Any) -> Any:
        time.sleep(6.0)
        return orig(self, **kw)

    monkeypatch.setattr(ScriptedProvider, "two_stage_json", slow)
    p = pg.page
    p.click("#run-verification-btn")
    p.wait_for_selector("#processing-status:not([hidden])")
    until(lambda: re.fullmatch(r"00:0[3-9]", p.locator("#elapsed-clock").inner_text().strip()) is not None, timeout=10, what="clock past 3 s")
    p.reload()
    samples: list[str] = []
    end = time.time() + 1.6
    while time.time() < end:
        if p.locator("#processing-status").is_visible():
            samples.append(p.locator("#elapsed-clock").inner_text().strip())
        time.sleep(0.04)
    assert samples, "the run was not re-attached after the reload"
    assert not [s for s in samples if s in ("00:00", "00:01", "00:02", "--:--")], samples


# --------------------------------------------------------------------------------------------------- R-07
def test_r07_hud_reports_the_real_project_state_and_no_run_mode_when_idle(pg: Page, ui: dict[str, Any]) -> None:
    p = pg.page
    ids = ui["ids"]
    assert p.locator("#hud-status").inner_text().strip() == "IDLE" and "\u2014" in p.locator("#telemetry-mode").inner_text()
    pg.select(ids["certified"])
    until(lambda: p.locator("#hud-status").inner_text().strip() == "CERTIFIED", what="certified chip")
    assert p.locator("#processing-status").is_hidden() and "EXPLORE" not in p.locator("#telemetry-mode").inner_text()
    assert "\u2014" in p.locator("#telemetry-mode").inner_text()
    pg.select(ids["draft"])
    until(lambda: p.locator("#hud-status").inner_text().strip() == "IDLE", what="draft chip")
    pg.select(ids["awaiting"])
    until(lambda: p.locator("#hud-status").inner_text().strip() == "AWAITING APPROVAL", what="awaiting chip")
    assert p.locator("#processing-status").is_hidden()


# --------------------------------------------------------------------------------------------------- R-08
def test_r08_reload_reopens_the_selected_project_and_its_approval_card(pg: Page, ui: dict[str, Any]) -> None:
    p = pg.page
    pg.select(ui["ids"]["awaiting"])
    p.wait_for_selector("#assumptions-card:not([hidden])")
    p.reload()
    p.wait_for_selector("#projects-list li")
    p.wait_for_selector("#assumptions-card:not([hidden])", timeout=15000)  # no manual re-selection
    assert ui["ids"]["awaiting"] in p.locator("#projects-list li.selected").inner_text()
    assert p.locator("#hud-status").inner_text().strip() == "AWAITING APPROVAL"
    # a project that no longer exists is simply not restored (and the key is dropped)
    p.evaluate("sessionStorage.setItem('biofax.selectedProjectId', 'proj_gone')")
    p.reload()
    p.wait_for_selector("#projects-list li")
    assert p.locator("#projects-list li.selected").count() == 0
    assert p.evaluate("sessionStorage.getItem('biofax.selectedProjectId')") is None


# --------------------------------------------------------------------------------------------------- R-12
def test_r12_reverify_prefills_source_name_and_directive_and_clears_the_plan(pg: Page, ui: dict[str, Any]) -> None:
    p = pg.page
    cid = ui["ids"]["certified"]
    meta = json.loads((ui["dest"] / cid / "project_meta.json").read_text(encoding="utf-8"))
    pg.open_workbench(cid)
    p.wait_for_selector("#sim-wb:not([hidden])")
    p.fill("#directive-input", "something unrelated that must not survive a re-verification")
    p.fill("#proj-name", "Typed Elsewhere")
    p.fill("#probe-glc", "12.5")
    p.click("#run-probe-btn")
    p.wait_for_selector("#sim-guardrail:not([hidden])")
    assert "OUT_OF_CERTIFIED_DOMAIN" in p.locator("#sim-guardrail").inner_text()
    p.click("#sim-new-run")
    assert p.locator("#proj-name").input_value() == f"{meta['name']} (Re-verify)"
    assert p.locator("#directive-input").input_value() == meta["directive"]
    assert p.locator("#uptake-max").input_value() == "12.5"
    assert p.locator("#plan-review-card").is_hidden() and p.locator("#plan-stale-banner").is_hidden()
    assert re.fullmatch(r"\d+ / 8000", p.locator("#directive-counter").inner_text().strip()) and str(len(meta["directive"])) in p.locator("#directive-counter").inner_text()
    # a second re-verification never stacks the suffix
    p.click("#sim-new-run")
    assert p.locator("#proj-name").input_value().count("(Re-verify)") == 1


# --------------------------------------------------------------------------------------------------- R-13
def test_r13_worst_case_booking_note_is_rendered_in_the_failure_banner(pg: Page, ui: dict[str, Any]) -> None:
    fid = _clone(ui, ui["ids"]["draft"], "crashed")
    meta_p = ui["dest"] / fid / "project_meta.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    note = "The settled total includes $0.2000 booked at the worst-case hold amount after a crash or restart (a conservative upper bound)."
    meta.update(status="RUN_FAILED", spent_usd=0.2, error={"code": "RUN_INTERRUPTED", "message": "The run stopped without a result.",
                                                           "hint": "Resume it from its last checkpoint.", "worst_case_reconciled_usd": 0.2, "spend_note": note})
    meta_p.write_text(json.dumps(meta), encoding="utf-8")
    pg.page.reload()
    pg.page.wait_for_selector("#projects-list li")
    pg.select(fid)
    until(lambda: pg.page.locator("#run-error .run-error-note").count() == 1, what="worst-case note")
    assert "worst-case hold amount" in pg.page.locator("#run-error .run-error-note").inner_text()
    assert "RUN_INTERRUPTED" in pg.page.locator("#run-error").inner_text()
    assert pg.page.locator("#hud-status").inner_text().strip() == "FAILED"
