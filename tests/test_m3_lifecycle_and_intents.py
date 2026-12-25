"""Milestone-3 regression tests: stop/resume, orphaned-run SSE, assumptions gate, @project intents, ledger indexing."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from biofax_agent.cli import main as cli_main
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.service.sse_v2 import SSEEventBroker
from biofax_agent.storage.state_db import StateDB
from biofax_agent.web.app import create_app
from tests.support_llm import ETHANOL_ONLY_NETWORK, MIXED_ACID_NETWORK, UNBALANCED_NETWORK, ScriptedProvider
from tests.test_live_run_pipeline import SPEC, Harness

pytestmark = pytest.mark.usefixtures("native_runtime")


class Gated(ScriptedProvider):
    """Blocks inside the first proposal until released, so a stop can be requested mid-flight."""

    gate = threading.Event()
    entered = threading.Event()
    shared: list[dict[str, Any]] = []  # one proposal queue across the original run and its resume

    def two_stage_json(self, **kw: Any):  # type: ignore[override]
        Gated.entered.set()
        Gated.gate.wait(10)
        self.proposals = [Gated.shared.pop(0)] if Gated.shared else []
        return super().two_stage_json(**kw)


def _gated_client(tmp_path: Path, proposals: list[dict[str, Any]]) -> tuple[TestClient, list[Gated]]:
    Gated.gate, Gated.entered = threading.Event(), threading.Event()
    Gated.shared = list(proposals)
    made: list[Gated] = []

    def factory(gov: Any) -> Gated:
        p = Gated(gov, proposals)
        made.append(p)
        return p

    return TestClient(create_app(projects_dir=tmp_path / "p", max_run_usd=5.0, live=LiveConfig(provider_factory=factory))), made


def _wait(client: TestClient, run_id: str, timeout: float = 30.0) -> dict[str, Any]:
    end = time.time() + timeout
    while time.time() < end:
        st = client.get(f"/api/v1/runs/{run_id}").json()
        if st["status"] != "RUNNING":
            return st
        time.sleep(0.05)
    raise AssertionError("run did not settle")


def test_stop_then_resume_continues_from_checkpoint_without_rebuying(tmp_path: Path) -> None:
    client, made = _gated_client(tmp_path, [ETHANOL_ONLY_NETWORK, MIXED_ACID_NETWORK])
    pid = client.post("/api/v1/projects", json=SPEC).json()["project_id"]
    run = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.75, "assumptions_approved": True}).json()
    assert Gated.entered.wait(10)
    stop = client.post(f"/api/v1/runs/{run['run_id']}/stop")
    assert stop.status_code == 202 and stop.json()["status"] == "STOPPING"
    Gated.gate.set()
    paused = _wait(client, run["run_id"])
    assert paused["status"] == "RUN_PAUSED" and paused["result"]["resumable"] is True
    assert client.get(f"/api/v1/projects/{pid}").json()["status"] == "RUN_PAUSED"
    calls_before = sum(len(p.calls) for p in made)
    spent_paused = paused["result"]["spent_usd"]
    res = client.post(f"/api/v1/runs/{run['run_id']}/resume")
    assert res.status_code == 200 and res.json()["resumed_from"] == run["run_id"]
    st = _wait(client, res.json()["run_id"])
    if st["status"] == "AWAITING_ASSUMPTIONS":
        ap = client.post(f"/api/v1/runs/{res.json()['run_id']}/approve", json={"assumptions_digest": st["result"]["digest"]})
        st = _wait(client, ap.json()["run_id"])
    assert st["status"] == "RUN_COMPLETED" and st["result"]["verdict"] == "CERTIFIED_FEASIBLE"
    # the candidate parked at the stop was re-evaluated for free (replay) and the 2nd proposal bought exactly once
    assert sum(len(p.calls) for p in made) == calls_before + 1
    assert st["result"]["spent_usd"] >= spent_paused


def test_resume_of_a_finished_run_is_refused_and_stop_of_idle_run_conflicts(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    rid = h.run(pid)["run_id"]
    assert h.client.post(f"/api/v1/runs/{rid}/stop").status_code == 409
    assert h.client.post(f"/api/v1/runs/{rid}/resume").status_code == 409
    assert h.client.post("/api/v1/runs/run_nope/stop").status_code == 404


def test_cli_resume_replays_real_checkpoint_not_just_prints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, [ETHANOL_ONLY_NETWORK, UNBALANCED_NETWORK])  # never certifies: leaves a refuted checkpoint behind
    pid = h.project(max_cycles=2)
    h.run(pid, approve=False)
    pdir = h.pdir(pid)
    with StateDB(pdir / "state.db") as db:
        cp = db.latest_checkpoint()
    assert cp is not None and "resume_state" in cp["payload"]
    ghost = tmp_path / "ghost"
    r = CliRunner().invoke(cli_main, ["resume", "--workspace", str(ghost)])
    assert r.exit_code != 0 and not ghost.exists()
    # all cycles consumed -> honest "nothing to resume" (non-zero), never a fake "Resumed cycle=0"
    r = CliRunner().invoke(cli_main, ["resume", "--workspace", str(pdir)])
    assert r.exit_code != 0 and "Resumed cycle" not in r.output


def test_orphaned_run_sse_terminates_with_run_failed_and_stream_ends(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    rid = "run_orphan0001"
    pdir = h.pdir(pid)
    meta_p = pdir / "project_meta.json"
    meta = json.loads(meta_p.read_text())
    meta.update(status="RUNNING", last_run_id=rid)
    meta_p.write_text(json.dumps(meta))
    # a crashed server left a started run behind: events exist, no terminal, no worker
    broker_dir = h.projects / ".events"
    broker = SSEEventBroker(broker_dir)
    broker.publish(rid, "run_started", {"run_id": rid})
    broker.publish(rid, "step_log", {"stage": "Propose", "status": "active", "message": "x", "cycle": 1})
    with h.client.stream("GET", f"/api/v1/runs/{rid}/events") as resp:
        body = "".join(resp.iter_text())
    assert "event: run_failed" in body and "RUN_INTERRUPTED" in body
    assert h.client.get(f"/api/v1/projects/{pid}").json()["status"] == "RUN_FAILED"
    again = h.events(rid)
    assert [e[1] for e in again].count("run_failed") == 1  # exactly-once terminal, replay is stable


# ---------------------------------------------------------------------------------- assumptions gate
def test_plan_digest_is_required_and_enforced_server_side(tmp_path: Path) -> None:
    plan_payload = {"feedstock": "glc__D_c", "target_product": "etoh_c", "aeration_regime": "anaerobic_batch",
                    "feedstock_uptake_max": 10, "mu_min": 0.2, "min_product_flux": 1.0, "notes": "x"}
    h = Harness(tmp_path, [MIXED_ACID_NETWORK], fast_payload=plan_payload)
    plan = h.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "anaerobic glucose to ethanol"}).json()
    digest = plan["assumptions_digest"]
    assert len(digest) == 64
    bad = h.client.post("/api/v1/projects", json={**SPEC, "assumptions_digest": "0" * 64})
    assert bad.status_code == 409 and bad.json()["error"] == "ASSUMPTIONS_DIGEST_MISMATCH"
    pid = h.client.post("/api/v1/projects", json={**SPEC, "assumptions_digest": digest}).json()["project_id"]
    body = {"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True}
    assert h.client.post("/api/v1/runs", json=body).status_code == 400  # digest missing
    mism = h.client.post("/api/v1/runs", json={**body, "assumptions_digest": "f" * 64})
    assert mism.status_code == 409 and mism.json()["error"] == "ASSUMPTIONS_DIGEST_MISMATCH"
    assert h.client.post("/api/v1/runs", json={**body, "assumptions_digest": digest}).status_code == 200


def test_inferred_priors_pause_block_certification_then_approve_certifies(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    r = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.75, "assumptions_approved": True}).json()
    st = h.wait(r["run_id"])
    assert st["status"] == "AWAITING_ASSUMPTIONS"
    awaiting = st["result"]
    assert awaiting["assumptions"] and all(a["source_tier"] == "LLM_INFERRED" for a in awaiting["assumptions"])
    ev = [e[1] for e in h.events(r["run_id"])]
    assert ev[-1] == "awaiting_assumptions" and "run_completed" not in ev
    proj = h.client.get(f"/api/v1/projects/{pid}").json()
    assert proj["status"] == "AWAITING_ASSUMPTIONS" and proj["dossier_md"] == "" and "results" not in proj  # nothing certified
    assert h.client.get(f"/api/v1/projects/{pid}/export/sbml").status_code == 404
    # negative checks: missing / wrong digest
    assert h.client.post(f"/api/v1/runs/{r['run_id']}/approve", json={}).status_code == 400
    wrong = h.client.post(f"/api/v1/runs/{r['run_id']}/approve", json={"assumptions_digest": "a" * 64})
    assert wrong.status_code == 409
    assert h.client.post(f"/api/v1/runs/{r['run_id']}/resume").status_code == 409  # approval is required, not a bare resume
    final = h.wait(h.approve(r["run_id"], st))
    assert final["status"] == "RUN_COMPLETED" and final["result"]["verdict"] == "CERTIFIED_FEASIBLE"
    dossier = h.client.get(f"/api/v1/projects/{pid}").json()["dossier_md"]
    assert "CERTIFIED_FEASIBLE" in dossier


# ------------------------------------------------------------------------------------ @project intents
def test_iterate_creates_linked_child_inheriting_locks_and_refutations(tmp_path: Path) -> None:
    h = Harness(tmp_path, [ETHANOL_ONLY_NETWORK, MIXED_ACID_NETWORK, MIXED_ACID_NETWORK])
    parent = h.project(max_cycles=2)
    h.run(parent)
    r = h.client.post("/api/v1/intents", json={"mode": "iterate", "directive": f"@project:{parent} tighten the anaerobic ethanol route"})
    assert r.status_code == 200, r.text
    body = r.json()
    child = body["project"]
    assert child["parent_project_id"] == parent and child["project_id"] != parent
    p_meta = h.client.get(f"/api/v1/projects/{parent}").json()
    for k in ("chassis_profile", "feedstock", "target_product", "mu_min", "prod_min", "aeration_regime"):
        assert child[k] == p_meta[k]  # locked requirements are inherited, not re-entered
    assert body["inherited_refutations"] >= 1 and body["cost_usd"] == 0.0
    assert (h.pdir(child["project_id"]) / "inherited_knowledge.json").exists()


def test_ask_is_read_only_zero_token_and_unknown_tag_is_404(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    before = {p.name: p.stat().st_mtime_ns for p in h.pdir(pid).rglob("*") if p.is_file()}
    n_providers = len(h.providers)
    r = h.client.post("/api/v1/intents", json={"mode": "ask", "directive": f"@project:{pid} which refutations and facts?"})
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "ask" and body["cost_usd"] == 0.0 and body["read_only"] is True
    assert body["answer"]["verdict"] == "CERTIFIED_FEASIBLE" and body["answer"]["verified_facts"]
    after = {p.name: p.stat().st_mtime_ns for p in h.pdir(pid).rglob("*") if p.is_file()}
    assert before == after and len(h.providers) == n_providers  # nothing written, no provider constructed
    assert h.client.post("/api/v1/intents", json={"mode": "ask", "directive": "@project:proj_nope_000000 hi"}).status_code == 404
    assert h.client.post("/api/v1/intents", json={"mode": "iterate", "directive": "no tag here"}).status_code == 400


# ---------------------------------------------------------------------------------- ledger indexing
def test_refutation_cert_ids_are_one_based_and_billing_cycle_is_the_cegis_cycle(tmp_path: Path) -> None:
    h = Harness(tmp_path, [ETHANOL_ONLY_NETWORK, UNBALANCED_NETWORK, MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    with StateDB(h.pdir(pid) / "state.db") as db:
        ids = [r["cert_id"] for r in db.list_refutations()]
        rows = [json.loads(r["payload_jcs"]) for r in db._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq")]  # noqa: SLF001
    assert ids and all(i.startswith("cert_c") for i in ids) and "cert_c0" not in ids and "cert_c1" in ids
    assert sorted({r["cycle"] for r in rows if r.get("settled")}) == [1, 2, 3]


# ------------------------------------------------------------------------- UI contract (zero-bundler, no inline script)
APP_JS = Path(__file__).resolve().parents[1] / "biofax_agent" / "static" / "app.js"
INDEX_HTML = Path(__file__).resolve().parents[1] / "biofax_agent" / "static" / "index.html"


def test_slash_commands_parse_probe_args_and_honor_export_modes() -> None:
    js = APP_JS.read_text(encoding="utf-8")
    assert "function parseProbeArgs" in js and "is not a number" in js and "unknown probe parameter" in js
    assert "Zero-token probe executed." not in js  # the old unconditional "executed" message is gone
    assert js.count('downloadExport("export/bundle", "bundle.zip")') <= 1  # not the hard-wired /export behaviour
    for mode in ("sbml", "bundle", "sim", "rust", "cpp20"):
        assert f"{mode}:" in js.split("const EXPORT_MODES", 1)[1].split("};", 1)[0]
    assert "EXPORT MODE ERROR" in js


def test_probe_service_rejects_unknown_and_non_numeric_params() -> None:
    from biofax_agent.service.probe_service import PROBE_PARAMS, run_model_probe

    assert PROBE_PARAMS == {"glucose_uptake", "mu_min"}
    with pytest.raises(ValueError, match="unknown probe parameter"):
        run_model_probe({}, {}, {"bad": "abc"})


def test_ui_wires_reload_reattach_assumptions_and_halted_stage_without_inline_script() -> None:
    js, html = APP_JS.read_text(encoding="utf-8"), INDEX_HTML.read_text(encoding="utf-8")
    assert "sessionStorage" in js and "reattachActiveRun" in js and "biofax.activeRunId" in js
    assert 'addEventListener("awaiting_assumptions"' in js and 'addEventListener("run_paused"' in js
    assert "/approve" in js and "assumptions_digest" in js and "assumptions_approved: true" not in js
    assert "halted" in js  # INCONCLUSIVE/failed runs flag where they stopped instead of completing all 7 stages
    assert "started_at" in js  # elapsed timer derives from the server's authoritative start
    assert 'id="clarification-chips"' in html and 'id="stop-run-btn"' in html and 'id="resume-run-btn"' in html
    import re

    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html) and not re.search(r"\son(click|load|error)\s*=", html)


def test_planner_clarification_chips_are_deterministic_sealed_species(tmp_path: Path) -> None:
    payload = {"feedstock": "glc__D_c", "target_product": "unobtainium", "aeration_regime": "anaerobic_batch",
               "feedstock_uptake_max": 10, "mu_min": 0.2, "min_product_flux": 1.0, "notes": "x"}
    h = Harness(tmp_path, [], fast_payload=payload)
    r = h.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "anaerobic glucose to ethanol"}).json()
    assert r["status"] == "NEEDS_CLARIFICATION"
    opts = r["clarifications"][0]["options"]
    species = set(h.client.get("/api/v1/capabilities").json().get("species", [o["symbol"] for o in opts]))
    assert opts and {o["symbol"] for o in opts} <= species


def test_audit_badge_reserves_rose_for_real_failures() -> None:
    js = APP_JS.read_text(encoding="utf-8")
    assert "NO SEALED RUN YET" in js and "AUDIT: TAMPER DETECTED" in js and 'res.kind === "missing"' in js


def test_unplanned_run_needs_no_client_flag_but_cannot_certify_without_in_run_approval(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    r = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.75})  # no client-asserted approval flag at all
    assert r.status_code == 200
    st = h.wait(r.json()["run_id"])
    assert st["status"] == "AWAITING_ASSUMPTIONS"  # the real gate is the in-run pause, not a client boolean


def test_polling_an_orphaned_run_seals_it_once_and_updates_the_project(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    rid = "run_orphan0002"
    meta_p = h.pdir(pid) / "project_meta.json"
    meta = json.loads(meta_p.read_text())
    meta.update(status="RUNNING", last_run_id=rid)
    meta_p.write_text(json.dumps(meta))
    SSEEventBroker(h.projects / ".events").publish(rid, "run_started", {"run_id": rid})
    st = h.client.get(f"/api/v1/runs/{rid}").json()
    assert st["status"] == "RUN_FAILED" and st["result"]["code"] == "RUN_INTERRUPTED"
    assert h.client.get(f"/api/v1/projects/{pid}").json()["status"] == "RUN_FAILED"  # project no longer claims RUNNING
    assert [e[1] for e in h.events(rid)].count("run_failed") == 1
    assert h.client.get(f"/api/v1/runs/{rid}").json()["status"] == "RUN_FAILED"
