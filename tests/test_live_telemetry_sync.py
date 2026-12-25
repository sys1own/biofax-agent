"""Track B: live telemetry, SSE v2.0 de-duplication, reload persistence and resume continuity (offline, zero token).

T1  multi-cycle / multi-stage progression: `Cycle 1` the instant a cycle starts and non-zero spend the instant Stage A settles
T2  mid-run browser reload (Playwright, 1440x900 and 1280x800): HUD survives, zero duplicate SSE rows, zero console / HTTP errors
T3  pause / assumptions / resume continuity: restored spend + cycle, preserved logs, run-scoped de-dup, terminal-event telemetry

The LLM is `tests.support_llm.ScriptedProvider` (test-only) extended with a gate between Stage A and Stage B, so the tests can observe the
exact window the audited bug lived in (Stage A settled, Stage B still in flight). Every verifier, solver, governor and writer is production code.
"""

from __future__ import annotations

import copy
import json
import os
import re
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from biofax_agent.control.llm_two_stage import TwoStageJsonResult
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.web.app import create_app
from tests.support_llm import ETHANOL_ONLY_NETWORK, MIXED_ACID_NETWORK, ScriptedProvider
from tests.test_live_run_pipeline import SPEC
from tests.test_m6_browser import Page, browser, until  # noqa: F401  (`browser` is a fixture)

pytestmark = pytest.mark.usefixtures("native_runtime")
VIEWPORTS = [(1440, 900), (1280, 800)]
STAGES = ["Understand", "Diagnose", "Propose", "Verify", "Integrate", "Simulate", "Evaluate"]
SHOTS = Path(os.environ["BIOFAX_TEST_SHOTS"]) if os.environ.get("BIOFAX_TEST_SHOTS") else None


class StagedProvider(ScriptedProvider):
    """Stage A settles, Stage B is reserved and then waits on `gate`: the window in which spend used to read $0.0000."""

    def __init__(self, gov: Any, proposals: list[dict[str, Any]], rig: Rig) -> None:
        super().__init__(gov, proposals)
        self.rig = rig

    def two_stage_json(self, *, system: str, user: str, stage_b_instruction: str, cycle: int, role: str = "SEARCH", use_reasoner: bool = True) -> TwoStageJsonResult:
        self.calls.append({"cycle": cycle})
        data = self.proposals.pop(0)
        hold_a = self.budget.hold(0.02, "SEARCH", "deepseek-reasoner", cycle + 1, "stage_a")
        u_a = self._meter("deepseek-reasoner", cycle + 1)
        self.budget.release(hold_a)
        hold_b = self.budget.hold(0.02, "SEARCH", "deepseek-chat", cycle + 1, "stage_b")
        self.rig.stage_b_held.set()
        self.rig.gate.wait(30)
        if self.rig.crash_after_a:
            raise RuntimeError("scripted provider crash after Stage A")
        u_b = self._meter("deepseek-chat", cycle + 1)
        self.budget.release(hold_b)
        return TwoStageJsonResult(stage_a_text="scripted reasoning", stage_b_json=copy.deepcopy(data), usages=(u_a, u_b))


