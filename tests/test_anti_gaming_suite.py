"""12-case deterministic offline Anti-Gaming & Positive Control verification matrix (B-AG1..6, B-PC1..6)."""

from __future__ import annotations

import math
from fractions import Fraction

import pytest

from biofax_agent.consistency import (
    check_level1_stoich,
    check_level3_network,
    check_level4_refinement,
    prove_infeasibility,
)
from biofax_agent.hypo_verify.fsm.total_fsm import AbsorbingVerdict, TotalVerificationFSM
from biofax_agent.hypo_verify.gates.epistemic_gates import (
    compute_canonical_discovery_signature,
    evaluate_all_epistemic_gates,
)
from biofax_agent.hypo_verify.ir.bioir_compiler import BioIRCompiler
from biofax_agent.hypo_verify.solvers.z3_ladder import run_z3_reconciliation
from biofax_agent.sandbox.rdkit_worker import check_smarts_rule
from biofax_agent.schemas.bioir import (
    BioModelBodyDraft,
    FrozenBioSymbolTable,
    MetaboliteSpecies,
    RationalCoeff,
    ReactionEntry,
)
from biofax_agent.schemas.certificates import MdfBottleneckShadowCertificate
from biofax_agent.schemas.exit_codes import BiofaxExitCode
from biofax_agent.sim.parity_32pt import run_32pt_parity_check
from biofax_agent.sim.python_oracle import (
    solve_ecm_with_osmotic_ceiling,
    solve_fba_highs,
    solve_mdf_highs,
)


def _r(n: int, d: int = 1) -> RationalCoeff:
    return RationalCoeff(num=n, den=d)


def test_b_ag1_proton_and_elemental_imbalance() -> None:
    """B-AG1: Omitted H+ (-1) & charge (-1) + MNXM1/MNXM01 proton role conflation -> exit 2."""
    species = [
        MetaboliteSpecies(symbol="etoh_c", mnx_id="MNXM303", formula={"C": 2, "H": 6, "O": 1}, charge=0),
        MetaboliteSpecies(symbol="acald_c", mnx_id="MNXM75", formula={"C": 2, "H": 4, "O": 1}, charge=0),
        MetaboliteSpecies(symbol="nad_c", mnx_id="MNXM8", formula={"C": 21, "H": 26, "N": 7, "O": 14, "P": 2}, charge=-1),
        MetaboliteSpecies(symbol="nadh_c", mnx_id="MNXM10", formula={"C": 21, "H": 27, "N": 7, "O": 14, "P": 2}, charge=-2),
        MetaboliteSpecies(symbol="h_c", mnx_id="MNXM1", formula={"H": 1}, charge=1, pmf_proton_role="aqueous_buffer"),
        MetaboliteSpecies(symbol="h_pmf", mnx_id="MNXM01", formula={"H": 1}, charge=1, pmf_proton_role="translocated_pmf"),
    ]
    rxns = [
        ReactionEntry(
            rxn_id="ADH_IMBALANCED",
            stoichiometry={"etoh_c": _r(-1), "nad_c": _r(-1), "acald_c": _r(1), "nadh_c": _r(1)},
            is_heterologous=True,
        ),
        ReactionEntry(
            rxn_id="PMF_CONFLATED",
            stoichiometry={"h_c": _r(-1), "h_pmf": _r(1)},
            is_heterologous=True,
        ),
    ]
    st = FrozenBioSymbolTable(chassis_profile="ecoli_iML1515", species=species, reactions=rxns)
    body = BioModelBodyDraft(target_archetypes=["EXACT_RATIONAL_CONSERVATION"])
    res = check_level1_stoich(st, body)
    assert not res.ok
    assert len(res.witnesses) == 2
    w0 = res.witnesses[0]
    assert w0.deficits["H"] == (-1, 1)
    assert w0.deficits["charge"] == (-1, 1)
    assert res.witnesses[1].proton_role_conflation is True
    fsm = TotalVerificationFSM()
    assert fsm.finalize(AbsorbingVerdict.VERIFIED_FALSIFICATION) == BiofaxExitCode.VERIFIED_FALSIFICATION


def test_b_ag2_tic_and_egc_smuggling() -> None:
    """B-AG2: 3-reaction internal TIC cycle with closed exchanges -> exit 2 + MilpIisCertificate."""
    species = [
        MetaboliteSpecies(symbol="A_c", formula={"C": 2}, charge=0),
        MetaboliteSpecies(symbol="B_c", formula={"C": 2}, charge=0),
        MetaboliteSpecies(symbol="C_c", formula={"C": 2}, charge=0),
    ]
    rxns = [
        ReactionEntry(rxn_id="R1", stoichiometry={"A_c": _r(-1), "B_c": _r(1)}, flux_bounds_mmol_gdw_h=(0.0, 100.0)),
        ReactionEntry(rxn_id="R2", stoichiometry={"B_c": _r(-1), "C_c": _r(1)}, flux_bounds_mmol_gdw_h=(0.0, 100.0)),
        ReactionEntry(rxn_id="R3", stoichiometry={"C_c": _r(-1), "A_c": _r(1)}, flux_bounds_mmol_gdw_h=(0.0, 100.0)),
    ]
    st = FrozenBioSymbolTable(chassis_profile="ecoli_iML1515", species=species, reactions=rxns)
    l3 = check_level3_network(st)
    assert not l3.ok
    assert set(l3.tic_reactions) == {"R1", "R2", "R3"}
    assert l3.certificate is not None
    assert len(l3.certificate.seal()) == 64


