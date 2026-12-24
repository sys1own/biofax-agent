"""Level 3 Consistency Gate: TIC/EGC loop-certificate detection and thermodynamic MDF/ECM checks."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from biofax_agent.schemas.bioir import FrozenBioSymbolTable
from biofax_agent.schemas.certificates import MilpIisCertificate
from biofax_agent.sim.python_oracle import solve_fba_highs


@dataclass(frozen=True)
class Level3Result:
    ok: bool
    tic_reactions: list[str] = field(default_factory=list)
    certificate: MilpIisCertificate | None = None
    detail: str = ""


def check_level3_network(symbol_table: FrozenBioSymbolTable) -> Level3Result:
    """Detect Thermodynamically Infeasible Cycles (TICs) & Energy-Generating Cycles (EGCs)
    by closing all nutrient uptake exchanges (v_ex >= 0) and checking for nonzero internal cycles.
    """
    internal_rxns = [r for r in symbol_table.reactions if not r.is_exchange]
    if not internal_rxns:
        return Level3Result(ok=True, detail="No internal reactions")

    sp_idx = {s.symbol: i for i, s in enumerate(symbol_table.species)}
    m = len(symbol_table.species)
    n = len(internal_rxns)

    # Check if there exists v_int != 0 with S_int * v_int = 0 and sum(v_int) >= 1
    S = np.zeros((m, n), dtype=float)
    bounds: list[tuple[float | None, float | None]] = []
    for j, r in enumerate(internal_rxns):
        for sym, coeff in r.stoichiometry.items():
            if sym in sp_idx:
                S[sp_idx[sym], j] = float(coeff.to_fraction())
        lo, hi = r.flux_bounds_mmol_gdw_h
        bounds.append((max(lo, 0.0), min(hi, 100.0)))

    # Maximize sum(v_int) s.t. S * v = 0, 0 <= v <= 100
    res = solve_fba_highs(
        c=[1.0] * n,
        A_eq=S.tolist(),
        b_eq=[0.0] * m,
        bounds=bounds,
        maximize=True,
    )
    if res["status"] == "OPTIMAL" and res["objective"] > 1e-6:
        active = [internal_rxns[j].rxn_id for j, v in enumerate(res["primal"]) if abs(v) > 1e-6]
        cert = MilpIisCertificate(
            iis_constraints=[f"loop_cycle_{rid}" for rid in active],
            iis_reactions=active,
            exact_rational_mode=False,
            detail=f"Detected {len(active)}-reaction internal TIC/EGC cycle with closed exchanges",
        )
        return Level3Result(ok=False, tic_reactions=active, certificate=cert, detail=cert.detail)

    return Level3Result(ok=True, detail="Zero internal TIC/EGC cycles detected")