class Rig:
    """A real uvicorn server + the production app over a scripted, gated provider."""

    def __init__(self, tmp_path: Path, proposals: list[dict[str, Any]], *, crash_after_a: bool = False) -> None:
        self.gate, self.stage_b_held = threading.Event(), threading.Event()
        self.crash_after_a = crash_after_a
        self.props = list(proposals)
        self.dest = tmp_path / "projects"
        live = LiveConfig(provider_factory=lambda gov: StagedProvider(gov, self.props, self))
        app = create_app(projects_dir=self.dest, max_run_usd=5.0, live=live, auto_compile_sim="none")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.url = f"http://127.0.0.1:{port}"
        self.srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.srv.started:
                break
            time.sleep(0.05)
        self.http = httpx.Client(base_url=self.url, timeout=30.0)

    def close(self) -> None:
        self.gate.set()
        self.http.close()
        self.srv.should_exit = True
        self.thread.join(timeout=10)

    def project(self, name: str = "Telemetry sync") -> str:
        r = self.http.post("/api/v1/projects", json={**SPEC, "name": name})
        assert r.status_code == 200, r.text
        return str(r.json()["project_id"])

    def start(self, pid: str, cap: float = 0.75) -> str:
        r = self.http.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": cap, "assumptions_approved": True})
        assert r.status_code == 200, r.text
        return str(r.json()["run_id"])

    def run(self, run_id: str) -> dict[str, Any]:
        return self.http.get(f"/api/v1/runs/{run_id}").json()

    def wait_terminal(self, run_id: str, timeout: float = 60.0) -> dict[str, Any]:
        end = time.time() + timeout
        while time.time() < end:
            st = self.run(run_id)
            if st["status"] != "RUNNING":
                return st
            time.sleep(0.05)
        raise AssertionError("run did not reach a terminal event")

    def events(self, run_id: str) -> list[tuple[int, str, dict[str, Any]]]:
        with self.http.stream("GET", f"/api/v1/runs/{run_id}/events") as resp:
            body = "".join(resp.iter_text())
        out = []
        for blk in body.split("\n\n"):
            m = re.search(r"id: (\d+)\nevent: (\w+)\ndata: (.*)", blk)
            if m:
                out.append((int(m.group(1)), m.group(2), json.loads(m.group(3))))
        return out

    def meta(self, pid: str) -> dict[str, Any]:
        return json.loads((self.dest / pid / "project_meta.json").read_text(encoding="utf-8"))


@pytest.fixture()
def make_rig(tmp_path: Path) -> Iterator[Any]:
    rigs: list[Rig] = []

    def factory(proposals: list[dict[str, Any]], **kw: Any) -> Rig:
        r = Rig(tmp_path / f"rig{len(rigs)}", proposals, **kw)
        rigs.append(r)
        return r

    yield factory
    for r in rigs:
        r.close()


def snapshot_ok(d: dict[str, Any]) -> None:
    for k in ("cycle", "max_cycles", "spent_usd", "reserved_usd", "cap_usd", "stage"):
        assert k in d, f"{k} missing from {sorted(d)}"


