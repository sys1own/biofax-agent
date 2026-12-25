"""M6 browser regression (SIM-03/07/08/11/13/19): real Chromium against a real uvicorn server on a copy of certified workspaces.

Skipped automatically when Playwright / Chromium is not installed. Everything here is zero-token and offline (localhost only)."""

from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402

from biofax_agent.service import sim_archive_service as sas  # noqa: E402
from biofax_agent.service.run_manager import LiveConfig  # noqa: E402
from biofax_agent.web.app import create_app  # noqa: E402
from tests.support_llm import MIXED_ACID_NETWORK  # noqa: E402
from tests.support_sim_archive import flip_one_byte, retarget_workspace  # noqa: E402
from tests.test_live_run_pipeline import SPEC, Harness  # noqa: E402

pytestmark = pytest.mark.usefixtures("native_runtime")
VIEWPORTS = [(1440, 900), (1280, 800)]


@pytest.fixture(scope="module")
def projects(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    cache = tmp_path_factory.mktemp("simcache")
    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(cache))
    root = tmp_path_factory.mktemp("m6")
    dest = root / "projects"
    dest.mkdir()
    ids: dict[str, str] = {}
    for key, over in (("ecoli", {}), ("cglu", {"chassis_profile": "cglu_iCW773"})):
        h = Harness(root / key, [MIXED_ACID_NETWORK])
        if key == "cglu":
            r = h.client.post("/api/v1/projects", json={**{k: v for k, v in SPEC.items() if k != "mu_min"}, **over})
            assert r.status_code == 200, r.text
            pid = r.json()["project_id"]
        else:
            pid = h.project()
        h.run(pid)
        ids[key] = pid
        for p in h.projects.iterdir():
            if p.is_dir() and p.name.startswith("proj_") and not (dest / p.name).exists():
                shutil.copytree(p, dest / p.name)
    # tampered + milp variants are derived copies of the ecoli workspace
    for key in ("tampered", "milp"):
        src = dest / ids["ecoli"]
        dst = dest / f"{ids['ecoli']}_{key}"
        shutil.copytree(src, dst)
        meta = json.loads((dst / "project_meta.json").read_text())
        meta["project_id"] = dst.name
        meta["name"] = f"{meta.get('name', 'project')} ({key} copy)"
        (dst / "project_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        ids[key] = dst.name
    yield {"dest": dest, "ids": ids}
    mp.undo()


@pytest.fixture()
def server(projects: dict[str, Any], tmp_path: Path) -> Iterator[dict[str, Any]]:
    dest = tmp_path / "projects"
    shutil.copytree(projects["dest"], dest)
    ids = dict(projects["ids"])
    flip_one_byte(dest / ids["tampered"] / "PATHWAY_DOSSIER.md")
    retarget_workspace(dest / ids["milp"], ["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX", "MILP_THERMO_LOOPLESS"])
    shutil.rmtree(dest / ids["milp"] / "sim_archive", ignore_errors=True)
    app = create_app(projects_dir=dest, max_run_usd=5.0, live=LiveConfig(provider="deepseek"), auto_compile_sim="none")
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
    yield {"url": f"http://127.0.0.1:{port}", "ids": ids, "dest": dest}
    srv.should_exit = True
    t.join(timeout=10)


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with pw.sync_playwright() as p:
        exe = os.environ.get("BIOFAX_TEST_CHROMIUM") or ("/opt/pw-browsers/chromium" if Path("/opt/pw-browsers/chromium").exists() else None)
        try:
            b = p.chromium.launch(executable_path=exe, args=["--no-sandbox"]) if exe else p.chromium.launch()
        except Exception:  # noqa: BLE001 - fall back to the Playwright-managed browser
            try:
                b = p.chromium.launch()
            except Exception as exc:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {exc}")
        yield b
        b.close()


def until(pred: Any, timeout: float = 15.0, what: str = "condition") -> None:
    """Poll a Python predicate (a string-evaluating wait would need unsafe-eval, which the strict CSP forbids)."""
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


class Page:
    """A page wrapper that records console errors, page errors, 5xx responses and any non-localhost request."""

    def __init__(self, browser: Any, url: str, size: tuple[int, int]) -> None:
        self.ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
        self.page = self.ctx.new_page()
        self.errors: list[str] = []
        self.external: list[str] = []
        self.runs: list[str] = []
        self.url = url
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        self.page.on("response", lambda r: self.errors.append(f"HTTP {r.status} {r.url}") if r.status >= 500 else None)
        self.page.on("request", self._request)
        self.page.goto(url)
        self.page.wait_for_selector("#projects-list li")

    def _request(self, req: Any) -> None:
        if not req.url.startswith(self.url):
            self.external.append(req.url)
        if req.url.endswith("/simulator/run"):
            self.runs.append(req.post_data or "")

    def select(self, project_id: str) -> None:
        self.page.locator("#projects-list li", has_text=f"@project:{project_id}").first.click()

    def open_workbench(self, project_id: str) -> None:
        self.select(project_id)
        self.page.click('.tab[data-tab="pareto"]')

    def close(self) -> None:
        self.ctx.close()


@pytest.fixture(params=VIEWPORTS, ids=lambda v: f"{v[0]}x{v[1]}")
def pg(request: pytest.FixtureRequest, browser: Any, server: dict[str, Any]) -> Iterator[Page]:
    p = Page(browser, server["url"], request.param)
    yield p
    assert p.external == [], f"external requests: {p.external}"
    assert p.errors == [], f"console / page errors: {p.errors}"
    p.close()


# ----------------------------------------------------------------------------------------------- rail (SIM-08)
def test_rail_shows_sim_ready_and_a_crimson_tampered_pill_never_both(pg: Page, server: dict[str, Any]) -> None:
    ids = server["ids"]
    rows = pg.page.locator("#projects-list li")
    ready = rows.filter(has_text=f"@project:{ids['ecoli']}").first
    assert ready.locator(".verdict-pill").inner_text().strip() != "TAMPERED"
    bad = rows.filter(has_text=f"@project:{ids['tampered']}").first
    pill = bad.locator(".verdict-pill").first
    assert pill.inner_text().strip() == "TAMPERED" and "tampered" in (pill.get_attribute("class") or "")
    assert "SIM READY" not in bad.inner_text()
    pg.page.screenshot(path=str(server["dest"].parent / f"rail_{pg.page.viewport_size['width']}.png"))


def test_tampered_project_opens_with_a_crimson_locked_card_not_a_500(pg: Page, server: dict[str, Any]) -> None:
    pg.open_workbench(server["ids"]["tampered"])
    locked = pg.page.locator("#sim-locked")
    locked.wait_for(state="visible")
    assert "sim-locked-crimson" in (locked.get_attribute("class") or "")
    assert pg.page.locator("#sim-wb").is_hidden()
    assert "TAMPERED" in pg.page.locator("#sim-locked-pill").inner_text()


# ----------------------------------------------------------------------------------------------- SIM-03
def test_switching_projects_blanks_every_result_pane(pg: Page, server: dict[str, Any]) -> None:
    ids = server["ids"]
    pg.open_workbench(ids["ecoli"])
    pg.page.wait_for_selector("#sim-wb:not([hidden])")
    pg.page.click("#run-probe-btn")
    until(lambda: pg.page.locator("#probe-readout > *").count() > 0, what="probe readout")
    pg.page.click('.sim-mode-btn[data-sim-mode="sweep1d"]')
    pg.page.click("#sw1-run")
    pg.page.wait_for_selector("#sw1-result svg")
    pg.page.click('.sim-mode-btn[data-sim-mode="sens"]')
    pg.page.click("#sens-run")
    pg.page.wait_for_selector("#sens-result svg")
    pg.select(ids["cglu"])
    pg.page.wait_for_selector("#sim-wb:not([hidden])")
    for pane in ("probe-readout", "sw1-result", "sw2-result", "scan-result", "sens-result", "traj-result"):
        assert pg.page.locator(f"#{pane}").inner_html().strip() == "", pane
    assert pg.page.locator("#probe-output").inner_text().strip() == ""
    assert pg.page.locator("#sim-guardrail").is_hidden()


def test_a_slow_response_for_the_previous_project_is_dropped(pg: Page, server: dict[str, Any]) -> None:
    ids = server["ids"]
    pg.open_workbench(ids["ecoli"])
    pg.page.wait_for_selector("#sim-wb:not([hidden])")

    def slow(route: Any) -> None:
        time.sleep(1.5)
        route.continue_()

    pg.page.route("**/simulator/run", slow)
    pg.page.click('.sim-mode-btn[data-sim-mode="sweep1d"]')
    pg.page.click("#sw1-run")  # request for ecoli is now stuck for 1.5 s
    pg.select(ids["cglu"])
    pg.page.wait_for_selector("#sim-wb:not([hidden])")
    pg.page.wait_for_timeout(2600)
    assert pg.page.locator("#sw1-result").inner_html().strip() == "", "late ecoli sweep leaked into the cglu workbench"
    assert pg.page.locator("#probe-readout").inner_html().strip() == ""
    pg.page.unroute("**/simulator/run")


# ----------------------------------------------------------------------------------------------- SIM-19 validation
def test_out_of_range_inputs_show_inline_hints_and_never_hit_the_server(pg: Page, server: dict[str, Any]) -> None:
    pg.open_workbench(server["ids"]["ecoli"])
    pg.page.wait_for_selector("#sim-wb:not([hidden])")
    pg.page.fill("#probe-glc", "5000")
    pg.page.click("#run-probe-btn")
    assert "between" in pg.page.locator("#probe-output").inner_text()
    pg.page.click('.sim-mode-btn[data-sim-mode="sweep1d"]')
    for steps, needle in (("1", "steps"), ("500", "steps"), ("2.5", "steps"), ("", "required")):
        pg.page.fill("#sw1-steps", steps)
        pg.page.click("#sw1-run")
        assert needle in pg.page.locator("#sw1-result").inner_text(), steps
    pg.page.fill("#sw1-steps", "5")
    pg.page.fill("#sw1-stop", "99999")
    pg.page.click("#sw1-run")
    assert "between" in pg.page.locator("#sw1-result").inner_text()
    assert pg.runs == [], f"invalid inputs reached the server: {pg.runs}"


# ----------------------------------------------------------------------------------------------- SIM-09 / SIM-11
def test_scope_banners_for_no_growth_model_and_lp_only_archetypes(pg: Page, server: dict[str, Any]) -> None:
    ids = server["ids"]
    pg.open_workbench(ids["cglu"])
    pg.page.wait_for_selector("#sim-wb:not([hidden])")
    banner = pg.page.locator("#sim-scope-banner")
    banner.wait_for(state="visible")
    assert "NO GROWTH MODEL" in pg.page.locator("#sim-scope-pill").inner_text()
    pg.select(ids["milp"])
    until(lambda: "LP-ONLY" in pg.page.locator("#sim-scope-pill").inner_text(), what="LP-ONLY banner")
    assert "MILP_THERMO_LOOPLESS" in pg.page.locator("#sim-scope-text").inner_text()
    pg.select(ids["ecoli"])
    until(lambda: pg.page.locator("#sim-scope-banner").is_hidden(), what="banner hidden for the growth-coupled project")


# ----------------------------------------------------------------------------------------------- SIM-07
def test_reload_mid_compile_reattaches_and_reaches_ready_without_a_click(pg: Page, server: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    real = sas.compile_polyglot_target

    def slow(*a: Any, **k: Any) -> Any:
        time.sleep(4.0)
        return real(*a, **k)

    monkeypatch.setattr(sas, "compile_polyglot_target", slow)
    pid = server["ids"]["ecoli"]
    pg.open_workbench(pid)
    pg.page.wait_for_selector("#sim-wb:not([hidden])")
    pg.page.click('.sim-mode-btn[data-sim-mode="export"]')
    pg.page.click('.target-card[data-lang="python"] button[data-act="compile"]')
    pg.page.wait_for_selector('.target-card[data-lang="python"].compiling')
    pg.page.reload()
    pg.page.wait_for_selector("#projects-list li")
    pg.open_workbench(pid)
    pg.page.click('.sim-mode-btn[data-sim-mode="export"]')
    pg.page.wait_for_selector('.target-card[data-lang="python"].compiling')  # state hydrated from the server, not lost on reload
    pg.page.wait_for_selector('.target-card[data-lang="python"].ready', timeout=30000)  # no Refresh click
    assert "32/32" in pg.page.locator('.target-card[data-lang="python"] .parity-badge').inner_text() or "/" in pg.page.locator('.target-card[data-lang="python"] .parity-badge').inner_text()
    # `/sim compile python` on a READY target is a cache hit (no job); the card's Rebuild button is the explicit way to rebuild
    pg.page.fill("#slash-input", "/sim compile python")
    pg.page.press("#slash-input", "Enter")
    until(lambda: "cache hit" in pg.page.locator("#live-log-box").inner_text(), what="cache-hit log line")


# ----------------------------------------------------------------------------------------------- SIM-19 plan bounds
def test_new_run_with_bounds_fills_the_plan_form_from_one_structured_object(pg: Page, server: dict[str, Any]) -> None:
    pg.open_workbench(server["ids"]["ecoli"])
    pg.page.wait_for_selector("#sim-wb:not([hidden])")
    pg.page.fill("#probe-glc", "12.5")
    pg.page.click("#run-probe-btn")
    pg.page.wait_for_selector("#sim-guardrail:not([hidden])")
    assert "OUT_OF_CERTIFIED_DOMAIN" in pg.page.locator("#sim-guardrail").inner_text()
    pg.page.click("#sim-new-run")
    assert pg.page.locator("#feedstock-input").input_value() == "D-Glucose"
    assert pg.page.locator("#uptake-max").input_value() == "12.5"  # one typed, unit-labelled input; never a string-patched label
    assert pg.page.locator("#mu-min").input_value() == "0.2"
    assert pg.page.locator("#plan-review-card").is_hidden()  # a plan reviewed for the old bounds never survives a prefill
    pg.page.fill("#probe-glc", "1e-7")  # an exponent-notation explored value never reaches the feedstock text
    pg.page.click("#run-probe-btn")
    pg.page.wait_for_selector("#probe-readout > *")
    assert "e-" not in pg.page.locator("#uptake-max").input_value()


# ----------------------------------------------------------------------------------------------- task composer
def _mock_plan(**over: Any) -> dict[str, Any]:
    prov = {k: {"requested": v, "proposed": v, "origin": "USER"} for k, v in
            {"feedstock": "D-Glucose", "feedstock_uptake_max": 10, "target_product": "Ethanol (CHEBI:16236)", "aeration_regime": "anaerobic_batch", "mu_min": 0.2, "prod_min": 1}.items()}
    plan = {
        "status": "PLAN_READY", "plan_started_run": False, "requires_assumption_approval": True, "assumptions_digest": "a" * 64,
        "planner_cost_usd": 0.0001, "planner_notes": "scripted", "kept_user_values": [], "field_provenance": prov,
        "fields": {"feedstock_name": "D-Glucose", "feedstock_uptake_max": 10, "target_product": "Ethanol (CHEBI:16236)", "aeration_regime": "anaerobic_batch",
                   "physiological_constraints": {"mu_min": 0.2, "min_product_flux": 1.0}},
        "assumptions_ledger": [
            {"key": "mu_min_per_h", "value_jcs": "0.2", "source_tier": "USER_LOCKED", "unit": "1/h", "rationale": "user value"},
            {"key": "delta_g0_prime_kj_mol", "value_jcs": "per-reaction", "source_tier": "LLM_INFERRED", "rationale": "proposed during the run"},
        ],
    }
    plan.update(over)
    return plan


def test_composer_has_no_autofill_and_validates_inline_without_any_request(pg: Page) -> None:
    p = pg.page
    assert "auto-fill" not in p.content().lower() and "autofill" not in p.content().lower()
    assert p.locator("#autofill-run-btn").count() == 0
    assert p.locator("#run-verification-btn").inner_text().strip() == "Run Verification"
    assert p.locator("#plan-flash-btn").inner_text().strip() == "Plan with Flash"
    posts: list[str] = []
    p.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    p.fill("#directive-input", "")
    p.click("#run-verification-btn")
    assert "directive" in p.locator("#directive-error").inner_text().lower()
    p.fill("#directive-input", "ok directive")
    p.fill("#uptake-max", "-5")
    p.click("#run-verification-btn")
    assert p.locator('[data-error-for="uptake-max"]').is_visible()
    p.fill("#uptake-max", "10")
    p.fill("#directive-input", "y" * 8001)  # the textarea itself caps typing/pasting at the server limit, so 8001 can never be submitted
    assert p.locator("#directive-counter").inner_text().replace(" ", "") == "8000/8000"
    p.fill("#directive-input", "bad\x07control")
    p.click("#plan-flash-btn")
    assert "control" in p.locator("#directive-error").inner_text().lower()
    assert [u for u in posts if "/api/v1/" in u] == []  # every refusal happened client-side: nothing sent, $0.00


def test_chassis_switch_adapts_mu_min_and_never_leaks_a_growth_floor(pg: Page) -> None:
    p = pg.page
    sel = p.locator("#chassis-select")
    assert p.locator("#mu-min").input_value() == "0.2"
    sel.select_option("cell_free_ecoli")
    until(lambda: p.locator("#mu-min").is_disabled(), what="growth-free chassis disables mu_min")
    assert p.locator("#mu-min").input_value() == "0" and "growth" in p.locator("#chassis-hint").inner_text().lower()
    sel.select_option("yeast_Yeast9")
    assert p.locator("#mu-min").is_disabled()
    sel.select_option("ecoli_iML1515")
    until(lambda: not p.locator("#mu-min").is_disabled(), what="growth chassis re-enables mu_min")
    assert p.locator("#mu-min").input_value() == "0.2"
    assert p.locator("#chassis-select").count() == 1  # a single chassis selector drives the composer


def test_hybrid_toggle_discloses_progressively_and_all_five_domains_are_selectable(pg: Page) -> None:
    p = pg.page
    assert p.locator("#hybrid-panel").is_hidden()
    p.locator(".hybrid-switch").click()
    assert p.locator("#hybrid-panel").is_visible()
    opts = p.locator("#hybrid-domain-select option").evaluate_all("els => els.map(e => e.value).filter(Boolean)")
    assert len(set(opts)) == 5
    p.locator(".hybrid-switch").click()
    assert p.locator("#hybrid-panel").is_hidden()


def test_plan_review_never_starts_a_run_and_any_edit_clears_the_approval(pg: Page, server: dict[str, Any]) -> None:
    p = pg.page
    posts: list[str] = []
    p.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    p.route("**/api/v1/plan", lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(_mock_plan())))
    p.click("#plan-flash-btn")
    p.locator("#plan-review-card").wait_for()
    assert p.locator("#plan-approve-btn").inner_text().strip() == "Approve Assumptions & Run"
    assert not p.locator("#plan-approve-btn").is_disabled()
    assert not any(u.endswith("/runs") or u.endswith("/projects") for u in posts)  # planning is advice only
    assert p.locator("#plan-ledger-list li.tier-llm").count() == 1
    for field, value in (("#uptake-max", "11"), ("#mu-min", "0.25"), ("#prod-min", "2"), ("#target-product", "Acetate"), ("#budget-cap", "0.5"), ("#feedstock-input", "Fructose"), ("#directive-input", "different task")):
        p.click("#plan-apply-btn")
        assert not p.locator("#plan-approve-btn").is_disabled(), field  # restored plan values re-arm the exact reviewed digest
        p.fill(field, value)
        assert p.locator("#plan-stale-banner").is_visible() and p.locator("#plan-approve-btn").is_disabled(), field
    p.locator("#chassis-select").select_option("cell_free_ecoli")
    assert p.locator("#plan-approve-btn").is_disabled()
    p.click("#plan-cancel-btn")
    assert p.locator("#plan-review-card").is_hidden()
    assert not any(u.endswith("/runs") or u.endswith("/projects") for u in posts)


def test_run_verification_sends_no_digest_and_discards_an_open_plan(pg: Page) -> None:
    p = pg.page
    sent: list[dict[str, Any]] = []
    p.route("**/api/v1/plan", lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(_mock_plan())))

    def fake(route: Any) -> None:
        sent.append({"url": route.request.url, "body": route.request.post_data_json})
        route.fulfill(status=400, content_type="application/json", body=json.dumps({"error": "BAD_REQUEST", "detail": "stopped by the test"}))

    p.route("**/api/v1/projects", lambda route: fake(route) if route.request.method == "POST" else route.continue_())
    p.click("#plan-flash-btn")
    p.locator("#plan-review-card").wait_for()
    p.click("#run-verification-btn")
    until(lambda: bool(sent), what="project POST")
    assert "assumptions_digest" not in sent[0]["body"] and sent[0]["body"]["prod_min"] == 1
    assert p.locator("#plan-review-card").is_hidden()
    pg.errors[:] = [e for e in pg.errors if "400 (Bad Request)" not in e]  # the deliberately refused request is the only expected console line


