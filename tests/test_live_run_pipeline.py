"""Offline regression tests locking the live-run wiring: no placeholder results, fail-closed behaviour, real artifacts.

The LLM is replaced by `tests/support_llm.ScriptedProvider` (test-only) which still meters priced usage through the
real BudgetGovernor / hash-chained billing ledger; every verifier, solver and writer under test is the production one.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from biofax_agent.cli import main as cli_main
from biofax_agent.control.llm_two_stage import ProviderError, parse_network_proposal
from biofax_agent.data_packs.registry import get_default_loader
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.sim.native_runtime import native_status
from biofax_agent.storage.state_db import StateDB
from biofax_agent.web.app import create_app
from tests.support_llm import ETHANOL_ONLY_NETWORK, MIXED_ACID_NETWORK, UNBALANCED_NETWORK, ScriptedProvider

pytestmark = pytest.mark.usefixtures("native_runtime")

PLACEHOLDER_STRINGS = (
    "Offline DATA_PACKS.lock verified against",
    "Zero TIC/EGC internal cycles detected at Level 3",
    "Delta P_t = +1.00",
    "FERM_OVERALL",
    "Evaluate NADPH-coupled dehydrogenase variant",
)
SPEC = {
    "name": "Anaerobic ethanol",
    "chassis_profile": "ecoli_iML1515",
    "directive": "Verify anaerobic glucose fermentation carbon and redox balance to ethanol",
    "feedstock": "D-Glucose (10.0 mmol/gDW/h)",
    "target_product": "Ethanol (CHEBI:16236)",
    "mu_min": 0.2,
}


class Harness:
    def __init__(self, tmp_path: Path, proposals: list[dict[str, Any]], **provider_kw: Any) -> None:
        self.providers: list[ScriptedProvider] = []
        props = list(proposals)

        def factory(gov: Any) -> ScriptedProvider:
            p = ScriptedProvider(gov, props, **provider_kw)
            self.providers.append(p)
            return p

        live = LiveConfig(provider_factory=factory)
        self.projects = tmp_path / "projects"
        self.client = TestClient(create_app(projects_dir=self.projects, max_run_usd=5.0, live=live))

    def project(self, **over: Any) -> str:
        r = self.client.post("/api/v1/projects", json={**SPEC, **over})
        assert r.status_code == 200, r.text
        return str(r.json()["project_id"])

    def run(self, pid: str, cap: float = 0.75, wait: bool = True, approve: bool = True) -> dict[str, Any]:
        """Start a run. With `approve`, an `awaiting_assumptions` pause is approved with the server digest (explicit user step)."""
        r = self.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": cap, "assumptions_approved": True})
        assert r.status_code == 200, r.text
        body = r.json()
        if wait:
            st = self.wait(body["run_id"])
            if approve and st["status"] == "AWAITING_ASSUMPTIONS":
                ap = self.client.post(f"/api/v1/runs/{body['run_id']}/approve", json={"assumptions_digest": st["result"]["digest"]})
                assert ap.status_code == 200, ap.text
                body = {**body, "paused_run_id": body["run_id"], "run_id": ap.json()["run_id"]}
                self.wait(body["run_id"])
        return body

    def approve(self, run_id: str, status: dict[str, Any]) -> str:
        """Explicit user step: approve the LLM-inferred assumptions the paused run is waiting on; returns the resumed run id."""
        assert status["status"] == "AWAITING_ASSUMPTIONS", status
        ap = self.client.post(f"/api/v1/runs/{run_id}/approve", json={"assumptions_digest": status["result"]["digest"]})
        assert ap.status_code == 200, ap.text
        return str(ap.json()["run_id"])

    def wait(self, run_id: str, timeout: float = 60.0) -> dict[str, Any]:
        end = time.time() + timeout
        while time.time() < end:
            st = self.client.get(f"/api/v1/runs/{run_id}").json()
            if st["status"] != "RUNNING":
                return st
            time.sleep(0.05)
        raise AssertionError("run did not finish")

    def events(self, run_id: str, last: int | None = None) -> list[tuple[int, str, dict[str, Any]]]:
        headers = {"Last-Event-ID": str(last)} if last is not None else {}
        with self.client.stream("GET", f"/api/v1/runs/{run_id}/events", headers=headers) as resp:
            body = "".join(resp.iter_text())
        out = []
        for blk in body.split("\n\n"):
            m = re.search(r"id: (\d+)\nevent: (\w+)\ndata: (.*)", blk)
            if m:
                out.append((int(m.group(1)), m.group(2), json.loads(m.group(3))))
        return out

    def pdir(self, pid: str) -> Path:
        return self.projects / pid


@pytest.fixture()
def repair_harness(tmp_path: Path) -> Harness:
    # cycle 1: infeasible (no ATP-making branch) -> cycle 2: unbalanced -> cycle 3: certified
    return Harness(tmp_path, [ETHANOL_ONLY_NETWORK, UNBALANCED_NETWORK, MIXED_ACID_NETWORK])


# ------------------------------------------------------------------------------------------ real execution
def test_run_is_asynchronous_and_executes_real_cegis_not_placeholders(repair_harness: Harness) -> None:
    h = repair_harness
    pid = h.project()
    t0 = time.time()
    r = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.75, "assumptions_approved": True}).json()
    assert time.time() - t0 < 5.0
    assert r["status"] == "RUNNING" and "verdict" not in r  # the POST no longer returns a canned verdict
    paused = h.wait(r["run_id"])
    assert paused["status"] == "AWAITING_ASSUMPTIONS"  # certification is blocked until the inferred priors are approved
    assert h.client.get(f"/api/v1/projects/{pid}").json().get("dossier_md", "") == ""  # nothing certified yet
    st = h.wait(h.approve(r["run_id"], paused))
    assert st["status"] == "RUN_COMPLETED"
    assert st["result"]["verdict"] == "CERTIFIED_FEASIBLE"
    assert st["result"]["cycles"] == 3  # two genuine refutations, then a certified repair
    assert st["result"]["spent_usd"] > 0.0
    assert sum(len(p.calls) for p in h.providers) == 3  # consulted once per cycle; the approval replay buys nothing

    proj = h.client.get(f"/api/v1/projects/{pid}").json()
    dossier = proj["dossier_md"]
    for bad in PLACEHOLDER_STRINGS:
        assert bad not in dossier and bad not in proj["metabolic_spec_md"]
    assert "Rust runtime" in dossier and "32 deterministic uptake points" in dossier
    assert "CEGIS History" in dossier and "FarkasCertificate" in dossier  # real refutation evidence
    assert "REFUTED" in dossier
    res = proj["results"]
    assert res["parity"]["n_points"] == 32 and res["parity"]["max_abs_err"] < 1e-6
    assert [g["passed"] for g in res["gates"]] == [True] * 8
    assert proj["pareto_points"] and all(p["v_prod"] > 0 for p in proj["pareto_points"])
    # unsealed spec reflects the run and stays unsealed
    assert "UNSEALED" in proj["metabolic_spec_md"] and "BLAKE3_0x16" not in proj["metabolic_spec_md"]


def test_sse_stream_is_incremental_deduplicated_and_replayable(repair_harness: Harness) -> None:
    h = repair_harness
    rid = h.run(h.project())["run_id"]
    ev = h.events(rid)
    ids = [e[0] for e in ev]
    assert ids == list(range(1, len(ids) + 1))
    types = [e[1] for e in ev]
    assert types[0] == "run_started" and types[-1] == "run_completed" and types.count("run_completed") == 1
    stages = [e[2]["stage"] for e in ev if e[1] == "step_log"]
    assert set(stages) == {"Understand", "Diagnose", "Propose", "Verify", "Integrate", "Simulate", "Evaluate"}
    tele = [e[2] for e in ev if e[1] == "telemetry"]
    assert [t["cycle"] for t in tele] == sorted(t["cycle"] for t in tele) and tele[-1]["spent_usd"] > 0
    # Last-Event-ID replays only unseen events; reconnect after terminal yields nothing twice
    mid = ids[len(ids) // 2]
    tail = h.events(rid, last=mid)
    assert [e[0] for e in tail] == [i for i in ids if i > mid]
    assert h.events(rid, last=ids[-1]) == []


def test_events_persist_across_server_restart_without_duplicates(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    rid = h.run(h.project())["run_id"]
    first = h.events(rid)
    h2 = Harness(tmp_path, [])  # fresh process over the same projects dir
    again = h2.events(rid)
    assert [e[0] for e in again] == [e[0] for e in first]
    assert h2.client.get(f"/api/v1/runs/{rid}").json()["status"] == "RUN_COMPLETED"
    assert h2.client.get("/api/v1/runs/run_does_not_exist").status_code == 404
    assert h2.client.get("/api/v1/runs/run_does_not_exist/events").status_code == 404


def test_repair_loop_feeds_exact_counterexample_and_history_to_proposer(repair_harness: Harness) -> None:
    h = repair_harness
    h.run(h.project())
    calls = h.providers[0].calls
    assert "No earlier candidates" in calls[0]["user"]
    second = calls[1]["user"]
    assert "Refuted candidates so far" in second
    assert "PGK:" in second and "ALCD:" in second  # the refuted network itself is shown
    assert "cannot reach the required product flux" in second  # quantitative relaxation diagnosis
    assert "pyr_c (surplus" in second  # elastic filter shows the second pyruvate-equivalent has no sink in the ethanol-only draft
    assert "ATP demand" in calls[0]["user"]  # locked energy requirement is part of the world model
    assert "structurally identical" in second


def test_billing_ledger_settles_real_usage_and_audit_verifies(repair_harness: Harness) -> None:
    h = repair_harness
    pid = h.project()
    h.run(pid)
    with StateDB(h.pdir(pid) / "state.db") as db:
        ok, msg = db.verify_billing_chain()
        total = db.billing_total_usd()
    assert ok, msg
    res = json.loads((h.pdir(pid) / "run_results.json").read_text())
    assert total > 0 and abs(total - res["spent_usd"]) < 1e-6 and total <= res["cap_usd"]
    audit = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    assert audit["ok"] and audit["exit_code"] == 0 and audit["bioir_seal_ok"] and audit["data_packs_ok"]
    # offline CLI audit agrees, and tampering is detected with exit code 6
    runner = CliRunner()
    assert runner.invoke(cli_main, ["audit", "--workspace", str(h.pdir(pid))]).exit_code == 0
    dossier = h.pdir(pid) / "PATHWAY_DOSSIER.md"
    dossier.write_text(dossier.read_text().replace("CERTIFIED_FEASIBLE", "CERTIFIED_FEASIBLX", 1))
    bad = runner.invoke(cli_main, ["audit", "--workspace", str(h.pdir(pid))])
    assert bad.exit_code == 6


def test_bioir_tamper_is_detected_by_audit(repair_harness: Harness) -> None:
    h = repair_harness
    pid = h.project()
    h.run(pid)
    bp = h.pdir(pid) / "model" / "bioir.json"
    data = json.loads(bp.read_text())
    data["symbol_table"]["species"][0]["charge"] += 1
    bp.write_text(json.dumps(data))
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["exit_code"] == 6


def test_budget_cap_is_never_exceeded_and_exhaustion_is_inconclusive(tmp_path: Path) -> None:
    h = Harness(tmp_path, [ETHANOL_ONLY_NETWORK, UNBALANCED_NETWORK, MIXED_ACID_NETWORK, MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid, cap=0.02)  # each scripted cycle costs ~$0.008; the 12.5% certify tranche is protected
    res = json.loads((h.pdir(pid) / "run_results.json").read_text())
    assert res["verdict"] == "INCONCLUSIVE_UNVERIFIED" and res["exit_code"] == 1
    assert 0 < res["spent_usd"] <= 0.02 and res["cycles"] < 4
    dossier = (h.pdir(pid) / "PATHWAY_DOSSIER.md").read_text()
    assert "None: no candidate passed" in dossier  # never certified, never fabricated facts
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["ok"] is True
    # an inconclusive run has no certified model to probe/export
    assert h.client.post(f"/api/v1/projects/{pid}/probe", json={}).status_code == 404
    assert h.client.get(f"/api/v1/projects/{pid}/export/sbml").status_code == 404


def test_rerun_gets_new_run_id_fresh_workspace_and_archives_previous(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    r1 = h.run(pid)
    ev1 = h.events(r1["run_id"])
    r2 = h.run(pid)
    assert r1["run_id"] != r2["run_id"]  # the old code reused run_<seal> so every re-run was silently dropped
    ev2 = h.events(r2["run_id"])
    assert ev2[0][1] == "run_started" and ev2[-1][1] == "run_completed"
    assert h.events(r1["run_id"]) == ev1  # the first run's stream is untouched
    assert list((h.pdir(pid) / "archive").glob("run_*"))  # previous artifacts archived, not overwritten
    with StateDB(h.pdir(pid) / "state.db") as db:  # fresh per-run ledger: only this run's spend
        assert db.billing_total_usd() == pytest.approx(json.loads((h.pdir(pid) / "run_results.json").read_text())["spent_usd"])


def test_failed_rerun_never_leaves_a_stale_certified_dossier(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    h.providers.clear()
    h.client.app.state.service.live.provider_factory = lambda gov: ScriptedProvider(
        gov, [], fail_with=ProviderError("PROVIDER_UNREACHABLE", "down", "retry")
    )
    r2 = h.run(pid)
    assert h.client.get(f"/api/v1/runs/{r2['run_id']}").json()["status"] == "RUN_FAILED"
    assert not (h.pdir(pid) / "PATHWAY_DOSSIER.md").exists()
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["exit_code"] == 6


def test_second_run_while_active_conflicts(tmp_path: Path) -> None:
    gate = threading.Event()

    class Slow(ScriptedProvider):
        def two_stage_json(self, **kw: Any):  # type: ignore[override]
            gate.wait(10)
            return super().two_stage_json(**kw)

    live = LiveConfig(provider_factory=lambda gov: Slow(gov, [MIXED_ACID_NETWORK]))
    client = TestClient(create_app(projects_dir=tmp_path / "p", max_run_usd=5.0, live=live))
    pid = client.post("/api/v1/projects", json=SPEC).json()["project_id"]
    body = {"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True}
    first = client.post("/api/v1/runs", json=body)
    assert first.status_code == 200
    assert client.get(f"/api/v1/projects/{pid}").json()["status"] == "RUNNING"
    assert client.post("/api/v1/runs", json=body).status_code == 409
    gate.set()
    rid = first.json()["run_id"]
    for _ in range(300):
        if client.get(f"/api/v1/runs/{rid}").json()["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "AWAITING_ASSUMPTIONS"


# --------------------------------------------------------------------------------------------- fail closed
def test_unconfigured_server_refuses_to_run_instead_of_faking(tmp_path: Path) -> None:
    client = TestClient(create_app(projects_dir=tmp_path / "p"))
    pid = client.post("/api/v1/projects", json=SPEC).json()["project_id"]
    r = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert r.status_code == 503 and r.json()["error"] == "PROVIDER_NOT_CONFIGURED" and r.json()["hint"]
    assert client.get("/api/v1/capabilities").json()["live"]["ready"] is False
    assert not (tmp_path / "p" / pid / "PATHWAY_DOSSIER.md").exists()
    plan = client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "ethanol from glucose"})
    assert plan.status_code == 503  # planning is a live LLM call too


def test_missing_api_key_fails_closed_with_structured_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    live = LiveConfig(provider="deepseek", pricing_path=Path(__file__).resolve().parent.parent / "pricing.json")
    client = TestClient(create_app(projects_dir=tmp_path / "p", live=live))
    pid = client.post("/api/v1/projects", json=SPEC).json()["project_id"]
    r = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert r.status_code == 503 and r.json()["error"] == "PROVIDER_API_KEY_MISSING"
    assert "DEEPSEEK_API_KEY" in r.json()["detail"]
    assert not (tmp_path / "p" / pid / "PATHWAY_DOSSIER.md").exists()


def test_native_runtime_missing_blocks_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "biofax_agent.service.run_manager.native_status",
        lambda: {"available": False, "detail": "binary absent", "hint": "cargo build ..."},
    )
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    r = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert r.status_code == 503 and r.json()["error"] == "NATIVE_RUNTIME_UNAVAILABLE"


def test_provider_failure_mid_run_emits_run_failed_and_no_dossier(tmp_path: Path) -> None:
    err = ProviderError("PROVIDER_UNREACHABLE", "network down", "check connectivity")
    h = Harness(tmp_path, [MIXED_ACID_NETWORK], fail_with=err)
    pid = h.project()
    rid = h.run(pid)["run_id"]
    ev = h.events(rid)
    assert ev[-1][1] == "run_failed" and ev[-1][2]["code"] == "PROVIDER_UNREACHABLE" and ev[-1][2]["hint"]
    assert not any(e[1] == "run_completed" for e in ev)
    assert not (h.pdir(pid) / "PATHWAY_DOSSIER.md").exists()
    proj = h.client.get(f"/api/v1/projects/{pid}").json()
    assert proj["status"] == "RUN_FAILED" and proj["error"]["code"] == "PROVIDER_UNREACHABLE"


def test_unexpected_pipeline_crash_surfaces_as_internal_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("synthetic bug")

    monkeypatch.setattr("biofax_agent.control.live_pipeline.LiveVerificationPipeline.run", boom)
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    rid = h.run(h.project())["run_id"]
    last = h.events(rid)[-1]
    assert last[1] == "run_failed" and last[2]["code"] == "INTERNAL_ERROR" and "synthetic bug" in last[2]["message"]


def test_web_layer_does_not_mask_server_bugs_as_client_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, [])
    monkeypatch.setattr(h.client.app.state.service, "list_projects", lambda **k: (_ for _ in ()).throw(RuntimeError("bug")))
    r = h.client.get("/api/v1/projects")
    assert r.status_code == 500 and r.json()["error"] == "INTERNAL_ERROR"
    assert h.client.post("/api/v1/runs", json={}).status_code == 400
    assert h.client.post("/api/v1/runs", json={"project_id": "nope", "assumptions_approved": True}).status_code == 404


def test_exchange_flag_spoof_and_reserved_ids_rejected_by_proposal_parser() -> None:
    idx = get_default_loader().species_index()

    def parse(rxns: list[dict[str, Any]]):
        return parse_network_proposal({"pathway_name": "x", "rationale": "y", "reactions": rxns, "byproducts": []}, idx)

    base = {"stoichiometry": {"glc__D_c": -1, "g6p_c": 1, "h2o_c": -1, "pi_c": 1}, "reversible": False, "dg0_prime_kj_mol": -10}
    ok, issues = parse([{"id": "R1", **base}, {"id": "R2", "stoichiometry": {"g6p_c": -1, "f6p_c": 1}, "dg0_prime_kj_mol": 1}])
    assert ok is not None, issues
    assert all(r.is_exchange is False for r in ok.reactions)
    spoof, issues = parse([{"id": "R1", **base, "is_exchange": True}, {"id": "R2", "stoichiometry": {"g6p_c": -1, "f6p_c": 1}}])
    assert spoof is None or all(r.is_exchange is False for r in spoof.reactions)  # flag can never be set by the LLM
    for rid in ("EX_glc__D_c", "ATPM_DEMAND", "DM_x", "BIOMASS"):
        bad, issues = parse([{"id": rid, **base}, {"id": "R2", "stoichiometry": {"g6p_c": -1, "f6p_c": 1}}])
        assert bad is None and issues
    single, issues = parse([{"id": "SINK", "stoichiometry": {"glc__D_c": -1}}])
    assert single is None  # single-species boundary reactions are not LLM-proposable
    alien, issues = parse([{"id": "R9", "stoichiometry": {"not_a_species": -1, "glc__D_c": 1}}])
    assert alien is None


# --------------------------------------------------------------------------------------- post-run tools
def test_probe_exports_and_bundle_use_the_run_certified_model(repair_harness: Harness, tmp_path: Path) -> None:
    h = repair_harness
    pid = h.project()
    h.run(pid)
    probe = h.client.post(f"/api/v1/projects/{pid}/probe", json={"glucose_uptake": 6.0, "mu_min": 0.1}).json()
    assert probe["llm_tokens_used"] == 0 and probe["fba_status"] == "OPTIMAL"
    assert probe["v_prod_max"] == pytest.approx(6.0, rel=1e-6)  # re-solved on the stored model, not a constant
    assert probe["native_status"] == "OPTIMAL" and probe["parity_abs_err"] < 1e-6
    assert probe["model_seal"] == json.loads((h.pdir(pid) / "run_manifest.json").read_text())["bioir_seal"]
    infeasible = h.client.post(f"/api/v1/projects/{pid}/probe", json={"glucose_uptake": 1.0, "mu_min": 3.0}).json()
    assert infeasible["fba_status"] != "OPTIMAL" and infeasible["v_prod_max"] is None

    sbml = h.client.get(f"/api/v1/projects/{pid}/export/sbml")
    root = ET.fromstring(sbml.content)
    assert root.tag.endswith("sbml") and root.attrib["level"] == "3"
    ns = {"s": root.tag.split("}")[0].strip("{")}
    assert len(root.findall(".//s:reaction", ns)) >= 15 and len(root.findall(".//s:species", ns)) >= 10

    sim = h.client.get(f"/api/v1/projects/{pid}/export/sim?lang=python")  # SIM-16: the sealed, parity-checked archive zip
    assert sim.status_code == 200 and sim.headers["content-type"].startswith("application/zip"), sim.text
    root = tmp_path / "simzip"
    with zipfile.ZipFile(io.BytesIO(sim.content)) as zf:
        zf.extractall(root)
    script = next(root.iterdir()) / "simulator.py"
    out = subprocess.run([sys.executable, "-I", str(script)], input='{"function": "probe", "args": {}}', capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["result"]["v_prod_max"] == pytest.approx(10.0, rel=1e-6)
    for lang in ("rust", "cpp20"):  # never compiled in this test: a typed 409, no stub code is ever shipped
        r = h.client.get(f"/api/v1/projects/{pid}/export/sim?lang={lang}")
        assert r.status_code == 409 and r.json()["error"] == "SIM_TARGET_NOT_BUILT"
    assert h.client.get(f"/api/v1/projects/{pid}/export/sim?lang=go").status_code == 400

    z = zipfile.ZipFile(io.BytesIO(h.client.get(f"/api/v1/projects/{pid}/export/bundle").content))
    names = set(z.namelist())
    assert {"PATHWAY_DOSSIER.md", "run_manifest.json", "model/bioir.json", "pathway.sbml.xml", "simulator.py"} <= names
    for n in names:
        txt = z.read(n).decode("utf-8", "ignore")
        assert not re.search(r"/home/|/Users/|/root/|sk-[A-Za-z0-9]{10,}", txt), n
    # the bundled sealed dossier is byte-identical, so its seal still verifies
    assert z.read("PATHWAY_DOSSIER.md") == (h.pdir(pid) / "PATHWAY_DOSSIER.md").read_bytes()


def test_probe_export_and_spec_require_a_real_run(tmp_path: Path) -> None:
    h = Harness(tmp_path, [])
    pid = h.project()
    for method, path in (("post", "probe"), ("post", "spec"), ("get", "export/sbml"), ("get", "export/bundle"), ("get", "export/sim")):
        r = getattr(h.client, method)(f"/api/v1/projects/{pid}/{path}", **({"json": {}} if method == "post" else {}))
        assert r.status_code == 404, (path, r.text)
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["exit_code"] == 1  # R-10: a project that never ran has nothing sealed: "nothing to audit" (1), never a tamper finding (6)


# ----------------------------------------------------------------------------------------------- planner
def test_plan_with_flash_is_a_real_metered_call_with_sourced_ledger(tmp_path: Path) -> None:
    payload = {"feedstock": "glc__D_c", "target_product": "etoh_c", "aeration_regime": "anaerobic_batch",
               "feedstock_uptake_max": 10, "mu_min": 0.2, "min_product_flux": 1.0, "notes": "textbook fermentation"}
    h = Harness(tmp_path, [], fast_payload=payload)
    plan = h.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "anaerobic glucose to ethanol"}).json()
    assert plan["status"] == "PLAN_READY" and plan["planner_cost_usd"] > 0
    assert plan["fields"]["feedstock_symbol"] == "glc__D_c" and plan["fields"]["target_symbol"] == "etoh_c"
    tiers = {a["key"]: a["source_tier"] for a in plan["assumptions_ledger"]}
    assert tiers["ngam_atp_mmol_gdw_h"] == "SEALED_PACK_EXP" and tiers["delta_g0_prime_kj_mol"] == "LLM_INFERRED"
    assert plan["fields"]["feedstock"].endswith("(10 mmol/gDW/h)")

    bad = Harness(tmp_path / "b", [], fast_payload={**payload, "target_product": "unobtainium"})
    r = bad.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "anaerobic glucose to ethanol"})
    body = r.json()  # fail closed: no digest/ledger to approve, but concrete sealed-species choices to click
    assert r.status_code == 200 and body["status"] == "NEEDS_CLARIFICATION" and "assumptions_digest" not in body
    clar = body["clarifications"][0]
    assert clar["field"] == "target_product" and clar["options"] and all({"symbol", "label"} <= set(o) for o in clar["options"])


# ------------------------------------------------------------------------------------------- CLI wiring
def test_serve_passes_provider_pricing_and_packs_into_the_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: seen.update(uvicorn=kw))
    import biofax_agent.web.app as webapp

    real = webapp.create_app

    def spy(**kw: Any):
        seen["app_kwargs"] = kw
        return real(**kw)

    monkeypatch.setattr(webapp, "create_app", spy)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
    pricing = Path(__file__).resolve().parent.parent / "pricing.json"
    res = CliRunner().invoke(
        cli_main,
        ["serve", "--projects-dir", str(tmp_path), "--provider", "deepseek", "--pricing", str(pricing),
         "--packs", str(get_default_loader().packs_dir), "--port", "8123"],
    )
    assert res.exit_code == 0, res.output
    live = seen["app_kwargs"]["live"]
    assert live.provider == "deepseek" and live.pricing_path == pricing and live.packs_dir == get_default_loader().packs_dir
    assert seen["uvicorn"]["port"] == 8123


def test_cli_run_fails_closed_without_provider_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    res = CliRunner().invoke(cli_main, ["run", "--workspace", str(tmp_path / "w")])
    assert res.exit_code == 1 and "PROVIDER_API_KEY_MISSING" in res.output
    assert not (tmp_path / "w" / "PATHWAY_DOSSIER.md").exists()  # the old CLI certified anything with exit 0


def test_cli_spec_and_export_require_real_results(tmp_path: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(cli_main, ["spec", "--workspace", str(tmp_path)]).exit_code == 1
    assert runner.invoke(cli_main, ["export-sim", "--workspace", str(tmp_path)]).exit_code == 1


# ------------------------------------------------------------------------------------------- static UI
def test_ui_has_no_placeholder_telemetry_inline_handlers_or_external_urls() -> None:
    static = Path(__file__).resolve().parent.parent / "biofax_agent" / "static"
    js = (static / "app.js").read_text()
    html = (static / "index.html").read_text()
    assert '"Cycle 1"' not in js and "`$0.00 /" not in js and 'textContent = "Cycle 1"' not in js
    assert "run_failed" in js and "telemetry" in js
    assert "setStageProgress(\"Evaluate\", true);\n    await selectProject" not in js
    assert not re.search(r"\bon[a-z]+\s*=\s*[\"']", html)
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    for text in (js, html):
        assert not re.search(r"https?://(?!127\.0\.0\.1|localhost)", text)
    caps = re.search(r"Content-Security-Policy", (Path(__file__).resolve().parent.parent / "biofax_agent" / "web" / "app.py").read_text())
    assert caps


def test_native_runtime_present_for_these_tests() -> None:
    assert native_status()["available"]
