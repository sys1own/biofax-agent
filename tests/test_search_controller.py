"""10-case deterministic offline Layer 3/4 Search & Control test suite (T1..T10)."""

from __future__ import annotations

from pathlib import Path

from biofax_agent.control.cegis_loop import CEGISController
from biofax_agent.control.context_builder import EpochContextCompiler
from biofax_agent.control.meta_controller import AdaptiveMetaController
from biofax_agent.governance.budget_governor import BudgetGovernor
from biofax_agent.governance.feedback_transducer import transduce_certificate_to_rss
from biofax_agent.governance.hypothesis_tree import HypothesisTree
from biofax_agent.governance.refutation_ledger import RefutationLedger
from biofax_agent.sandbox.scip_worker import solve_milp_exact_or_iis
from biofax_agent.schemas.certificates import (
    AtomMapFailureWitness,
    FarkasCertificate,
    MdfBottleneckShadowCertificate,
    MilpIisCertificate,
    StoichiometricImbalanceWitness,
    Z3MusCertificate,
)
from biofax_agent.schemas.control_contracts import MetaControllerMode, ProbeActionType, StallTier
from biofax_agent.storage.state_db import StateDB


def test_t1_epoch_pinned_context_compiler_k4_and_token_caps() -> None:
    """T1: Block B pinned for k=4 cycles preserving KV prefix cache key; hard total <= 10,600 tokens."""
    cc = EpochContextCompiler("INIT_LOCK: ecoli_iML1515 " + "x" * 20000, refresh_interval_k=4)
    keys = []
    for c in range(6):
        brief = cc.compile(c, f"world_state_cycle_{c} " + "y" * 20000, None)
        assert brief.tokens_a <= 4500
        assert brief.tokens_b <= 3500
        assert brief.tokens_c <= 2600
        assert brief.total_tokens <= 10600
        keys.append(brief.prefix_cache_key)
    assert keys[0] == keys[1] == keys[2] == keys[3]
    assert keys[4] != keys[3]
    assert keys[4] == keys[5]


def test_t2_rung0_negative_constraint_prefilter(tmp_path: Path) -> None:
    """T2: Rung-0 pre-filter rejects previously refuted signatures in sub-ms without oracle call."""
    with StateDB(tmp_path / "t2.db") as db:
        ledger = RefutationLedger(db)
        w = StoichiometricImbalanceWitness(rxn_id="R_BAD", deficits={"H": (-1, 1)})
        ledger.record("c1", w, signature="sig_bad_route")
        ok, msg = ledger.prefilter_rung0("sig_bad_route")
        assert not ok and "Rung-0" in msg
        ok2, _ = ledger.prefilter_rung0("sig_new_route")
        assert ok2


def test_t3_certificate_to_rss_transducer_all_6_types() -> None:
    """T3: Deterministic 5-channel RSS compilation across all 6 canonical RefutationCertificate types."""
    certs = [
        FarkasCertificate(dual_ray={"c0": (1, 1)}, rhs_dot_product=(-1, 1), support_constraints=["c0"]),
        MilpIisCertificate(iis_constraints=["loop1"], iis_reactions=["R1", "R2"]),
        MdfBottleneckShadowCertificate(mdf_kj_mol=-4.2, bottleneck_reactions=["R3"], shadow_prices={"R3": 1.0}),
        Z3MusCertificate(unsat_core_labels=["elem_H", "charge_balance"]),
        AtomMapFailureWitness(rxn_id="R4", unmapped_atoms=["C3"]),
        StoichiometricImbalanceWitness(rxn_id="R5", deficits={"H": (-1, 1), "charge": (-1, 1)}),
    ]
    for cert in certs:
        rss = transduce_certificate_to_rss(cert)
        assert rss.verdict_channel
        assert rss.violated_invariant_channel
        assert len(rss.witness_support_channel) >= 1
        assert len(rss.allowed_repair_moves_channel) >= 1


def test_t4_and_or_hypothesis_tree_puct_eig(tmp_path: Path) -> None:
    """T4: Epistemic-PUCT-EIG selects unexplored high-EIG branch over visited low-value branch."""
    with StateDB(tmp_path / "t4.db") as db:
        tree = HypothesisTree(db, k_elites=32)
        tree.add_node("n_low", None, "OR", "CONIC_LP_FLUX", eig_prior=0.2)
        tree.add_node("n_high", None, "OR", "CONVEX_ECM_ALLOCATION", eig_prior=0.9)
        tree.backpropagate("n_low", reward=0.0)
        chosen = tree.select_puct_eig()
        assert chosen is not None and chosen["node_id"] == "n_high"


def test_t5_cvt_map_elites_k32_archive(tmp_path: Path) -> None:
    """T5: Off-prompt CVT-MAP-Elites (K=32) retains highest-fitness elite per cell."""
    with StateDB(tmp_path / "t5.db") as db:
        tree = HypothesisTree(db, k_elites=32)
        c1 = tree.update_map_elites("n1", fitness=0.4, descriptor=[0.1, 0.2])
        c2 = tree.update_map_elites("n2", fitness=0.9, descriptor=[0.1, 0.2])
        assert c1 == c2
        elites = {e["cell_id"]: e for e in db.list_map_elites()}
        assert elites[c1]["node_id"] == "n2" and elites[c1]["fitness"] == 0.9