def test_parent_pill_surfaces_project_context_and_is_dismissible(pg: Page, server: dict[str, Any]) -> None:
    p = pg.page
    ids = server["ids"]
    assert p.locator("#parent-pill").is_hidden()
    p.fill("#directive-input", f"@project:{ids['ecoli']} why was this certified?")
    assert p.locator("#parent-pill").is_visible() and ids["ecoli"] in p.locator("#parent-pill-id").inner_text()
    assert p.locator("#parent-pill-mode").inner_text().strip() == "ITERATE"
    p.click('.seg-btn[data-mode="Ask"]')
    assert p.locator("#parent-pill-mode").inner_text().strip() == "ASK"
    assert "$0.00" in p.locator("#run-verification-btn").inner_text() and p.locator("#plan-flash-btn").is_disabled()
    p.click("#parent-pill-clear")
    assert p.locator("#parent-pill").is_hidden() and "@project" not in p.locator("#directive-input").input_value()
    assert p.locator("#run-verification-btn").inner_text().strip() == "Run Verification" and not p.locator("#plan-flash-btn").is_disabled()


# ----------------------------------------------------------------------------------------------- command-bar build indicator
def test_build_indicator_only_offers_eligible_projects_and_builds_the_opened_one(pg: Page, server: dict[str, Any]) -> None:
    ids, p = server["ids"], pg.page
    el = p.locator("#sim-build-indicator")
    compiles: list[str] = []
    p.on("request", lambda r: compiles.append(f"{r.url} {r.post_data}") if r.url.endswith("/simulator/compile") else None)
    assert el.is_hidden()  # nothing opened yet
    for key in ("tampered", "milp"):
        pg.select(ids[key])
        until(lambda: el.get_attribute("data-state") == "ineligible", what=f"{key} ineligible")
        assert el.is_disabled()
    pg.select(ids["ecoli"])
    until(lambda: el.get_attribute("data-state") == "unbuilt", what="unbuilt")
    assert el.is_enabled() and el.inner_text().strip() == "Unbuilt"
    el.click()
    until(lambda: el.get_attribute("data-state") == "built", timeout=300, what="built")
    assert len(compiles) == 1 and ids["ecoli"] in compiles[0] and '"rust"' in compiles[0]
    assert "parity" in (el.get_attribute("title") or "")
    pg.select(ids["cglu"])  # another project never inherits the green state
    until(lambda: el.get_attribute("data-state") == "unbuilt", what="cglu unbuilt")
    pg.select(ids["ecoli"])
    until(lambda: el.get_attribute("data-state") == "built", what="ecoli still built")
    el.click()  # green opens Export & Build; it never rebuilds
    p.wait_for_selector("#sim-targets", state="visible")
    assert len(compiles) == 1
    assert "NOT COMPILED YET" not in p.locator("body").inner_text()


