"""Frozen Core single-source contract for the 10 Universal Mathematical Archetypes."""

from __future__ import annotations

from enum import Enum


class UniversalArchetype(str, Enum):
    # Inherited core archetypes (verbatim semantics)
    ALGEBRAIC_CLOSURE = "ALGEBRAIC_CLOSURE"
    PARAM_SWEEP = "PARAM_SWEEP"
    ODE_PDE = "ODE_PDE"
    FIXED_POINT = "FIXED_POINT"
    MONTE_CARLO = "MONTE_CARLO"
    # New universal biochemical archetypes
    EXACT_RATIONAL_CONSERVATION = "EXACT_RATIONAL_CONSERVATION"
    CONIC_LP_FLUX = "CONIC_LP_FLUX"
    MILP_THERMO_LOOPLESS = "MILP_THERMO_LOOPLESS"
    CONVEX_ECM_ALLOCATION = "CONVEX_ECM_ALLOCATION"
    CHEMO_GRAPH_RULE_CHECK = "CHEMO_GRAPH_RULE_CHECK"


CERTIFIED_PROOF_MODES: dict[UniversalArchetype, tuple[str, ...]] = {
    UniversalArchetype.ALGEBRAIC_CLOSURE: ("DUAL_MODE1_UNIVERSAL_UNSAT", "EXACT_Q_CONSERVATION"),
    UniversalArchetype.PARAM_SWEEP: ("INTERVAL_F64_KKT_CHECK", "EXACT_RATIONAL_FARKAS"),
    UniversalArchetype.ODE_PDE: ("MPRK22_ROS2_RHO_CONV", "KRAWCZYK_HURWITZ"),
    UniversalArchetype.FIXED_POINT: ("KRAWCZYK_HURWITZ", "DEUFHARD_NEWTON_CERT"),
    UniversalArchetype.MONTE_CARLO: ("MC_CLOPPER_PEARSON",),
    UniversalArchetype.EXACT_RATIONAL_CONSERVATION: ("EXACT_Q_CONSERVATION", "Z3_MCC_UNSAT_CORE"),
    UniversalArchetype.CONIC_LP_FLUX: ("EXACT_RATIONAL_FARKAS", "NEUMAIER_SAFE_DUAL", "CLARABEL_HSDE_CONIC"),
    UniversalArchetype.MILP_THERMO_LOOPLESS: ("SCIP_VIPR_EXACT", "SCIP_EXACT_MILP_IIS", "LOOP_CERT_ZERO"),
    UniversalArchetype.CONVEX_ECM_ALLOCATION: ("CLARABEL_HSDE_CONIC", "INTERVAL_F64_KKT_CHECK"),
    UniversalArchetype.CHEMO_GRAPH_RULE_CHECK: ("RDKIT_SMARTS_EXACT_MATCH", "ATOM_MAP_FAILURE_WITNESS"),
}