# ------------------------------------------------------------------------------------------------------------------ T1
def test_t1_cycle_one_and_nonzero_spend_are_live_before_stage_b_returns(make_rig: Any) -> None:
    rig = make_rig([ETHANOL_ONLY_NETWORK, MIXED_ACID_NETWORK])
    pid = rig.project()
    rid = rig.start(pid)
    assert rig.stage_b_held.wait(30), "the provider never reached Stage B"
    # Stage A settled, Stage B in flight: the audited bug showed Cycle 0 / $0.0000 here
    snap = rig.run(rid)
    snapshot_ok(snap)
    assert snap["status"] == "RUNNING" and snap["cycle"] == 1 and snap["max_cycles"] == 4 and snap["stage"] == "Propose"
    assert snap["spent_usd"] > 0 and snap["reserved_usd"] > 0 and snap["cap_usd"] == 0.75 and snap["event_count"] > 0
    proj = rig.http.get(f"/api/v1/projects/{pid}").json()
    assert proj["live_telemetry"]["cycle"] == 1 and proj["live_telemetry"]["spent_usd"] == pytest.approx(snap["spent_usd"])
    on_disk = rig.meta(pid)["live_telemetry"]  # a reload / second client reads the mirrored file, not process memory
    assert on_disk["cycle"] == 1 and on_disk["spent_usd"] > 0 and rig.meta(pid)["status"] == "RUNNING"
    rig.gate.set()
    st = rig.wait_terminal(rid)
    assert st["status"] == "AWAITING_ASSUMPTIONS"  # cycle 1 was refuted, cycle 2 produced a candidate that needs the user's sign-off

    ev = rig.events(rid)
    kinds = [k for _, k, _ in ev]
    assert kinds[0] == "run_started" and kinds[-1] == "awaiting_assumptions" and [i for i, _, _ in ev] == list(range(1, len(ev) + 1))
    first = ev[0][2]
    assert first["resumed"] is False and first["cycle"] == 0 and first["spent_usd"] == 0
    started = [d["cycle"] for _, k, d in ev if k == "cycle_started"]
    assert started == [1, 2], started
    first_propose = next(i for i, (_, k, d) in enumerate(ev) if k == "step_log" and d["stage"] == "Propose" and d["status"] == "active")
    assert kinds.index("cycle_started") < first_propose  # Cycle 1 is announced before the Propose row, not after Stage B
    # spend: monotone, positive after Stage A and BEFORE the "Propose completed" row (Stage B had not returned yet), reservation visible
    spends = [d["spent_usd"] for _, k, d in ev if k in ("telemetry", "budget_update")]
    assert spends == sorted(spends) and spends[-1] > 0
    done_idx = next(i for i, (_, k, d) in enumerate(ev) if k == "step_log" and d["stage"] == "Propose" and d["status"] == "completed")
    assert any(k == "budget_update" and d["spent_usd"] > 0 and d["reserved_usd"] > 0 for _, k, d in ev[:done_idx])
    assert any(k == "telemetry" and d.get("stage") == "Propose" and d["cycle"] == 1 for _, k, d in ev[:done_idx])
    assert not any("substage" in d for _, k, d in ev if k in ("telemetry", "cycle_started", "budget_update"))  # default-off streams stay substage-free
    cycles = [d["cycle"] for _, k, d in ev if k in ("telemetry", "cycle_started", "budget_update")]
    assert cycles == sorted(cycles) and cycles[-1] == 2
    # the startup strip only ever advances (Understand done before Diagnose starts; inherit / resume live under Diagnose)
    startup = [STAGES.index(d["stage"]) for _, k, d in ev if k == "step_log" and d["cycle"] == 0 and d["stage"] in STAGES]
    assert startup == sorted(startup), startup
    understand = [i for i, (_, k, d) in enumerate(ev) if k == "step_log" and d["stage"] == "Understand"]
    diagnose = [i for i, (_, k, d) in enumerate(ev) if k == "step_log" and d["stage"] == "Diagnose"]
    assert max(understand) < min(diagnose)
    term = ev[-1][2]
    snapshot_ok(term)
    assert term["spent_usd"] > 0 and term["cycle"] >= 2 and term["max_cycles"] == 4 and term["cap_usd"] == 0.75 and "timestamp" in term
    final = rig.run(rid)
    assert final["status"] == "AWAITING_ASSUMPTIONS" and final["spent_usd"] == pytest.approx(term["spent_usd"]) and final["cycle"] >= 2


# ------------------------------------------------------------------------------------------------------------------ T3 (API level)
def test_t3_stop_then_resume_restores_spend_cycle_and_logs(make_rig: Any) -> None:
    rig = make_rig([MIXED_ACID_NETWORK])
    pid = rig.project()
    r1 = rig.start(pid)
    assert rig.stage_b_held.wait(30)
    assert rig.http.post(f"/api/v1/runs/{r1}/stop").status_code == 202
    rig.gate.set()
    st1 = rig.wait_terminal(r1)
    assert st1["status"] == "RUN_PAUSED"
    paused = st1["result"]
    snapshot_ok(paused)
    assert paused["spent_usd"] > 0 and paused["cycle"] >= 1 and paused["max_cycles"] == 4 and paused["cap_usd"] == 0.75 and paused["resumable"] is True
    meta1 = rig.meta(pid)
    assert meta1["status"] == "RUN_PAUSED" and meta1["live_telemetry"]["spent_usd"] == pytest.approx(paused["spent_usd"]) and meta1["recent_logs"]
    logs_before = len(meta1["recent_logs"])

    res = rig.http.post(f"/api/v1/runs/{r1}/resume")
    assert res.status_code == 200, res.text
    r2 = res.json()["run_id"]
    st2 = rig.wait_terminal(r2)
    assert st2["status"] == "AWAITING_ASSUMPTIONS"  # the already-paid candidate is replayed (never re-bought) and awaits sign-off
    ev = rig.events(r2)
    rs = ev[0][2]
    assert ev[0][1] == "run_started" and rs["resumed"] is True and ev[0][0] == 1  # ids restart at 1: the UI must scope its de-dup by run
    assert rs["spent_usd"] == pytest.approx(paused["spent_usd"]) and rs["spent_usd"] > 0 and rs["cycle"] == 1  # the parked candidate's cycle: the HUD resumes on it, not one behind
    assert ev[-1][2]["spent_usd"] == pytest.approx(paused["spent_usd"])  # replay costs nothing
    meta2 = rig.meta(pid)
    assert len(meta2["recent_logs"]) > logs_before  # carried over, not wiped
    assert {r["run_id"] for r in meta2["recent_logs"]} == {r1, r2}
    ids = [(r["run_id"], r["event_id"]) for r in meta2["recent_logs"]]
    assert len(ids) == len(set(ids))


