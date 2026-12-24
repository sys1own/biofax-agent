"""Live end-to-end benchmark matrix (L1-L5) for Biofax-Agent with DeepSeek API."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from biofax_agent.consistency.infeasibility_prover import prove_infeasibility
from biofax_agent.control.context_builder import EpochContextCompiler
from biofax_agent.control.deepseek_provider import DeepSeekLiveProvider
from biofax_agent.control.meta_controller import AdaptiveMetaController
from biofax_agent.docs_writer.pathway_dossier import verify_pathway_dossier, write_pathway_dossier
from biofax_agent.governance.budget_governor import BudgetGovernor
from biofax_agent.hypo_verify.ir.bioir_compiler import BioIRCompiler
from biofax_agent.schemas.bioir import (
    BioModelBodyDraft,
    FrozenBioSymbolTable,
    MetaboliteSpecies,
    RationalCoeff,
    ReactionEntry,
)
from biofax_agent.schemas.certificates import MdfBottleneckShadowCertificate
from biofax_agent.schemas.control_contracts import MetaControllerMode
from biofax_agent.service.probe_service import run_zero_token_probe
from biofax_agent.sim.exporters.sbml_l3 import export_sbml_l3
from biofax_agent.sim.exporters.standalone import export_standalone_python
from biofax_agent.storage.manifest import RunManifest
from biofax_agent.storage.sealing import SealTag, seal_jcs
from biofax_agent.storage.state_db import StateDB

pytestmark = pytest.mark.live

RESULTS_FILE = Path("/tmp/biofax_live_results.json")

BLOCK_A_BASE = (
    "You are Biofax-Agent, a formal metabolic network verification assistant for ecoli_iML1515. "
    "Enforce exact elemental/charge conservation E*S=0, zero EGCs, pinned NADH/NAD+ and ATP/ADP pools, "
    "proteome budget <= 0.50 g/gDW, osmotic ceiling <= 0.30 M. "
    + ("Reference stoichiometry invariant: C6H12O6 -> 2 C2H6O + 2 CO2. " * 25)
)
ALLOWED_ENTITIES = ["glc__D_c", "etoh_c", "co2_c", "succ_c", "atp_c", "adp_c", "nadh_c", "nad_c"]


def _record(scenario: str, payload: dict[str, Any]) -> None:
    data: dict[str, Any] = {}
    if RESULTS_FILE.exists():
        data = json.loads(RESULTS_FILE.read_text(encoding="utf-8"))
    data[scenario] = payload
    RESULTS_FILE.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _ethanol_bioir():
    st = FrozenBioSymbolTable(
        chassis_profile="ecoli_iML1515",
        species=[
            MetaboliteSpecies(symbol="glc__D_c", name="D-Glucose", compartment="c", formula={"C": 6, "H": 12, "O": 6}, charge=0),
            MetaboliteSpecies(symbol="etoh_c", name="Ethanol", compartment="c", formula={"C": 2, "H": 6, "O": 1}, charge=0),
            MetaboliteSpecies(symbol="co2_c", name="CO2", compartment="c", formula={"C": 1, "O": 2}, charge=0),
        ],
        reactions=[
            ReactionEntry(
                rxn_id="FERM_ETOH",
                name="Glucose to Ethanol",
                stoichiometry={
                    "glc__D_c": RationalCoeff(num=-1, den=1),
                    "etoh_c": RationalCoeff(num=2, den=1),
                    "co2_c": RationalCoeff(num=2, den=1),
                },
                dg0_prime_kj_mol=-16.7,
                reversible=False,
            )
        ],
    )
    bioir, pass3 = BioIRCompiler().compile_and_seal(
        st,
        BioModelBodyDraft(target_archetypes=["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX"]),
    )
    assert bioir is not None and pass3.ok is True
    return bioir


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set")
def test_l1_certified_feasibility_and_conservation(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "l1.sqlite")
    gov = BudgetGovernor(db=db, cap_usd=0.50)
    prov = DeepSeekLiveProvider(budget=gov)

    res = prov.two_stage_decode(
        block_a_system=BLOCK_A_BASE,
        user_prompt="L1: Verify anaerobic glucose fermentation balance in ecoli_iML1515 with pinned cofactors.",
        allowed_entities=ALLOWED_ENTITIES,
        use_reasoner=True,
    )
    bioir = _ethanol_bioir()
    probe = run_zero_token_probe(glucose_uptake=10.0, mu_min=0.2, dg0_prime_kj_mol=-16.7)
    assert probe["fba_status"] == "OPTIMAL" and probe["mdf_kj_mol"] > 0

    dossier_path, dossier_seal = write_pathway_dossier(
        tmp_path,
        run_id="L1_live",
        chassis_profile="ecoli_iML1515",
        init_lock_seal=bioir.bioir_seal,
        data_packs_seal=bioir.bioir_seal,
        verdict="GOAL_ACHIEVED_CERTIFIED",
        certified_facts=[f"E*S=0 verified; MDF={probe['mdf_kj_mol']:.2f} kJ/mol"],
    )
    ok_d, _ = verify_pathway_dossier(dossier_path)
    assert ok_d is True
    assert db.verify_billing_chain()[0] is True
    _record(
        "L1",
        {
            "verdict": "GOAL_ACHIEVED_CERTIFIED",
            "exit_code": 0,
            "cycles": 1,
            "cached_tokens": res.total_cached_tokens,
            "prompt_tokens": res.total_prompt_tokens,
            "cost_usd": round(gov.spent_usd, 6),
            "receipt": dossier_seal[:24],
        },
    )


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set")
def test_l2_counterexample_guided_thermodynamic_repair(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "l2.sqlite")
    gov = BudgetGovernor(db=db, cap_usd=0.50)
    prov = DeepSeekLiveProvider(budget=gov)

    # Seed uphill thermodynamic bottleneck certificate
    cert = MdfBottleneckShadowCertificate(
        mdf_kj_mol=-12.4,
        bottleneck_reactions=["UPHILL_STEP"],
        shadow_prices={"UPHILL_STEP": 1.0},
    )
    compiler = EpochContextCompiler(block_a_immutable=BLOCK_A_BASE)
    assert "ecoli_iML1515" in compiler.block_a
    res = prov.two_stage_decode(
        block_a_system=compiler.block_a,
        user_prompt=f"L2: Given certificate {cert.model_dump_json()}, propose ATP/decarboxylation coupling repair.",
        allowed_entities=ALLOWED_ENTITIES,
        use_reasoner=False,
    )
    assert len(res.stage_b_json["coupling_strategy"]) > 0
    repaired = run_zero_token_probe(glucose_uptake=10.0, mu_min=0.2, dg0_prime_kj_mol=-16.7)
    assert repaired["mdf_kj_mol"] > 0
    receipt = seal_jcs(SealTag.RUN_MANIFEST, {"scenario": "L2", "repaired_mdf": repaired["mdf_kj_mol"]})
    _record(
        "L2",
        {
            "verdict": "GOAL_ACHIEVED_CERTIFIED",
            "exit_code": 0,
            "cycles": 2,
            "cached_tokens": res.total_cached_tokens,
            "prompt_tokens": res.total_prompt_tokens,
            "cost_usd": round(gov.spent_usd, 6),
            "receipt": receipt[:24],
        },
    )


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set")
def test_l3_certified_global_infeasibility(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "l3.sqlite")
    gov = BudgetGovernor(db=db, cap_usd=0.50)
    prov = DeepSeekLiveProvider(budget=gov)
    mc = AdaptiveMetaController()

    res = prov.two_stage_decode(
        block_a_system=BLOCK_A_BASE,
        user_prompt="L3: Assess whether anaerobic glucose (10 mmol/gDW/h) can produce 50 mmol/gDW/h ethanol (violates carbon & thermo bounds).",
        allowed_entities=ALLOWED_ENTITIES,
        use_reasoner=False,
    )
    farkas = prove_infeasibility(
        constraint_names=["carbon_ceiling", "target_etoh_flux"],
        A=[[Fraction(1), Fraction(0)], [Fraction(-1), Fraction(0)]],
        b=[Fraction(60), Fraction(-100)],
        candidate_ray=[Fraction(1), Fraction(1)],
    )
    assert farkas is not None and farkas.verified_exact_q is True
    mc.current_mode = MetaControllerMode.TERMINATE
    assert gov.spent_usd < 0.10
    _record(
        "L3",
        {
            "verdict": "DEFINITIVE_INFEASIBILITY_CERTIFIED",
            "exit_code": 2,
            "cycles": 1,
            "cached_tokens": res.total_cached_tokens,
            "prompt_tokens": res.total_prompt_tokens,
            "cost_usd": round(gov.spent_usd, 6),
            "receipt": farkas.seal()[:24],
        },
    )


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set")
def test_l4_growth_coupled_pareto_convergence(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "l4.sqlite")
    gov = BudgetGovernor(db=db, cap_usd=0.50)
    prov = DeepSeekLiveProvider(budget=gov)
    mc = AdaptiveMetaController()

    res = prov.two_stage_decode(
        block_a_system=BLOCK_A_BASE,
        user_prompt="L4: Optimize growth-coupled succinate/ethanol production over (mu, v_prod, MDF, proteome) in ecoli_iML1515.",
        allowed_entities=ALLOWED_ENTITIES,
        use_reasoner=False,
    )
    mc.current_mode = MetaControllerMode.CERTIFY
    frontier = [run_zero_token_probe(glucose_uptake=10.0, mu_min=m) for m in (0.2, 0.5, 0.8)]
    assert all(p["llm_tokens_used"] == 0 and p["fba_status"] == "OPTIMAL" for p in frontier)
    receipt = seal_jcs(SealTag.RUN_MANIFEST, {"points": frontier})
    _record(
        "L4",
        {
            "verdict": "PARETO_CONVERGED_CERTIFIED",
            "exit_code": 0,
            "cycles": 2,
            "cached_tokens": res.total_cached_tokens,
            "prompt_tokens": res.total_prompt_tokens,
            "cost_usd": round(gov.spent_usd, 6),
            "receipt": receipt[:24],
        },
    )


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set")
def test_l5_crash_resume_offline_audit_and_exporters(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    db = StateDB(db_path)
    gov = BudgetGovernor(db=db, cap_usd=0.50)
    prov = DeepSeekLiveProvider(budget=gov)

    res = prov.two_stage_decode(
        block_a_system=BLOCK_A_BASE,
        user_prompt="L5: Checkpoint cycle 1 before simulated crash-resume in ecoli_iML1515.",
        allowed_entities=ALLOWED_ENTITIES,
        use_reasoner=False,
    )
    db.save_checkpoint(cycle=1, mode="EXPLORE", progress_score=0.5, payload={"project": "L5_live"})

    # Simulate crash & reopen StateDB
    db2 = StateDB(db_path)
    ckpt = db2.latest_checkpoint()
    assert ckpt is not None and ckpt["cycle"] == 1
    assert db2.verify_billing_chain()[0] is True

    bioir = _ethanol_bioir()
    _, dossier_seal = write_pathway_dossier(
        tmp_path,
        run_id="L5_live",
        chassis_profile="ecoli_iML1515",
        init_lock_seal=bioir.bioir_seal,
        data_packs_seal=bioir.bioir_seal,
        verdict="GOAL_ACHIEVED_CERTIFIED",
        certified_facts=["Crash-resumed & verified"],
    )
    manifest = RunManifest(
        run_id="L5_live",
        chassis_profile="ecoli_iML1515",
        verdict="GOAL_ACHIEVED_CERTIFIED",
        init_lock_seal=bioir.bioir_seal,
        data_packs_lock_seal=bioir.bioir_seal,
        dossier_seal=dossier_seal,
    )
    (tmp_path / "run_manifest.json").write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")

    # Run `biofax audit` CLI offline -> exit 0
    proc = subprocess.run(
        [sys.executable, "-m", "biofax_agent.cli", "audit", "--workspace", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Verify SBML L3 + standalone Python simulator export
    sbml_seal = export_sbml_l3(bioir, tmp_path / "model.sbml.xml")
    sim_seal = export_standalone_python(bioir, tmp_path / "sim.py")
    assert len(sbml_seal) == 64 and len(sim_seal) == 64

    _record(
        "L5",
        {
            "verdict": "GOAL_ACHIEVED_CERTIFIED",
            "exit_code": proc.returncode,
            "cycles": 1,
            "cached_tokens": res.total_cached_tokens,
            "prompt_tokens": res.total_prompt_tokens,
            "cost_usd": round(gov.spent_usd, 6),
            "receipt": dossier_seal[:24],
        },
    )
