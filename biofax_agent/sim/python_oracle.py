"""Deterministic Python reference oracle (HiGHS LP via SciPy, MDF, ECM + osmotic ceiling, MPRK22)."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy.optimize import linprog

R_GAS_KJ_MOL_K = 8.314462618e-3


def solve_fba_highs(
    c: list[float],
    A_eq: list[list[float]] | None = None,
    b_eq: list[float] | None = None,
    A_ub: list[list[float]] | None = None,
    b_ub: list[float] | None = None,
    bounds: list[tuple[float | None, float | None]] | None = None,
    maximize: bool = True,
) -> dict[str, Any]:
    """Deterministic HiGHS LP solve for FBA / Hybrid Equilibrated External Proteome Block."""
    c_arr = np.array(c, dtype=float)
    if maximize:
        c_arr = -c_arr
    res = linprog(
        c=c_arr,
        A_ub=np.array(A_ub, dtype=float) if A_ub else None,
        b_ub=np.array(b_ub, dtype=float) if b_ub else None,
        A_eq=np.array(A_eq, dtype=float) if A_eq else None,
        b_eq=np.array(b_eq, dtype=float) if b_eq else None,
        bounds=bounds,
        method="highs",
    )
    if res.success:
        obj = float(-res.fun if maximize else res.fun)
        return {
            "status": "OPTIMAL",
            "objective": obj,
            "primal": [float(v) for v in res.x],
            "ineq_marginals": [float(v) for v in res.ineqlin.marginals] if res.ineqlin is not None else [],
        }
    if res.status == 2:
        return {"status": "INFEASIBLE", "objective": math.nan, "primal": [], "message": res.message}
    return {"status": "INCONCLUSIVE", "objective": math.nan, "primal": [], "message": res.message}


def solve_mdf_highs(
    dg0_prime_kj_mol: list[float],
    stoich_rows: list[list[float]],
    ln_c_bounds: list[tuple[float, float]],
    temp_k: float = 310.15,
    cofactor_ratio_ln_bounds: list[tuple[int, int, float, float]] | None = None,
) -> dict[str, Any]:
    """Solve Max-min Driving Force (MDF) LP:
    max B  s.t.  B + dg0_i + RT * (S_i . ln_c) <= 0  for all reactions i,
                 ln_c_lo <= ln_c <= ln_c_hi,
                 optional pinned cofactor ratio bounds ln_lo <= ln_c[num] - ln_c[den] <= ln_hi.
    """
    rt = R_GAS_KJ_MOL_K * temp_k
    n_met = len(ln_c_bounds)
    # Variables: [B, ln_c_0, ..., ln_c_{n_met-1}]
    c = [1.0] + [0.0] * n_met
    A_ub: list[list[float]] = []
    b_ub: list[float] = []

    for i, dg0 in enumerate(dg0_prime_kj_mol):
        row = [1.0] + [rt * float(stoich_rows[i][j]) for j in range(n_met)]
        A_ub.append(row)
        b_ub.append(-float(dg0))

    if cofactor_ratio_ln_bounds:
        for num_idx, den_idx, ln_lo, ln_hi in cofactor_ratio_ln_bounds:
            # ln_c[num] - ln_c[den] <= ln_hi
            r_hi = [0.0] * (n_met + 1)
            r_hi[1 + num_idx] = 1.0
            r_hi[1 + den_idx] = -1.0
            A_ub.append(r_hi)
            b_ub.append(float(ln_hi))
            # -ln_c[num] + ln_c[den] <= -ln_lo
            r_lo = [0.0] * (n_met + 1)
            r_lo[1 + num_idx] = -1.0
            r_lo[1 + den_idx] = 1.0
            A_ub.append(r_lo)
            b_ub.append(-float(ln_lo))

    bounds = [(None, None)] + [(float(lo), float(hi)) for lo, hi in ln_c_bounds]
    res = solve_fba_highs(c=c, A_ub=A_ub, b_ub=b_ub, bounds=bounds, maximize=True)
    if res["status"] == "OPTIMAL":
        mdf = res["primal"][0]
        ln_c = res["primal"][1:]
        marginals = res.get("ineq_marginals", [])
        rxn_shadows = [abs(marginals[i]) if i < len(marginals) else 0.0 for i in range(len(dg0_prime_kj_mol))]
        bottlenecks = [i for i, sh in enumerate(rxn_shadows) if sh > 1e-6]
        return {
            "status": "OPTIMAL",
            "mdf_kj_mol": mdf,
            "ln_c": ln_c,
            "shadow_prices": rxn_shadows,
            "bottleneck_indices": bottlenecks,
        }
    return {"status": res["status"], "mdf_kj_mol": math.nan, "ln_c": [], "shadow_prices": [], "bottleneck_indices": []}


def solve_ecm_with_osmotic_ceiling(
    fluxes: list[float],
    kcat_s_inv: list[float],
    mw_kda: list[float],
    dg0_prime_kj_mol: list[float],
    stoich_rows: list[list[float]],
    ln_c_bounds: list[tuple[float, float]],
    proteome_budget_g_gdw: float,
    osmotic_ceiling_M: float | None = None,
    temp_k: float = 310.15,
) -> dict[str, Any]:
    """Evaluate exact Enzyme Cost Minimization (ECM) at MDF-optimal log-concentrations with osmotic ceiling."""
    mdf_res = solve_mdf_highs(dg0_prime_kj_mol, stoich_rows, ln_c_bounds, temp_k=temp_k)
    if mdf_res["status"] != "OPTIMAL" or mdf_res["mdf_kj_mol"] <= 1e-6:
        return {
            "status": "INFEASIBLE",
            "reason": "non_positive_driving_force",
            "mdf_kj_mol": mdf_res.get("mdf_kj_mol", math.nan),
        }

    rt = R_GAS_KJ_MOL_K * temp_k
    ln_c = mdf_res["ln_c"]
    total_osm_M = sum(math.exp(x) for x in ln_c)
    if osmotic_ceiling_M is not None and total_osm_M > osmotic_ceiling_M + 1e-9:
        return {
            "status": "INFEASIBLE",
            "reason": "osmotic_ceiling_exceeded",
            "total_osm_M": total_osm_M,
            "osmotic_ceiling_M": osmotic_ceiling_M,
        }

    total_mass = 0.0
    per_rxn_mass: list[float] = []
    for i, v in enumerate(fluxes):
        df = -(dg0_prime_kj_mol[i] + rt * sum(stoich_rows[i][j] * ln_c[j] for j in range(len(ln_c))))
        if df <= 1e-6:
            return {"status": "INFEASIBLE", "reason": f"near_equilibrium_stall_rxn_{i}", "driving_force": df}
        thermo_factor = 1.0 / (1.0 - math.exp(-df / rt))
        e_mass = (abs(v) / 3.6e6) * (mw_kda[i] * 1000.0) / max(kcat_s_inv[i], 1e-9) * thermo_factor
        per_rxn_mass.append(e_mass)
        total_mass += e_mass

    feasible = total_mass <= proteome_budget_g_gdw + 1e-9
    return {
        "status": "OPTIMAL" if feasible else "INFEASIBLE",
        "reason": "ok" if feasible else "proteome_budget_exceeded",
        "total_enzyme_mass_g_gdw": total_mass,
        "proteome_budget_g_gdw": proteome_budget_g_gdw,
        "per_rxn_mass": per_rxn_mass,
        "total_osm_M": total_osm_M,
        "mdf_kj_mol": mdf_res["mdf_kj_mol"],
    }