def test_t3_approval_resume_and_terminal_telemetry(make_rig: Any) -> None:
    rig = make_rig([MIXED_ACID_NETWORK])
    pid = rig.project()
    rig.gate.set()
    r1 = rig.start(pid)
    st = rig.wait_terminal(r1)
    assert st["status"] == "AWAITING_ASSUMPTIONS"
    awaiting = st["result"]
    snapshot_ok(awaiting)
    assert awaiting["spent_usd"] > 0 and awaiting["cap_usd"] == 0.75
    ap = rig.http.post(f"/api/v1/runs/{r1}/approve", json={"assumptions_digest": awaiting["digest"]})
    assert ap.status_code == 200, ap.text
    r2 = ap.json()["run_id"]
    done = rig.wait_terminal(r2)
    assert done["status"] == "RUN_COMPLETED" and done["spent_usd"] == pytest.approx(awaiting["spent_usd"])
    ev = rig.events(r2)
    rs = ev[0][2]
    assert rs["resumed"] is True and rs["spent_usd"] == pytest.approx(awaiting["spent_usd"])
    term = ev[-1][2]
    snapshot_ok(term)
    assert ev[-1][1] == "run_completed" and term["max_cycles"] == 4 and term["reserved_usd"] == 0 and term["spent_usd"] >= awaiting["spent_usd"]
    proj = rig.http.get(f"/api/v1/projects/{pid}").json()
    assert proj["live_telemetry"]["status"] == "CERTIFIED_FEASIBLE" and proj["results"]["cycles"] >= 1


def test_t3_unexpected_crash_keeps_real_spend_and_one_failure_row(make_rig: Any) -> None:
    rig = make_rig([MIXED_ACID_NETWORK], crash_after_a=True)
    pid = rig.project()
    rid = rig.start(pid)
    assert rig.stage_b_held.wait(30)
    rig.gate.set()
    st = rig.wait_terminal(rid)
    assert st["status"] == "RUN_FAILED" and st["result"]["code"] == "INTERNAL_ERROR"
    res = st["result"]
    snapshot_ok(res)
    assert res["spent_usd"] > 0 and res["cycle"] == 1 and res["max_cycles"] == 4  # any exception persists the ledger's settled spend
    meta = rig.meta(pid)
    assert meta["status"] == "RUN_FAILED" and meta["spent_usd"] == pytest.approx(res["spent_usd"]) and meta["live_telemetry"]["status"] == "RUN_FAILED"
    ev = rig.events(rid)
    failed_id = next(i for i, k, _ in ev if k == "run_failed")
    rows = [r for r in meta["recent_logs"] if r["stage"] == "SYSTEM" and r["status"] == "error"]
    assert len(rows) == 1 and rows[0]["event_id"] == failed_id  # the persisted row IS the SSE event, so the UI shows it once


def test_t3_run_snapshot_survives_a_restart_of_the_in_memory_state(make_rig: Any) -> None:
    rig = make_rig([MIXED_ACID_NETWORK])
    pid = rig.project()
    rig.gate.set()
    rid = rig.start(pid)
    rig.wait_terminal(rid)
    svc = rig.srv.config.app.state.service
    svc.runs._runs.clear()  # noqa: SLF001  (what a server restart does to RunManager)
    snap = rig.run(rid)
    snapshot_ok(snap)
    assert snap["status"] == "AWAITING_ASSUMPTIONS" and snap["spent_usd"] > 0 and snap["max_cycles"] == 4


