"""Regression tests for the release-readiness audit fixes R-02 .. R-14 (R-01 lives in test_m2_integrity.py)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from biofax_agent.cli import main as cli_main
from biofax_agent.storage.state_db import StateDB
from tests.support_llm import ETHANOL_ONLY_NETWORK, MIXED_ACID_NETWORK, UNBALANCED_NETWORK
from tests.test_live_run_pipeline import Harness
from tests.test_task_composer_api import PLAN_REQ, _harness, _spec

pytestmark = pytest.mark.usefixtures("native_runtime")


# --------------------------------------------------------------------------------------------------- R-02
def test_r02_certifying_cycle_cost_survives_the_assumptions_pause(tmp_path: Any) -> None:
    """Every real run pauses at AWAITING_ASSUMPTIONS and replays the settled candidate: the certifying cycle must still record the
    spend it actually settled (never $0.00000), and the per-cycle costs must add up to the SQLite ledger exactly."""
    h = Harness(tmp_path, [ETHANOL_ONLY_NETWORK, UNBALANCED_NETWORK, MIXED_ACID_NETWORK])
    pid = h.project()
    body = h.run(pid)
    final = h.wait(body["run_id"])
    assert final["status"] == "RUN_COMPLETED" and final["result"]["verdict"] == "CERTIFIED_FEASIBLE"
    pdir = h.pdir(pid)
    res = json.loads((pdir / "run_results.json").read_text(encoding="utf-8"))
    with StateDB(pdir / "state.db") as db:
        settled = db.billing_total_usd()
    assert settled > 0
    costs = [c["cost_usd"] for c in res["cycle_log"]]
    assert len(costs) == 3 and all(c > 0 for c in costs), costs  # the certifying (replayed) cycle is non-zero
    assert sum(costs) == pytest.approx(settled, abs=1e-6)
    assert res["spent_usd"] == pytest.approx(settled, abs=1e-6)
    cert = res["cycle_log"][-1]
    assert cert["status"] == "CERTIFIED"
    dossier = (pdir / "PATHWAY_DOSSIER.md").read_text(encoding="utf-8")
    progress = (pdir / "PROGRESS_LOG.md").read_text(encoding="utf-8")
    line = f"(${cert['cost_usd']:.5f})"
    assert f"CERTIFIED** at Evaluate {line}" in dossier and "($0.00000)" not in dossier
    assert line in progress
    ask = h.client.post("/api/v1/intents", json={"mode": "ask", "directive": f"@project:{pid} cycle log"}).json()
    assert sum(c["cost_usd"] for c in ask["answer"]["cycle_log"]) == pytest.approx(settled, abs=1e-6)
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["ok"] is True  # sealed schema unchanged: the audit still passes


def test_r02_old_checkpoints_without_carry_still_resume(tmp_path: Any) -> None:
    """A checkpoint written before the fix has no `carry_usd`: resuming must default to 0 rather than fail."""
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    r = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.75, "assumptions_approved": True}).json()
    paused = h.wait(r["run_id"])
    assert paused["status"] == "AWAITING_ASSUMPTIONS"
    conn = sqlite3.connect(h.pdir(pid) / "state.db")
    rows = conn.execute("SELECT rowid, payload_jcs FROM checkpoints").fetchall()
    for rid, raw in rows:
        payload = json.loads(raw)
        payload.get("resume_state", {}).pop("carry_usd", None)
        conn.execute("UPDATE checkpoints SET payload_jcs=? WHERE rowid=?", (json.dumps(payload), rid))
    conn.commit()
    conn.close()
    st = h.wait(h.approve(r["run_id"], paused))
    assert st["status"] == "RUN_COMPLETED"


# --------------------------------------------------------------------------------------------------- R-03

REPO = Path(__file__).resolve().parent.parent


def test_r03_packaged_pricing_equals_repo_root_copy() -> None:
    pkg, root = REPO / "biofax_agent" / "pricing.json", REPO / "pricing.json"
    assert pkg.is_file() and root.is_file()
    assert pkg.read_bytes() == root.read_bytes(), "biofax_agent/pricing.json (canonical, packaged) and the repo-root copy must stay identical"


def test_r03_default_pricing_resolution_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from biofax_agent.control.deepseek_provider import (
        PRICING_ENV_VAR,
        default_pricing_path,
        load_deepseek_pricing,
    )

    monkeypatch.delenv(PRICING_ENV_VAR, raising=False)
    packaged = default_pricing_path()
    assert packaged.name == "pricing.json" and packaged.parent.name == "biofax_agent" and packaged.is_file()
    custom = tmp_path / "p.json"
    shutil.copy(packaged, custom)
    monkeypatch.setenv(PRICING_ENV_VAR, str(custom))
    assert default_pricing_path() == custom
    assert load_deepseek_pricing()[0].startswith("https://")  # env override is honoured when --pricing is not given
    other = tmp_path / "explicit.json"
    shutil.copy(packaged, other)
    monkeypatch.setenv(PRICING_ENV_VAR, str(tmp_path / "missing.json"))
    assert load_deepseek_pricing(other)[0].startswith("https://")  # an explicit --pricing path always wins over the env var


def test_r03_non_editable_wheel_install_is_ready_without_a_pricing_flag(tmp_path: Path) -> None:
    """Build a real wheel, install it (no deps, no editable link) into a scratch site dir and ask /api/v1/capabilities from a
    non-repo cwd with only the provider key set: pricing must resolve from the installed package (never PRICING_INVALID)."""
    src = tmp_path / "src"
    shutil.copytree(REPO, src, ignore=shutil.ignore_patterns(".git", "target", "__pycache__", "*.egg-info", ".pytest_cache", ".ruff_cache", "build", "dist", ".venv"))
    whl_dir = tmp_path / "wheel"
    r = subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-q", "-w", str(whl_dir), str(src)],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0 and "No module named" in (r.stderr + r.stdout):
        pytest.skip("setuptools/wheel not available for an offline wheel build")
    assert r.returncode == 0, r.stderr[-1500:]
    whl = next(whl_dir.glob("*.whl"))
    site = tmp_path / "site"
    inst = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "-q", "--target", str(site), str(whl)], capture_output=True, text=True, timeout=300)
    assert inst.returncode == 0, inst.stderr[-1500:]
    assert (site / "biofax_agent" / "pricing.json").is_file()
    code = (
        "import json,sys,biofax_agent;from fastapi.testclient import TestClient;"
        "from biofax_agent.web.app import create_app;from biofax_agent.service.run_manager import LiveConfig;"
        "assert biofax_agent.__file__.startswith(sys.argv[1]), biofax_agent.__file__;"
        "c=TestClient(create_app(projects_dir=sys.argv[2],live=LiveConfig(provider='deepseek')));"
        "print(json.dumps(c.get('/api/v1/capabilities').json()['live']))"
    )
    env = {**os.environ, "PYTHONPATH": str(site), "DEEPSEEK_API_KEY": "sk-test-not-a-real-key"}
    env.pop("BIOFAX_PRICING_FILE", None)
    out = subprocess.run([sys.executable, "-c", code, str(site), str(tmp_path / "projects")], cwd="/tmp", env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-1500:]
    live = json.loads(out.stdout.strip().splitlines()[-1])
    assert "PRICING_INVALID" not in json.dumps(live), live


# --------------------------------------------------------------------------------------------------- R-05 / R-14

IMPOSSIBLE = {"prod_min": 500.0, "feedstock": "D-Glucose (10 mmol/gDW/h)"}


def _no_dirs(h: Harness) -> bool:
    return not list(h.projects.glob("proj_*")) and not (h.projects / ".planner").exists() and not (h.projects / ".plans").exists()


def test_r05_carbon_impossible_yield_is_refused_422_on_projects_plan_and_runs(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    r = h.client.post("/api/v1/projects", json=_spec(**IMPOSSIBLE))
    assert r.status_code == 422 and r.json()["error"] == "REFUSED_IMPOSSIBLE", r.text
    p = h.client.post("/api/v1/plan", json={**PLAN_REQ, **IMPOSSIBLE})
    assert p.status_code == 422 and p.json()["error"] == "REFUSED_IMPOSSIBLE", p.text
    assert h.providers == [] and _no_dirs(h)  # $0.00: no provider was ever built, nothing was written
    # the synchronous start_run gate still holds for a project whose stored meta is impossible (e.g. an old project)
    ok = h.client.post("/api/v1/projects", json=_spec()).json()["project_id"]
    meta_p = h.projects / ok / "project_meta.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    meta["prod_min"] = 500.0
    meta_p.write_text(json.dumps(meta), encoding="utf-8")
    run = h.client.post("/api/v1/runs", json={"project_id": ok, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert run.status_code == 422 and run.json()["error"] == "REFUSED_IMPOSSIBLE"
    assert h.providers == []


@pytest.mark.parametrize("chassis", ["yeast_Yeast9", "cell_free_ecoli"])
def test_r05_explicit_growth_floor_on_a_non_gam_chassis_is_refused_before_the_planner_call(tmp_path: Path, chassis: str) -> None:
    h = _harness(tmp_path)
    r = h.client.post("/api/v1/plan", json={**PLAN_REQ, "chassis_profile": chassis, "mu_min": 0.2})
    assert r.status_code == 422 and r.json()["error"] == "GROWTH_MODEL_UNAVAILABLE", r.text
    assert h.providers == [] and _no_dirs(h)
    # omitted or zero mu_min keeps planning cleanly on the same chassis
    req0 = {k: v for k, v in PLAN_REQ.items() if k != "mu_min"}
    ok = h.client.post("/api/v1/plan", json={**req0, "chassis_profile": chassis})
    assert ok.status_code == 200 and ok.json()["status"] == "PLAN_READY", ok.text
    assert ok.json()["fields"]["physiological_constraints"]["mu_min"] == 0.0
    zero = h.client.post("/api/v1/plan", json={**PLAN_REQ, "chassis_profile": chassis, "mu_min": 0})
    assert zero.status_code == 200 and zero.json()["status"] == "PLAN_READY", zero.text


def test_r05_planner_proposing_an_impossible_plan_never_yields_a_digest(tmp_path: Path) -> None:
    """The user typed no numbers; the planner proposes a product flux the feedstock cannot carry: refused, no digest, no ledger file."""
    h = _harness(tmp_path, min_product_flux=500.0)
    req = {k: v for k, v in PLAN_REQ.items() if k not in ("prod_min", "feedstock")}
    r = h.client.post("/api/v1/plan", json=req)
    assert r.status_code == 422 and r.json()["error"] == "REFUSED_IMPOSSIBLE", r.text
    assert "no assumptions digest was issued" in r.json()["detail"]
    assert not (h.projects / ".plans").exists()


def test_r14_biofax_run_refuses_an_impossible_yield_before_creating_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)  # pack-only refusals need no key
    ws = tmp_path / "ws_impossible"
    res = CliRunner().invoke(cli_main, ["run", "--workspace", str(ws), "--provider", "deepseek", "--prod-min", "500"])
    assert res.exit_code == 3, res.output
    assert "REFUSED_IMPOSSIBLE" in res.output and not ws.exists()
    ws2 = tmp_path / "ws_growth"
    res2 = CliRunner().invoke(cli_main, ["run", "--workspace", str(ws2), "--provider", "deepseek", "--chassis-profile", "cell_free_ecoli", "--mu-min", "0.2"])
    assert res2.exit_code == 3 and "GROWTH_MODEL_UNAVAILABLE" in res2.output and not ws2.exists()
    ws3 = tmp_path / "ws_beam"
    res3 = CliRunner().invoke(cli_main, ["run", "--workspace", str(ws3), "--provider", "deepseek", "--directive", "Design a structural steel I-beam"])
    assert res3.exit_code == 3 and not ws3.exists()


# --------------------------------------------------------------------------------------------------- R-13
def test_r13_crash_recovery_worst_case_booking_is_disclosed_on_run_failed(tmp_path: Path) -> None:
    from biofax_agent.governance.budget_governor import BudgetGovernor
    from biofax_agent.service.sse_v2 import SSEEventBroker

    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    rid = "run_crash0001"
    pdir = h.pdir(pid)
    meta_p = pdir / "project_meta.json"
    meta_p.write_text(json.dumps({**json.loads(meta_p.read_text(encoding="utf-8")), "status": "RUNNING", "last_run_id": rid}), encoding="utf-8")
    db = StateDB(pdir / "state.db")
    gov = BudgetGovernor(db, cap_usd=1.0)
    assert gov.hold(0.20, role="SEARCH", tier="deepseek-v4-pro", cycle=1)  # kill -9 before settle: the hold stays open
    db.close()
    SSEEventBroker(h.projects / ".events").publish(rid, "run_started", {"run_id": rid})
    st = h.client.get(f"/api/v1/runs/{rid}").json()
    assert st["status"] == "RUN_FAILED" and st["result"]["code"] == "RUN_INTERRUPTED"
    res = st["result"]
    assert res["worst_case_reconciled_usd"] == pytest.approx(0.20) and res["spent_usd"] == pytest.approx(0.20)
    assert "worst-case" in res["spend_note"] and "conservative" in res["spend_note"]
    proj = h.client.get(f"/api/v1/projects/{pid}").json()
    assert proj["status"] == "RUN_FAILED" and proj["error"]["worst_case_reconciled_usd"] == pytest.approx(0.20)  # a reload shows it too
    # a clean run's failure carries no such field (the note appears only when the ledger really holds a worst-case booking)
    pid2 = h.project()
    assert "spend_note" not in (h.client.get(f"/api/v1/projects/{pid2}").json().get("error") or {})


# --------------------------------------------------------------------------------------------------- R-10
def test_r10_in_app_simulator_args_error_matches_the_standalones_without_a_code_prefix(tmp_path: Path) -> None:
    """In-app, Python, Rust and C++20 all answer `BAD_REQUEST` / `args must be an object`; the code is never repeated in the text."""
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    for bad in ([], "x", 0):
        r = h.client.post(f"/api/v1/projects/{pid}/simulator/run", json={"function": "probe", "args": bad})
        assert r.status_code == 400, r.text
        body = r.json()
        assert body["error"] == "BAD_REQUEST" and body["detail"] == "args must be an object", body
    # a plain (uncoded) validation message is still returned whole
    r = h.client.post("/api/v1/projects", json={"name": "x", "directive": ""})
    assert r.status_code == 400 and not r.json()["detail"].startswith("BAD_REQUEST")
    root = Path(__file__).resolve().parents[1] / "biofax_agent" / "sim"
    assert 'SimError("BAD_REQUEST", "args must be an object")' in (root / "sim_core.py").read_text(encoding="utf-8")
    assert '"BAD_REQUEST", "args must be an object"' in (root / "templates" / "standalone_sim.cpp").read_text(encoding="utf-8")
    assert '"BAD_REQUEST", "args must be an object"' in (root / "templates" / "standalone_main.rs").read_text(encoding="utf-8")


def test_r10_audit_exit_codes_are_consistent_across_cli_service_and_readme(tmp_path: Path) -> None:
    """Exit 6 is a cryptographic mismatch or a removed sealed member of an existing run; an absent workspace or a run with nothing
    sealed yet is exit 1 ("nothing to audit"). The service verdict, the CLI and the README table must say the same."""
    from biofax_agent.schemas.exit_codes import BiofaxExitCode
    from biofax_agent.service.audit import audit_workspace

    ghost = tmp_path / "ghost"
    r = CliRunner().invoke(cli_main, ["audit", "--workspace", str(ghost)])
    assert r.exit_code == int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR) and "NOTHING TO AUDIT" in r.output and not ghost.exists()
    empty = tmp_path / "empty"
    empty.mkdir()
    res = audit_workspace(empty)
    assert res["kind"] == "missing" and res["exit_code"] == 1
    assert CliRunner().invoke(cli_main, ["audit", "--workspace", str(empty)]).exit_code == 1

    h = Harness(tmp_path / "h", [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    pdir = h.pdir(pid)
    assert CliRunner().invoke(cli_main, ["audit", "--workspace", str(pdir)]).exit_code == 0
    # a sealed member removed from an existing run is tamper, with the same exit code from the service, the API and the CLI
    cp = tmp_path / "removed"
    shutil.copytree(pdir, cp)
    (cp / "PATHWAY_DOSSIER.md").unlink()
    res = audit_workspace(cp)
    assert res["ok"] is False and res["kind"] == "tamper" and res["exit_code"] == 6
    out = CliRunner().invoke(cli_main, ["audit", "--workspace", str(cp)])
    assert out.exit_code == 6 and "TAMPER" in out.output

    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    table = readme[readme.index("| Exit Code | Name |"):].split("\n\n", 1)[0]
    row6 = next(ln for ln in table.splitlines() if ln.startswith("| `6`"))
    assert "removed" in row6 and "absent" in row6
    assert "nothing to audit" in next(ln for ln in table.splitlines() if ln.startswith("| `1`"))


def test_r10_readme_documents_the_http_download_versus_cli_compile_difference_and_stays_clean() -> None:
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    para = next(p for p in readme.split("\n\n") if "/simulator/download/{lang}" in p and "export-sim" in p)
    assert "409 SIM_TARGET_NOT_BUILT" in para and "compiles the target on demand" in para and "exits `0`" in para
    import re as _re

    assert not _re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", readme.replace("\u2502", "").replace("\u251c", "").replace("\u2514", ""))  # zero emojis
    assert "\\(" not in readme and "\\[" not in readme and "$$" not in readme  # zero raw LaTeX math delimiters


# --------------------------------------------------------------------------------------------------- R-11
def test_r11_iterate_directive_contradicting_inherited_bounds_returns_structured_warnings(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    parent = h.client.get(f"/api/v1/projects/{pid}").json()
    mu, prod = parent["mu_min"], parent["prod_min"]
    r = h.client.post("/api/v1/intents", json={"mode": "iterate", "directive": f"@project:{pid} Raise the growth rate to 0.25 and set uptake 15 with min product flux 3.5"}).json()
    assert r["mode"] == "iterate" and r["project"]["mu_min"] == mu  # nothing was silently changed or blocked
    fields = {w["field"]: w for w in r["warnings"]}
    assert set(fields) == {"mu_min", "uptake_max", "prod_min"}, r["warnings"]
    assert fields["mu_min"]["inherited"] == mu and fields["mu_min"]["directive_value"] == 0.25
    assert fields["uptake_max"]["directive_value"] == 15 and fields["prod_min"]["directive_value"] == 3.5
    assert all(w["code"] == "ITERATE_INHERITED_BOUND_CONTRADICTION" and "inherits" in w["message"] for w in r["warnings"])
    # a directive that restates the inherited numbers (or states none) warns about nothing
    same = h.client.post("/api/v1/intents", json={"mode": "iterate", "directive": f"@project:{pid} keep mu_min={mu:g} and try fewer by-products"}).json()
    assert same["warnings"] == []
    none = h.client.post("/api/v1/intents", json={"mode": "iterate", "directive": f"@project:{pid}"}).json()
    assert none["warnings"] == [] and none["project"]["directive"] == parent["directive"]
    assert prod is not None


def test_r11_contradiction_detector_is_deterministic_and_conservative() -> None:
    from biofax_agent.service.project_service import iterate_contradictions

    inh = {"mu_min": 0.2, "uptake_max": 10.0, "prod_min": 1.0}
    assert iterate_contradictions("growth rate to 0.25", inh)[0]["field"] == "mu_min"
    assert iterate_contradictions("mu_min=0.25", inh)[0]["directive_value"] == 0.25
    assert iterate_contradictions("uptake 15", inh)[0]["field"] == "uptake_max"
    assert iterate_contradictions("mu_min 0.2, uptake 10, prod_min 1", inh) == []
    assert iterate_contradictions("try a different pathway with fewer by-products", inh) == []
    assert iterate_contradictions("", inh) == [] and iterate_contradictions("uptake 15", {}) == []


def test_r11_ui_renders_an_amber_iterate_warning_block() -> None:
    root = Path(__file__).resolve().parents[1] / "biofax_agent" / "static"
    js, html, css = ((root / n).read_text(encoding="utf-8") for n in ("app.js", "index.html", "styles.css"))
    assert 'id="iterate-warning"' in html and ".iterate-warning" in css and "showIterateWarnings(res.warnings" in js
    assert "textContent" in js[js.index("function showIterateWarnings"):][:700]  # server text is never injected as HTML
