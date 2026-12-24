"""Zero-token instant physiological point probe (deterministic parity with Python oracle)."""

from __future__ import annotations

import math
from typing import Any

from biofax_agent.sim.python_oracle import (
    solve_ecm_with_osmotic_ceiling,
    solve_fba_highs,
    solve_mdf_highs,
)


def run_zero_token_probe(
    glucose_uptake: float = 10.0,
    mu_min: float = 0.2,
    dg0_prime_kj_mol: float = -16.7,
    proteome_budget_g_gdw: float = 0.50,
    osmotic_ceiling_M: float = 0.30,
) -> dict[str, Any]:
    """Evaluate growth-coupled flux, MDF, and ECM enzyme mass at zero LLM token cost."""
    fba = solve_fba_highs(
        c=[0.0, 1.0],
        A_ub=[[10.0, 1.0]],
        b_ub=[2.0 * glucose_uptake],
        bounds=[(mu_min, 2.0), (0.0, 2.0 * glucose_uptake)],
        maximize=True,
    )
    v_prod = fba["objective"] if fba["status"] == "OPTIMAL" else 0.0

    ln_bounds = [(math.log(1e-4), math.log(1e-2)), (math.log(1e-4), math.log(1e-2))]
    mdf = solve_mdf_highs([dg0_prime_kj_mol], [[-1.0, 1.0]], ln_bounds)
    ecm = solve_ecm_with_osmotic_ceiling(
        fluxes=[max(v_prod, 0.1)],
        kcat_s_inv=[120.0],
        mw_kda=[50.0],
        dg0_prime_kj_mol=[dg0_prime_kj_mol],
        stoich_rows=[[-1.0, 1.0]],
        ln_c_bounds=ln_bounds,
        proteome_budget_g_gdw=proteome_budget_g_gdw,
        osmotic_ceiling_M=osmotic_ceiling_M,
    )
    return {
        "llm_tokens_used": 0,
        "fba_status": fba["status"],
        "v_prod_max": round(v_prod, 6),
        "mu_min": mu_min,
        "mdf_kj_mol": round(mdf.get("mdf_kj_mol", 0.0), 6) if mdf["status"] == "OPTIMAL" else None,
        "ecm_status": ecm["status"],
        "enzyme_mass_g_gdw": round(ecm.get("total_enzyme_mass_g_gdw", 0.0), 6) if ecm["status"] == "OPTIMAL" else None,
        "total_osm_M": round(ecm.get("total_osm_M", 0.0), 6) if ecm["status"] == "OPTIMAL" else None,
    }