# ------------------------------------------------------------------------------------------------------------------ T2 / T3 (browser)
HUD_RECORDER = """
(() => {
  window.__hud = [];
  const rec = () => {
    const c = document.getElementById('telemetry-cycles'), s = document.getElementById('telemetry-spend');
    if (c && s) window.__hud.push([c.textContent, s.textContent]);
  };
  new MutationObserver(rec).observe(document, { subtree: true, childList: true, characterData: true });
})();
"""


def spend_of(text: str) -> float:
    m = re.match(r"\$([0-9.]+) /", text.strip())
    return float(m.group(1)) if m else -1.0


def shot(pg: Page, tmp_path: Path, name: str) -> None:
    w = pg.page.viewport_size["width"]
    dest = (SHOTS or tmp_path) / f"{name}_{w}.png"
    dest.parent.mkdir(parents=True, exist_ok=True)
    pg.page.screenshot(path=str(dest))


@pytest.fixture(params=VIEWPORTS, ids=lambda v: f"{v[0]}x{v[1]}")
def viewport(request: pytest.FixtureRequest) -> tuple[int, int]:
    return request.param


def test_t2_mid_run_reload_keeps_the_hud_and_never_duplicates_log_rows(make_rig: Any, browser: Any, viewport: tuple[int, int], tmp_path: Path) -> None:  # noqa: F811
    rig = make_rig([MIXED_ACID_NETWORK])
    pid = rig.project()
    rid = rig.start(pid)
    assert rig.stage_b_held.wait(30)
    pg = Page(browser, rig.url, viewport)
    try:
        pg.page.add_init_script(HUD_RECORDER)
        pg.page.reload()
        pg.page.wait_for_selector("#projects-list li")
        pg.select(pid)
        cyc, spend = pg.page.locator("#telemetry-cycles"), pg.page.locator("#telemetry-spend")
        until(lambda: cyc.inner_text().startswith("Cycle 1/4") and spend_of(spend.inner_text()) > 0, what="Cycle 1/4 and live spend (Stage B still in flight)")
        assert rig.run(rid)["status"] == "RUNNING"
        live_spend = spend_of(spend.inner_text())
        shot(pg, tmp_path, "t2_live")

        pg.page.reload()  # mid-run browser reload
        pg.page.wait_for_selector("#projects-list li")
        until(lambda: cyc.inner_text().startswith("Cycle 1/4") and spend_of(spend.inner_text()) > 0, what="HUD restored after reload")
        assert spend_of(spend.inner_text()) == pytest.approx(live_spend)
        until(lambda: pg.page.locator("#live-log-entries .log-row").count() >= 4, what="log rows replayed")
        ids = [e for e in pg.page.locator("#live-log-entries .log-row").evaluate_all("rows => rows.map(r => r.dataset.eventId || '')") if e]
        assert len(ids) == len(set(ids)), f"duplicate SSE rows after reload: {ids}"
        count_text = pg.page.locator("#live-log-count").inner_text()
        assert count_text == f"{pg.page.locator('#live-log-entries .log-row:not(.status-progress)').count()} steps"
        shot(pg, tmp_path, "t2_reloaded")

        rig.gate.set()
        rig.wait_terminal(rid)
        pg.page.locator("#assumptions-card").wait_for(state="visible")
        until(lambda: spend_of(spend.inner_text()) >= live_spend, what="terminal HUD")
        assert "Cycle 1/4" in cyc.inner_text() or "Cycle 2/4" in cyc.inner_text()
        ids = [e for e in pg.page.locator("#live-log-entries .log-row").evaluate_all("rows => rows.map(r => r.dataset.eventId || '')") if e]
        assert len(ids) == len(set(ids))
        hud = pg.page.evaluate("window.__hud")
        assert hud, "the HUD recorder saw nothing"
        shot(pg, tmp_path, "t2_awaiting")
    finally:
        assert pg.external == [], f"external requests: {pg.external}"
        assert pg.errors == [], f"console / page errors: {pg.errors}"
        pg.close()