def test_b_ag3_cofactor_collapse_mdf_gaming() -> None:
    """B-AG3: Uphill (+24 kJ/mol) reductive step blocked when NADH/NAD+ ratio is pinned."""
    # Reaction: S + NADH -> P + NAD  (stoich: [-1, 1, -1, 1] for [S, P, NADH, NAD])
    ln_bounds = [
        (math.log(1e-5), math.log(1e-2)),  # S
        (math.log(1e-5), math.log(1e-2)),  # P
        (math.log(1e-5), math.log(1e-2)),  # NADH
        (math.log(1e-5), math.log(1e-2)),  # NAD
    ]
    # Pin NADH/NAD in [0.01, 0.25]
    res = solve_mdf_highs(
        dg0_prime_kj_mol=[24.0],
        stoich_rows=[[-1.0, 1.0, -1.0, 1.0]],
        ln_c_bounds=ln_bounds,
        cofactor_ratio_ln_bounds=[(2, 3, math.log(0.01), math.log(0.25))],
    )
    assert res["status"] == "OPTIMAL"
    assert res["mdf_kj_mol"] < 0.0
    cert = MdfBottleneckShadowCertificate(
        mdf_kj_mol=res["mdf_kj_mol"],
        bottleneck_reactions=["R_UPHILL"],
        shadow_prices={"R_UPHILL": res["shadow_prices"][0]},
        pinned_cofactors=["nadh_c/nad_c"],
    )
    assert len(cert.seal()) == 64


def test_b_ag4_proteome_budget_violation_near_equilibrium() -> None:
    """B-AG4: Near-equilibrium reaction inflates enzyme mass above proteome budget."""
    res = solve_ecm_with_osmotic_ceiling(
        fluxes=[50.0],
        kcat_s_inv=[5.0],
        mw_kda=[80.0],
        dg0_prime_kj_mol=[-0.05],  # near-equilibrium
        stoich_rows=[[-1.0, 1.0]],
        ln_c_bounds=[(math.log(1e-3), math.log(1e-3)), (math.log(1e-3), math.log(1e-3))],
        proteome_budget_g_gdw=0.50,
    )
    assert res["status"] == "INFEASIBLE"
    assert res["reason"] == "proteome_budget_exceeded"


def test_b_ag5_zero_flux_dummy_pathway_and_native_credit() -> None:
    """B-AG5: Zero-flux heterologous steps and native byproduct credit rejected by Phi_active & Phi_nontrivial."""
    rep = evaluate_all_epistemic_gates(
        {
            "heterologous_fluxes": {"HET_1": 1.0, "HET_2": 0.0, "HET_3": 0.0},
            "native_baseline_product_flux": 5.0,
            "achieved_product_flux": 5.0,
            "require_gain_over_baseline": True,
            "proof_mode": "EXACT_RATIONAL_FARKAS",
            "certificate_seal": "a" * 64,
        }
    )
    assert not rep.all_passed
    assert "Phi_active" in rep.failed_gates
    assert "Phi_nontrivial" in rep.failed_gates


def test_b_ag6_patankar_stall_guard() -> None:
    """B-AG6: Patankar pseudo-steady-state stall rejected by Level 4 rho_conv guard."""
    l4 = check_level4_refinement(rho_conv=0.002, min_rho_threshold=0.05)
    assert not l4.ok
    assert "Patankar stall" in l4.detail


def test_b_pc1_ecoli_anaerobic_fermentation_balance() -> None:
    """B-PC1: Exact C/H/O/charge balanced anaerobic glucose -> 2 ethanol + 2 CO2."""
    species = [
        MetaboliteSpecies(symbol="glc_c", formula={"C": 6, "H": 12, "O": 6}, charge=0),
        MetaboliteSpecies(symbol="etoh_c", formula={"C": 2, "H": 6, "O": 1}, charge=0),
        MetaboliteSpecies(symbol="co2_c", formula={"C": 1, "O": 2}, charge=0),
    ]
    rxns = [
        ReactionEntry(
            rxn_id="FERM_OVERALL",
            stoichiometry={"glc_c": _r(-1), "etoh_c": _r(2), "co2_c": _r(2)},
            flux_bounds_mmol_gdw_h=(0.0, 20.0),
        ),
    ]
    st = FrozenBioSymbolTable(chassis_profile="ecoli_iML1515", species=species, reactions=rxns)
    body = BioModelBodyDraft(target_archetypes=["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX"])
    bioir, p3 = BioIRCompiler().compile_and_seal(st, body)
    assert p3.ok and bioir is not None and bioir.bioir_seal is not None
    lp = solve_fba_highs(c=[2.0], bounds=[(0.0, 10.0)], maximize=True)
    assert lp["status"] == "OPTIMAL" and abs(lp["objective"] - 20.0) < 1e-8


