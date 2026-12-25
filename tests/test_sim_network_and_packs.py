"""Deterministic solver / pack tests behind the live pipeline: exact residuals, Farkas rays, native parity, EGC gate."""

from __future__ import annotations

import copy
import json
import random
from pathlib import Path

import pytest

from biofax_agent.data_packs.registry import get_default_loader
from biofax_agent.governance.budget_governor import BudgetGovernor
from biofax_agent.schemas.bioir import BioIR
from biofax_agent.sim.native_runtime import NativeRuntimeUnavailable, solve_lp_batch_native
from biofax_agent.sim.network_lp import (
    balance_gap_analysis,
    build_flux_model,
    exact_residual,
    find_exact_farkas_certificate,
    mdf_analysis,
    single_species_repairs,
    solve_lp,
    to_native_problem,
)
from biofax_agent.storage.state_db import StateDB
from tests.support_llm import MIXED_ACID_NETWORK, rxn
from tests.test_live_run_pipeline import Harness

pytestmark = pytest.mark.usefixtures("native_runtime")


@pytest.fixture(scope="module")
def certified(tmp_path_factory: pytest.TempPathFactory) -> tuple[BioIR, dict]:
    h = Harness(tmp_path_factory.mktemp("sim"), [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    pdir = h.pdir(pid)
    return BioIR.model_validate(json.loads((pdir / "model" / "bioir.json").read_text())), json.loads((pdir / "run_results.json").read_text())


def test_certified_model_has_zero_exact_residual_and_matches_reported_flux(certified: tuple[BioIR, dict]) -> None:
    bioir, res = certified
    model = build_flux_model(bioir.symbol_table)
    lp = solve_lp(model, {"EX_etoh_c": 1.0}, maximize=True)
    assert lp["status"] == "OPTIMAL" and lp["objective"] == pytest.approx(res["product_flux"])
    assert exact_residual(model, lp["flux"]) == 0
    mdf = mdf_analysis(bioir.symbol_table, lp["flux"], ratio_pins={(n, d): (lo, hi) for n, d, lo, hi in bioir.symbol_table.cofactor_ratio_bounds})
    assert mdf["status"] == "OPTIMAL" and mdf["mdf_kj_mol"] > 0


def test_exact_farkas_ray_is_found_and_verified_for_an_infeasible_operating_point(certified: tuple[BioIR, dict]) -> None:
    bioir, _ = certified
    model = build_flux_model(bioir.symbol_table).with_bounds({"EX_glc__D_c": (-1.0, 0.0), "ATPM_DEMAND": (100.0, 1000.0)})
    assert solve_lp(model, {"EX_etoh_c": 1.0})["status"] != "OPTIMAL"
    cert = find_exact_farkas_certificate(model)
    assert cert is not None and cert.cert_type == "FarkasCertificate" and cert.support_constraints
    gaps = balance_gap_analysis(model.with_bounds({"ATPM_DEMAND": (0.0, 1000.0)}))
    assert gaps == []  # relaxing the energy demand restores balance: nothing else is unbalanced
    assert single_species_repairs(model) == [] or all(g["amount"] > 0 for g in single_species_repairs(model))


def test_rust_runtime_matches_highs_on_random_operating_points(certified: tuple[BioIR, dict]) -> None:
    bioir, _ = certified
    model = build_flux_model(bioir.symbol_table)
    rng = random.Random(7)
    problems, expected = [], []
    for u in [rng.uniform(8, 20) for _ in range(12)] + [3.0]:  # the last point is infeasible under the locked ATP demand
        m = model.with_bounds({"EX_glc__D_c": (-u, 0.0)})
        problems.append(to_native_problem(m, {"EX_etoh_c": 1.0}, True))
        expected.append(solve_lp(m, {"EX_etoh_c": 1.0}, True))
    out = solve_lp_batch_native(problems)["results"]
    for nat, py in zip(out, expected, strict=True):
        assert nat["status"] == py["status"]
        if py["status"] == "OPTIMAL":
            assert nat["objective"] == pytest.approx(py["objective"], abs=1e-6)
    assert [e["status"] for e in expected].count("OPTIMAL") == 12 and expected[-1]["status"] != "OPTIMAL"


def test_native_runtime_failure_is_an_error_not_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BIOFAX_SIM_RUNTIME_BIN", "/nonexistent/biofax_sim_cli")
    monkeypatch.setattr("biofax_agent.sim.native_runtime.shutil.which", lambda _n: None)
    monkeypatch.setattr("biofax_agent.sim.native_runtime._candidate_paths", lambda: [Path("/nonexistent/biofax_sim_cli")])
    with pytest.raises(NativeRuntimeUnavailable) as ei:
        solve_lp_batch_native([])
    assert ei.value.code == "NATIVE_RUNTIME_UNAVAILABLE" and "cargo build" in ei.value.hint


def test_energy_generating_cycle_is_refuted_exactly_then_repaired(tmp_path: Path) -> None:
    free_atp = copy.deepcopy(MIXED_ACID_NETWORK)
    free_atp["reactions"].append(rxn("ATP_FREE", {"adp_c": -1, "pi_c": -1, "h_c": -1, "atp_c": 1, "h2o_c": 1}, -5.0, reversible=False))
    h = Harness(tmp_path, [free_atp, MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    res = json.loads((h.pdir(pid) / "run_results.json").read_text())
    assert res["verdict"] == "CERTIFIED_FEASIBLE" and res["cycles"] == 2
    first = res["cycle_log"][0]
    assert first["status"] == "REFUTED" and first["stage"] == "Verify"
    assert any("EGC" in r or "energy" in r.lower() for r in first["reasons"])  # exact energy-generating-cycle witness
    assert res["refutations"] and res["refutations"][0]["cycle"] == 1


def test_unbalanced_reaction_gets_an_exact_stoichiometric_witness(tmp_path: Path) -> None:
    bad = copy.deepcopy(MIXED_ACID_NETWORK)
    bad["reactions"][0]["stoichiometry"].pop("h_c")
    h = Harness(tmp_path, [bad, MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    res = json.loads((h.pdir(pid) / "run_results.json").read_text())
    assert res["cycle_log"][0]["stage"] == "Verify" and "HEX1" in res["cycle_log"][0]["reasons"][0]
    assert res["verdict"] == "CERTIFIED_FEASIBLE"


def test_sealed_species_resolution_is_deterministic_and_fails_closed() -> None:
    loader = get_default_loader()
    assert loader.resolve_species("D-Glucose (10.0 mmol/gDW/h)") == "glc__D_c"
    assert loader.resolve_species("Ethanol (CHEBI:16236)") == "etoh_c"
    assert loader.resolve_species("succinate") == "succ_c"
    assert loader.resolve_species("glc__D_c") == "glc__D_c"
    assert loader.resolve_species("unobtainium") is None
    gem = loader.load_chassis_gem("ecoli_iML1515")
    assert gem["compartment_env"]["c"]["ngam_atp"] == pytest.approx(6.86) and gem["gam_atp_mmol_gdw"] > 0
    assert loader.lookup_thermo_neighborhood("ATP_HYDROLYSIS") is not None
    assert loader.load_chassis_gem("yeast_Yeast9").get("gam_atp_mmol_gdw") is None  # no sealed GAM -> growth unavailable


def test_budget_governor_settle_always_records_real_spend_on_the_chain(tmp_path: Path) -> None:
    with StateDB(tmp_path / "s.db") as db:
        gov = BudgetGovernor(db, cap_usd=0.10)
        assert gov.reserve(0.05) and not gov.reserve(0.2)
        gov.settle(0.04, "SEARCH", "deepseek-chat", 0, {"prompt_tokens": 10})
        gov.settle(0.07, "SEARCH", "deepseek-chat", 1)  # real overshoot is recorded, never dropped
        assert gov.spent_usd == pytest.approx(0.11) and db.billing_total_usd() == pytest.approx(0.11)
        assert db.verify_billing_chain()[0]
        assert not gov.can_spend(0.001)