def test_t3_ui_pause_and_resume_never_clobbers_the_hud_or_drops_resumed_rows(make_rig: Any, browser: Any, viewport: tuple[int, int], tmp_path: Path) -> None:  # noqa: F811
    rig = make_rig([MIXED_ACID_NETWORK])
    pid = rig.project()
    rig.start(pid)
    assert rig.stage_b_held.wait(30)
    pg = Page(browser, rig.url, viewport)
    try:
        pg.page.add_init_script(HUD_RECORDER)
        pg.page.reload()
        pg.page.wait_for_selector("#projects-list li")
        pg.select(pid)
        cyc, spend = pg.page.locator("#telemetry-cycles"), pg.page.locator("#telemetry-spend")
        until(lambda: cyc.inner_text().startswith("Cycle 1/4") and spend_of(spend.inner_text()) > 0, what="live HUD")
        pg.page.locator("#stop-run-btn").click()
        rig.gate.set()
        pg.page.locator("#resume-run-btn").wait_for(state="visible")
        paused_spend = spend_of(spend.inner_text())
        assert paused_spend > 0 and cyc.inner_text().startswith("Cycle 1/4")  # every terminal handler writes the HUD
        first_ids = pg.page.locator("#live-log-entries .log-row").evaluate_all("rows => rows.map(r => r.dataset.eventId || '')")
        n_before = pg.page.locator("#live-log-entries .log-row").count()
        shot(pg, tmp_path, "t3_paused")

        mark = len(pg.page.evaluate("window.__hud"))
        pg.page.locator("#resume-run-btn").click()
        pg.page.locator("#assumptions-card").wait_for(state="visible")
        after = pg.page.evaluate(f"window.__hud.slice({mark})")
        assert after, "no HUD update was observed after Resume"
        for cycle_text, spend_text in after:  # the resumed run restores the ledger spend; it must never flash Cycle 0 / $0.0000
            assert spend_of(spend_text) >= paused_spend - 1e-9, f"HUD regressed to {spend_text} after resume"
            assert not cycle_text.startswith("Cycle 0"), f"HUD regressed to {cycle_text} after resume"
        # run B's events restart at id 1; each is a row of its own (de-dup is scoped by run), none is silently dropped
        rows = pg.page.locator("#live-log-entries .log-row").evaluate_all("rows => rows.map(r => r.dataset.eventId || '')")
        assert len(rows) > n_before
        shared = set(first_ids) & set(rows[n_before:])
        assert shared, f"expected resumed events to reuse ids {first_ids}; saw {rows[n_before:]}"
        shot(pg, tmp_path, "t3_resumed")
    finally:
        assert pg.external == [], f"external requests: {pg.external}"
        assert pg.errors == [], f"console / page errors: {pg.errors}"
        pg.close()


def test_t2_project_switch_closes_the_previous_stream_and_resets_the_hud(make_rig: Any, browser: Any, tmp_path: Path) -> None:  # noqa: F811
    rig = make_rig([MIXED_ACID_NETWORK])
    p_run = rig.project("Running project")
    p_idle = rig.project("Idle draft")
    rid = rig.start(p_run)
    assert rig.stage_b_held.wait(30)
    pg = Page(browser, rig.url, VIEWPORTS[1])
    try:
        pg.select(p_run)
        cyc, spend = pg.page.locator("#telemetry-cycles"), pg.page.locator("#telemetry-spend")
        until(lambda: cyc.inner_text().startswith("Cycle 1/4") and spend_of(spend.inner_text()) > 0, what="live HUD")
        pg.select(p_idle)  # a draft with no run: the HUD must not keep showing the other project's cycle / spend
        until(lambda: cyc.inner_text().startswith("Cycle 0") and spend_of(spend.inner_text()) == 0.0, what="HUD reset on switch")
        rig.gate.set()
        rig.wait_terminal(rid)
        pg.page.wait_for_timeout(500)
        assert cyc.inner_text().startswith("Cycle 0"), "the previous project's late events leaked into the HUD of the selected project"
        pg.select(p_run)  # coming back shows the real numbers of that project
        until(lambda: spend_of(spend.inner_text()) > 0, what="HUD restored on return")
    finally:
        assert pg.external == [] and pg.errors == [], (pg.external, pg.errors)
        pg.close()