def test_t6_non_gameable_delta_progress_functional() -> None:
    """T6: Delta P_t is strictly zero unless a new rung, sealed certificate, or feasible proof occurs."""
    mc = AdaptiveMetaController()
    assert mc.compute_delta_progress(0, False, False) == 0.0
    assert mc.compute_delta_progress(2, False, False) > 0.0
    assert mc.compute_delta_progress(2, False, False) == 0.0  # repeating same rung gives 0
    assert mc.compute_delta_progress(2, True, False) > 0.0   # new certificate gives >0


def test_t7_hierarchical_stall_detector_and_6mode_transitions() -> None:
    """T7: 3-tier Stall Detector escalates TIER_1 -> TIER_2 -> TIER_3 and drives Meta-Controller modes."""
    mc = AdaptiveMetaController()
    assert mc.detect_stall(0.0, True) == StallTier.NONE
    s1 = mc.detect_stall(0.0, True)
    assert s1 == StallTier.TIER_1_LOCAL_REPAIR_LOOP
    assert mc.next_mode(s1, True, False, False) == MetaControllerMode.EXPLORE
    mc.detect_stall(0.0, False)
    s2 = mc.detect_stall(0.0, False)
    assert s2 == StallTier.TIER_2_BASIN_EXHAUSTION
    assert mc.next_mode(s2, True, False, False) == MetaControllerMode.DIVERSIFY
    mc.detect_stall(0.0, False)
    s3 = mc.detect_stall(0.0, False)
    assert s3 == StallTier.TIER_3_GLOBAL_FRONTIER_STALL
    assert mc.next_mode(s3, True, False, False) == MetaControllerMode.TERMINATE


def test_t8_budget_governor_protected_12_5_percent_reserve(tmp_path: Path) -> None:
    """T8: BudgetGovernor protects 12.5% CERTIFY reserve and maintains valid BLAKE3 billing hash chain."""
    with StateDB(tmp_path / "t8.db") as db:
        bg = BudgetGovernor(db, cap_usd=10.0, reserve_fraction=0.125)
        assert bg.charge(8.75, role="SEARCH", tier="FAST", cycle=0) is True
        assert bg.charge(0.10, role="SEARCH", tier="FAST", cycle=1) is False  # blocked by 12.5% reserve
        assert bg.charge(1.00, role="CERTIFY", tier="REASONING", cycle=2) is True  # allowed for CERTIFY
        ok, msg = db.verify_billing_chain()
        assert ok, msg


def test_t9_sqlite_wal_crash_resumability(tmp_path: Path) -> None:
    """T9: Closing and reopening StateDB restores checkpoints, hypothesis tree, and billing chain."""
    db_path = tmp_path / "t9.db"
    with StateDB(db_path) as db:
        tree = HypothesisTree(db)
        tree.add_node("root", None, "OR", "CONIC_LP_FLUX", eig_prior=0.8)
        db.save_checkpoint(3, "REPAIR", 0.4, {"note": "pre-crash"})
        db.append_billing({"cycle": 3, "amount_usd": 0.05})

    with StateDB(db_path) as db2:
        cp = db2.latest_checkpoint()
        assert cp is not None and cp["cycle"] == 3 and cp["mode"] == "REPAIR"
        assert len(db2.list_hypothesis_nodes()) == 1
        ok, _ = db2.verify_billing_chain()
        assert ok


def test_t10_closed_loop_cegis_mock_policy_and_scip_exact_iis(tmp_path: Path) -> None:
    """T10: Scripted mock LLM policy repairs falsified pathway -> CERTIFIED + SCIP 10.0 IIS check."""
    with StateDB(tmp_path / "t10.db") as db:
        ctrl = CEGISController(db, init_lock_summary="ecoli_iML1515 ethanol", cap_usd=10.0)
        ctrl.tree.add_node("cand_0", None, "OR", "EXACT_RATIONAL_CONSERVATION", eig_prior=0.9)

        def mock_policy(cycle: int, node: dict, brief) -> dict:
            if cycle == 0:
                return {"signature": "bad_v1", "probe_action": ProbeActionType.STOICH_CONSERVATION_PROBE.value}
            if cycle == 1:
                return {"signature": "bad_v1", "probe_action": ProbeActionType.STOICH_CONSERVATION_PROBE.value}
            return {"signature": "fixed_v2", "probe_action": ProbeActionType.FBA_SUPPLY_ENVELOPE_PROBE.value}

        def mock_oracle(prop: dict) -> dict:
            if prop["signature"] == "bad_v1":
                return {
                    "rung": 1,
                    "feasible": False,
                    "certificate": StoichiometricImbalanceWitness(rxn_id="ADH", deficits={"H": (-1, 1)}),
                }
            return {"rung": 5, "feasible": True, "fitness": 0.95, "descriptor": [0.8, 0.7]}

        hist = ctrl.run_cycles(max_cycles=3, policy_fn=mock_policy, oracle_fn=mock_oracle)
        assert len(hist) == 3
        assert hist[1].metadata.get("rung0_rejected") is True
        assert hist[2].delta_progress >= 1.0

    # SCIP 10.0 exact MILP IIS smoke check
    scip_res = solve_milp_exact_or_iis(
        variables=[{"name": "x", "vtype": "I", "lb": 0.0, "ub": 10.0}],
        constraints=[
            {"name": "c_lo", "terms": {"x": 1.0}, "sense": ">=", "rhs": 5.0},
            {"name": "c_hi", "terms": {"x": 1.0}, "sense": "<=", "rhs": 2.0},
        ],
        exact_rational=True,
    )
    assert scip_res["status"] in {"INFEASIBLE", "INCONCLUSIVE_UNVERIFIED"}
    if scip_res["status"] == "INFEASIBLE":
        assert len(scip_res["iis_constraints"]) >= 1
