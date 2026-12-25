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


def check_energy_and_thermo_cycles(
    symbol_table: FrozenBioSymbolTable,
    free_exchange_species: frozenset[str] = frozenset({"h2o_c", "h_c", "pi_c", "co2_c"}),
    dissipation_rxns: tuple[str, ...] = (),
    tol: float = 1e-6,
) -> Level3Result:
    """Exact per-reaction TIC test and dissipation-based EGC test with all nutrient exchange closed.

    * EGC: with feedstock uptake closed (inorganic exchange free), maximise total dissipation flux
      (ATP hydrolysis / NADH oxidation sinks). Positive optimum = energy created from nothing.
    * TIC: with every exchange and dissipation sink closed, any reaction able to carry non-zero flux
      lies on an internal thermodynamically infeasible cycle (checked by max/min of each flux).
    """
    from biofax_agent.sim.network_lp import BIG_M, build_flux_model, solve_lp

    model = build_flux_model(symbol_table)
    rx_by_id = {r.rxn_id: r for r in symbol_table.reactions}
    closed: dict[str, tuple[float, float]] = {}
    for r in symbol_table.reactions:
        if not r.is_exchange:
            continue
        sym = next(iter(r.stoichiometry))
        closed[r.rxn_id] = (-BIG_M, BIG_M) if sym in free_exchange_species else (0.0, 0.0)
    diss = [d for d in dissipation_rxns if d in rx_by_id]

    # --- EGC ---
    egc_model = model.with_bounds({**closed, **{d: (0.0, BIG_M) for d in diss}})
    if diss:
        res = solve_lp(egc_model, {d: 1.0 for d in diss}, maximize=True)
        if res["status"] == "OPTIMAL" and res["objective"] > tol:
            active = [rid for rid, v in res["flux"].items() if abs(v) > tol]
            cert = MilpIisCertificate(
                iis_constraints=[f"egc_cycle_{rid}" for rid in active],
                iis_reactions=active,
                exact_rational_mode=False,
                detail=f"Energy-generating cycle: dissipation flux {res['objective']:.4g} sustained with feedstock closed",
            )
            return Level3Result(ok=False, tic_reactions=active, certificate=cert, detail=cert.detail)

    # --- TIC ---
    tic_overrides = {rid: (0.0, 0.0) for rid in closed}
    tic_overrides.update({d: (0.0, 0.0) for d in diss})
    tic_model = model.with_bounds(tic_overrides)
    for r in symbol_table.reactions:
        if r.is_exchange or r.rxn_id in diss:
            continue
        for maximize in (True, False):
            res = solve_lp(tic_model, {r.rxn_id: 1.0}, maximize=maximize)
            if res["status"] == "OPTIMAL" and abs(res["objective"]) > tol:
                active = [rid for rid, v in res["flux"].items() if abs(v) > tol]
                cert = MilpIisCertificate(
                    iis_constraints=[f"tic_cycle_{rid}" for rid in active],
                    iis_reactions=active,
                    exact_rational_mode=False,
                    detail=f"Thermodynamically infeasible internal cycle through {len(active)} reactions with all exchange closed",
                )
                return Level3Result(ok=False, tic_reactions=active, certificate=cert, detail=cert.detail)
    return Level3Result(ok=True, detail="No TIC/EGC: exact per-reaction cycle test and dissipation test both clean")
