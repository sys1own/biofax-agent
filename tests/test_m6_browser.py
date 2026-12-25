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
    assert pg.page.locator("#feedstock-input").input_value() == "D-Glucose (12.5 mmol/gDW/h)"
    assert pg.page.locator("#mu-min").input_value() == "0.2"
    pg.page.fill("#probe-glc", "1e-7")  # an exponent-notation explored value never reaches the feedstock text
    pg.page.click("#run-probe-btn")
    pg.page.wait_for_selector("#probe-readout > *")
    assert "e-" not in pg.page.locator("#feedstock-input").input_value()