# ----------------------------------------------------------------------------------------------- CEGIS strip pulse
CLIP_MARGIN_JS = """([selector, reach]) => {
  const r = document.querySelector(selector).getBoundingClientRect();
  let margin = Infinity;
  for (let a = document.querySelector(selector).parentElement; a && a !== document.documentElement; a = a.parentElement) {
    const cs = getComputedStyle(a);
    if (cs.overflowX === "visible" && cs.overflowY === "visible") continue;
    const b = a.getBoundingClientRect(), l = b.left + a.clientLeft, t = b.top + a.clientTop;
    margin = Math.min(margin, r.left - reach - l, r.top - reach - t, l + a.clientWidth - r.right - reach, t + a.clientHeight - r.bottom - reach);
  }
  return margin;
}"""


def test_the_active_stage_pulse_is_not_clipped_on_any_stage(pg: Page) -> None:
    p = pg.page
    for stage in ("Understand", "Diagnose", "Propose", "Verify", "Integrate", "Simulate", "Evaluate"):
        p.evaluate("(s) => setProcessingState(true, s)", stage)
        dot = f'.cegis-node[data-stage="{stage}"] .node-dot'
        assert p.evaluate(CLIP_MARGIN_JS, [dot, 10]) >= 0, stage  # node ring: 5px spread / 10px glow
        assert p.evaluate(CLIP_MARGIN_JS, ["#cegis-strip", 14]) >= 0, stage  # strip halo: 14px blur
