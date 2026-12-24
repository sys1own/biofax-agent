"""Deterministic Certificate-to-RSS (5-channel Repair-Sufficient State) Transducer."""

from __future__ import annotations

from biofax_agent.schemas.certificates import (
    AtomMapFailureWitness,
    FarkasCertificate,
    MdfBottleneckShadowCertificate,
    MilpIisCertificate,
    RefutationCertificate,
    StoichiometricImbalanceWitness,
    Z3MusCertificate,
)
from biofax_agent.schemas.control_contracts import RepairSufficientState


def transduce_certificate_to_rss(cert: RefutationCertificate) -> RepairSufficientState:
    """Compile a raw solver RefutationCertificate into a typed 5-channel RSS."""
    if isinstance(cert, StoichiometricImbalanceWitness):
        gaps = {k: num / den for k, (num, den) in cert.deficits.items()}
        moves = ["add_missing_proton_or_cofactor", "separate_MNXM1_and_MNXM01_roles"]
        return RepairSufficientState(
            verdict_channel="VERIFIED_FALSIFICATION",
            violated_invariant_channel="EXACT_RATIONAL_CONSERVATION",
            witness_support_channel=[cert.rxn_id],
            quantitative_gap_channel=gaps,
            allowed_repair_moves_channel=moves,
        )
    if isinstance(cert, MdfBottleneckShadowCertificate):
        return RepairSufficientState(
            verdict_channel="VERIFIED_FALSIFICATION",
            violated_invariant_channel="THERMODYNAMIC_MDF_BOTTLENECK",
            witness_support_channel=list(cert.bottleneck_reactions),
            quantitative_gap_channel={"mdf_kj_mol": cert.mdf_kj_mol},
            allowed_repair_moves_channel=["substitute_nadph_cofactor", "couple_atp_ligase_or_decarboxylation"],
        )
    if isinstance(cert, MilpIisCertificate):
        return RepairSufficientState(
            verdict_channel="VERIFIED_FALSIFICATION",
            violated_invariant_channel="MILP_LOOPLESS_TIC_OR_IIS",
            witness_support_channel=list(cert.iis_reactions or cert.iis_constraints),
            quantitative_gap_channel={"iis_size": float(len(cert.iis_constraints))},
            allowed_repair_moves_channel=["break_internal_cycle", "restrict_transport_directionality"],
        )
    if isinstance(cert, FarkasCertificate):
        num, den = cert.rhs_dot_product
        return RepairSufficientState(
            verdict_channel="DEFINITIVE_INFEASIBILITY_CERTIFIED",
            violated_invariant_channel="EXACT_FARKAS_POLYTOPE_INFEASIBILITY",
            witness_support_channel=list(cert.support_constraints),
            quantitative_gap_channel={"farkas_rhs_dot": num / den},
            allowed_repair_moves_channel=["prune_branch_proven_limit"],
        )
    if isinstance(cert, AtomMapFailureWitness):
        return RepairSufficientState(
            verdict_channel="VERIFIED_FALSIFICATION",
            violated_invariant_channel="CHEMO_GRAPH_RULE_CHECK",
            witness_support_channel=[cert.rxn_id],
            quantitative_gap_channel={"unmapped_count": float(len(cert.unmapped_atoms))},
            allowed_repair_moves_channel=["select_alternate_smarts_template"],
        )
    assert isinstance(cert, Z3MusCertificate)
    return RepairSufficientState(
        verdict_channel="VERIFIED_FALSIFICATION",
        violated_invariant_channel="Z3_FORMULA_OR_KINETIC_UNSAT",
        witness_support_channel=list(cert.unsat_core_labels),
        quantitative_gap_channel={"mus_size": float(len(cert.unsat_core_labels))},
        allowed_repair_moves_channel=["reconcile_species_formula_or_bounds"],
    )
