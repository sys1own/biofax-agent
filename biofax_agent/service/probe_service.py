"""Zero-LLM-token instant probe executed on the project's own compiled model (HiGHS oracle + Rust runtime)."""

from __future__ import annotations

import json
from typing import Any

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.sim.native_runtime import NativeRuntimeUnavailable, native_status, solve_lp_batch_native
from biofax_agent.sim.network_lp import (
    build_flux_model,
    mdf_analysis,
    operating_point_model,
    solve_lp,
    to_native_problem,
)

EXCHANGE_PREFIX = "EX_"
PROBE_PARAMS = frozenset({"glucose_uptake", "mu_min"})


def _ledger_value(table: Any, key: str) -> Any:
    for rec in table.assumptions_ledger:
        if rec.key == key:
            return json.loads(rec.value_jcs)
    return None


def run_model_probe(bioir_json: dict[str, Any], lock: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """Re-solve the project's sealed model at a new operating point; never touches the LLM.

    params: glucose_uptake (mmol/gDW/h feedstock uptake ceiling), mu_min (1/h via the ATP-demand proxy).
    """
    unknown = sorted(set(params) - PROBE_PARAMS)
    if unknown:
        raise ValueError(f"unknown probe parameter(s): {', '.join(unknown)}; allowed: {', '.join(sorted(PROBE_PARAMS))}")
    bioir = BioIR.model_validate(bioir_json)
    table = bioir.symbol_table
    model = build_flux_model(table)
    feed_ex = f"{EXCHANGE_PREFIX}{lock['feedstock']}"
    prod_ex = f"{EXCHANGE_PREFIX}{lock['product']}"
    ngam = float(_ledger_value(table, "ngam_atp_mmol_gdw_h") or 0.0)
    gam = float(_ledger_value(table, "gam_atp_mmol_gdw") or 0.0)
    try:
        uptake = float(params.get("glucose_uptake", lock["uptake_max"]))
        mu_min = float(params.get("mu_min", lock["mu_min"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("glucose_uptake and mu_min must be numbers") from exc
    if not (0.0 <= uptake <= 1000.0) or not (0.0 <= mu_min <= 10.0):
        raise ValueError("glucose_uptake must be in [0, 1000] and mu_min in [0, 10]")
    probe_model = operating_point_model(model, feed_ex, uptake, "ATPM_DEMAND", ngam, gam, mu_min)

    py = solve_lp(probe_model, {prod_ex: 1.0}, maximize=True)
    out: dict[str, Any] = {
        "llm_tokens_used": 0,
        "model_seal": bioir.bioir_seal,
        "glucose_uptake": uptake,
        "mu_min": mu_min,
        "fba_status": py["status"],
        "v_prod_max": round(py["objective"], 6) if py["status"] == "OPTIMAL" else None,
    }
    if py["status"] == "OPTIMAL":
        mdf = mdf_analysis(
            table,
            py["flux"],
            ratio_pins={(n, d): (lo, hi) for n, d, lo, hi in table.cofactor_ratio_bounds},
        )
        out["mdf_status"] = mdf["status"]
        out["mdf_kj_mol"] = round(mdf["mdf_kj_mol"], 6) if mdf.get("mdf_kj_mol") is not None else None
        out["mdf_min_flux"] = mdf.get("min_flux")
        out["mdf_support_sensitivity"] = (mdf.get("support_sensitivity") or {}).get("status")
        out["active_reactions"] = sum(1 for r in table.reactions if not r.is_exchange and abs(py["flux"].get(r.rxn_id, 0.0)) > 1e-9)
    st = native_status()
    out["native_runtime"] = st
    if st["available"]:
        try:
            nat = solve_lp_batch_native([to_native_problem(probe_model, {prod_ex: 1.0}, True)])["results"][0]
            out["native_status"] = nat["status"]
            out["native_v_prod_max"] = round(nat["objective"], 6) if nat["objective"] is not None else None
            if py["status"] == "OPTIMAL" and nat["objective"] is not None:
                out["parity_abs_err"] = abs(py["objective"] - nat["objective"])
        except NativeRuntimeUnavailable as exc:
            out["native_error"] = str(exc)
    return out
