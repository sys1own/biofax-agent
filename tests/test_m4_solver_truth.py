"""Milestone-4 regression tests: global-bound proof (sound-superset only), Pareto/probe parity, honest Phi_nontrivial."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from biofax_agent.control.global_bound import CERTIFIED, FEASIBLE, UNAVAILABLE, attempt_global_bound
from biofax_agent.data_packs.loader import DataPackLoader
from biofax_agent.service.run_manager import LiveConfig
from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_live_run_pipeline import Harness

pytestmark = pytest.mark.usefixtures("native_runtime")

CHASSIS = ["ecoli_iML1515", "yeast_Yeast9", "bsub_iYO844", "cglu_iCW773", "pput_iJN1463", "cell_free_ecoli"]


def _bundled() -> DataPackLoader:
    return LiveConfig().loader()


def _superset_gem(base: dict[str, Any]) -> dict[str, Any]:
    """TEST-ONLY attested superset (the textbook mixed-acid core). Real packs must seal their own genome-scale superset."""
    gem = copy.deepcopy(base)
    gem["reaction_superset"] = {
        "scope": "COMPLETE_FOR_CHASSIS",
        "reactions": [{"rxn_id": r["id"], "stoichiometry": r["stoichiometry"]} for r in MIXED_ACID_NETWORK["reactions"]],
    }
    return gem


def _gb(gem: dict[str, Any], idx: dict[str, Any], mu_min: float) -> Any:
    return attempt_global_bound(
        chassis="ecoli_iML1515", gem=gem, species_index=idx, feedstock="glc__D_c", product="etoh_c",
        uptake_max=10.0, prod_min=1.0, mu_min=mu_min,
    )


@pytest.mark.parametrize("chassis", CHASSIS)
def test_bundled_packs_have_no_sound_superset_so_no_global_claim_is_made(chassis: str) -> None:
    loader = _bundled()
    res = attempt_global_bound(
        chassis=chassis, gem=loader.load_chassis_gem(chassis), species_index=loader.species_index(), feedstock="glc__D_c",
        product="etoh_c", uptake_max=10.0, prod_min=1.0, mu_min=0.8,
    )
    assert res.status == UNAVAILABLE and res.certificate is None and "pack gap" in res.detail


def test_unattested_or_foreign_scope_superset_is_not_trusted() -> None:
    loader = _bundled()
    gem = _superset_gem(loader.load_chassis_gem("ecoli_iML1515"))
    gem["reaction_superset"]["scope"] = "PARTIAL"
    assert _gb(gem, loader.species_index(), 0.8).status == UNAVAILABLE


def test_attested_superset_proves_mu_08_infeasible_with_exact_farkas_and_feasible_lock_is_not() -> None:
    loader = _bundled()
    gem, idx = _superset_gem(loader.load_chassis_gem("ecoli_iML1515")), loader.species_index()
    bad = _gb(gem, idx, 0.8)
    assert bad.status == CERTIFIED and bad.certificate is not None
    cert = bad.certificate
    assert cert.verified_exact_q and cert.rhs_dot_product[0] < 0 and cert.rhs_dot_product[1] > 0
    assert any(c.startswith("flux_lb[ATPM_DEMAND]") for c in cert.support_constraints)  # the ATP-demand lock is what makes it empty
    assert cert.seal() == _gb(gem, idx, 0.8).certificate.seal()  # deterministic
    ok = _gb(gem, idx, 0.2)  # negative control: a satisfiable lock must NEVER be certified infeasible
    assert ok.status == FEASIBLE and ok.certificate is None


def test_pipeline_certifies_global_infeasibility_with_zero_spend_and_no_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig = DataPackLoader.load_chassis_gem
    monkeypatch.setattr(DataPackLoader, "load_chassis_gem", lambda self, c: _superset_gem(orig(self, c)))
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project(mu_min=0.8)
    rid = h.run(pid)["run_id"]
    st = h.wait(rid)
    assert st["status"] == "RUN_COMPLETED" and st["result"]["verdict"] == "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    assert st["result"]["spent_usd"] == 0.0 and st["result"]["exit_code"] == 2 and st["result"]["cycles"] == 0
    assert h.providers == []  # no provider was even constructed: zero LLM calls
    proj = h.client.get(f"/api/v1/projects/{pid}").json()
    assert proj["status"] == "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    assert "Global Infeasibility Proof" in proj["dossier_md"] and "0x20" in proj["dossier_md"] and "Farkas" in proj["dossier_md"]
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["ok"] is True
    # the same project at a satisfiable lock falls through to the normal CEGIS search
    h2 = Harness(tmp_path / "ok", [MIXED_ACID_NETWORK])
    pid2 = h2.project(mu_min=0.2)
    h2.run(pid2)
    assert h2.client.get(f"/api/v1/projects/{pid2}").json()["status"] == "CERTIFIED_FEASIBLE"


def test_bundled_pack_mu_08_is_not_falsely_certified_it_falls_back_to_search(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK, MIXED_ACID_NETWORK])
    pid = h.project(mu_min=0.8, max_cycles=2)
    rid = h.run(pid, approve=False)["run_id"]
    st = h.wait(rid)
    assert st["result"]["verdict"] != "DEFINITIVE_INFEASIBILITY_CERTIFIED"  # unsound without a sealed superset
    assert st["result"]["cycles"] >= 1 and h.providers  # the honest path: genuine candidate search


def test_pareto_upper_mu_equals_probe_feasibility_boundary_and_phi_nontrivial_is_honest(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    proj = h.client.get(f"/api/v1/projects/{pid}").json()
    assert proj["status"] == "CERTIFIED_FEASIBLE"
    res = json.loads((h.pdir(pid) / "run_results.json").read_text())
    pts = res["pareto"]
    assert len(pts) >= 4 and pts[0]["mu"] == 0.0
    top = pts[-1]["mu"]

    def probe(mu: float) -> dict[str, Any]:
        r = h.client.post(f"/api/v1/projects/{pid}/probe", json={"glucose_uptake": 10.0, "mu_min": mu})
        assert r.status_code == 200, r.text
        return r.json()

    at_top = probe(top)
    assert at_top["fba_status"] == "OPTIMAL" and abs(at_top["v_prod_max"] - pts[-1]["v_prod"]) < 1e-5
    assert probe(top + 1e-5)["fba_status"] != "OPTIMAL"  # boundary lies within 1e-5 of the frontier's last mu
    for p in pts[:-1]:  # every frontier point is reproduced by /probe
        assert abs(probe(p["mu"])["v_prod_max"] - p["v_prod"]) < 1e-5
    gate = next(g for g in res["gates"] if g["gate"] == "Phi_nontrivial")
    assert gate["status"] == "NOT_REQUIRED" and "NOT_REQUIRED" in gate["detail"]
    assert "all eight" not in proj["dossier_md"].lower() and "NOT_REQUIRED" in proj["dossier_md"]