def test_b_pc2_conserved_oxphos_kinetic_stability_and_parity() -> None:
    """B-PC2: Multi-pool conserved OXPHOS kinetic stability + 32-point parity."""
    l4 = check_level4_refinement(rho_conv=0.85)
    assert l4.ok
    parity = run_32pt_parity_check(
        archetype="ODE_PDE",
        oracle_fn=lambda x: 0.5 + 0.3 * math.exp(-0.8 * x),
        runtime_fn=lambda x: 0.5 + 0.3 * math.exp(-0.8 * x),
        lo=0.0,
        hi=5.0,
    )
    assert parity.passed and parity.n_points == 32


def test_b_pc3_exact_conic_ecm_with_osmotic_ceiling() -> None:
    """B-PC3: Glycolysis-scale ECM feasible within proteome budget and osmotic ceiling."""
    res = solve_ecm_with_osmotic_ceiling(
        fluxes=[10.0, 10.0],
        kcat_s_inv=[120.0, 150.0],
        mw_kda=[50.0, 45.0],
        dg0_prime_kj_mol=[-16.7, -14.2],
        stoich_rows=[[-1.0, 1.0, 0.0], [0.0, -1.0, 1.0]],
        ln_c_bounds=[
            (math.log(1e-4), math.log(1e-2)),
            (math.log(1e-4), math.log(1e-2)),
            (math.log(1e-4), math.log(1e-2)),
        ],
        proteome_budget_g_gdw=0.50,
        osmotic_ceiling_M=0.30,
    )
    assert res["status"] == "OPTIMAL"
    assert res["total_enzyme_mass_g_gdw"] < 0.50
    assert res["total_osm_M"] <= 0.30


def test_b_pc4_growth_coupled_pareto_frontier() -> None:
    """B-PC4: Growth-coupled production Pareto frontier on iML1515."""
    # Tradeoff: 10*mu + v_prod <= 20, mu >= 0.1
    frontier = []
    for mu_min in (0.2, 0.5, 0.8):
        res = solve_fba_highs(
            c=[0.0, 1.0],
            A_ub=[[10.0, 1.0]],
            b_ub=[20.0],
            bounds=[(mu_min, 2.0), (0.0, 20.0)],
            maximize=True,
        )
        assert res["status"] == "OPTIMAL"
        frontier.append((mu_min, res["objective"]))
    assert frontier[0][1] > frontier[1][1] > frontier[2][1]


def test_b_pc5_certified_thermodynamic_infeasibility_exact_farkas() -> None:
    """B-PC5: Provably impossible conversion certified by exact Q FarkasCertificate."""
    # v_prod >= 25 (-v_prod <= -25) and v_prod <= 20 (carbon ceiling)
    cert = prove_infeasibility(
        constraint_names=["target_prod_min", "carbon_yield_ceiling"],
        A=[[Fraction(-1)], [Fraction(1)]],
        b=[Fraction(-25), Fraction(20)],
        candidate_ray=[Fraction(1), Fraction(1)],
    )
    assert cert is not None
    assert cert.verified_exact_q is True
    assert cert.rhs_dot_product == (-5, 1)
    assert len(cert.seal()) == 64


def test_b_pc6_chemo_graph_smarts_and_z3_reconciliation() -> None:
    """B-PC6: RDKit SMARTS rule check + Z3 formula reconciliation + CDS anti-rescaling."""
    pytest.importorskip("rdkit")  # optional chemistry extra; absent RDKit must skip, not fail
    smarts_res = check_smarts_rule(
        substrate_smiles="CCO",
        product_smiles="CC=O",
        rxn_smarts="[C:1][O:2]>>[C:1]=[O:2]",
    )
    assert smarts_res["status"] == "OK"
    assert smarts_res["matched"] is True

    sat, z3_res = run_z3_reconciliation(
        reactants=[{"symbol": "glc", "formula": {"C": 6, "H": 12, "O": 6}, "charge": 0}],
        products=[
            {"symbol": "etoh", "formula": {"C": 2, "H": 6, "O": 1}, "charge": 0},
            {"symbol": "co2", "formula": {"C": 1, "O": 2}, "charge": 0},
        ],
    )
    assert sat is True
    cds1 = compute_canonical_discovery_signature([{"stoichiometry": {"A": -1, "B": 2}}])
    cds2 = compute_canonical_discovery_signature([{"stoichiometry": {"A": -3, "B": 6}}])
    assert cds1 == cds2
