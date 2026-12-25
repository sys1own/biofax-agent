"""Layer 2 in-app executor for `biofax.sim_archive.v1`: model-spec builder, certified-domain box, 9-function ABI.

The numerical core is `sim.sim_core` (shared verbatim with the standalone Python bundle). Every in-app evaluation
additionally replays its FBA LPs in one batch through the compiled Rust runtime (`biofax_sim_cli`) so the UI can show a
real cross-solver parity delta (HiGHS vs Clarabel) next to each result.
"""

from __future__ import annotations

import json
import math
from typing import Any

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.schemas.sim_archive import (
    CertifiedDomainBox,
    DomainCheckResult,
    SimFunctionSpec,
)
from biofax_agent.sim import sim_core
from biofax_agent.sim.native_runtime import NativeRuntimeUnavailable, native_status, solve_lp_batch_native
from biofax_agent.sim.network_lp import MDF_ACTIVITY_ONE, build_flux_model
from biofax_agent.sim.sim_core import IN_DOMAIN, OUT_DOMAIN, Model, SimError, handle
from biofax_agent.storage.sealing import SealTag, seal_bytes

EXCHANGE_PREFIX = "EX_"
ATPM_ID = "ATPM_DEMAND"
CELL_VOLUME_L_GDW = 2.5e-3
SimError = SimError  # re-exported: the service maps it to HTTP 400


def _ledger_value(table: Any, key: str) -> Any:
    for rec in table.assumptions_ledger:
        if rec.key == key:
            return json.loads(rec.value_jcs)
    return None


def build_model_spec(bioir: BioIR, results: dict[str, Any], init_lock_seal: str) -> dict[str, Any]:
    """Portable `biofax.sim_model.v1` description of the sealed model (embedded in every emitted target)."""
    table = bioir.symbol_table
    fm = build_flux_model(table)
    lock = results["lock"]
    archetypes = list(bioir.body.target_archetypes)
    triplets = []
    for i, row in enumerate(fm.S):
        for j, q in enumerate(row):
            if q != 0:
                triplets.append([i, j, q.numerator, q.denominator])
    ent = {r.rxn_id: r for r in table.reactions}
    spec: dict[str, Any] = {
        "schema": "biofax.sim_model.v1",
        "bioir_seal": bioir.bioir_seal,
        "init_lock_seal": init_lock_seal,
        "chassis_profile": table.chassis_profile,
        "lock": {k: lock[k] for k in ("feedstock", "product", "uptake_max", "mu_min", "prod_min")},
        "species": list(fm.species),
        "rxn_ids": list(fm.rxn_ids),
        "is_exchange": [bool(ent[r].is_exchange) for r in fm.rxn_ids],
        "S": triplets,
        "lb": [None if math.isinf(v) else v for v in fm.lb],
        "ub": [None if math.isinf(v) else v for v in fm.ub],
        "feed_ex": f"{EXCHANGE_PREFIX}{lock['feedstock']}",
        "prod_ex": f"{EXCHANGE_PREFIX}{lock['product']}",
        "atpm_id": ATPM_ID,
        "ngam": float(_ledger_value(table, "ngam_atp_mmol_gdw_h") or 0.0),
        "gam": float(_ledger_value(table, "gam_atp_mmol_gdw") or 0.0),
        "archetypes": archetypes,
        "mdf": {
            "dg0": [ent[r].dg0_prime_kj_mol for r in fm.rxn_ids],
            "conc_bounds_M": [[float(s.conc_bounds_M[0]), float(s.conc_bounds_M[1])] for s in table.species],
            "ratio_pins": [[a, b, float(lo), float(hi)] for a, b, lo, hi in table.cofactor_ratio_bounds],
            "temp_k": float(next(iter(table.compartment_env.values()), {}).get("T_K", 310.15)),
            "activity_one": sorted(MDF_ACTIVITY_ONE),
        },
        "reference_flux": {k: float(v) for k, v in sorted((results.get("flux") or {}).items())},
        "ecm": None,
        "ode": None,
    }
    if "CONVEX_ECM_ALLOCATION" in archetypes:
        spec["ecm"] = {
            "kcat_s_inv": [None if ent[r].kcat_fwd_s_inv is None else float(ent[r].kcat_fwd_s_inv[0]) for r in fm.rxn_ids],
            "mw_kda": [None if ent[r].enzyme_mw_kda is None else float(ent[r].enzyme_mw_kda) for r in fm.rxn_ids],
            "proteome_budget_g_gdw": table.proteome_budget_g_gdw,
            "osmotic_ceiling_M": table.osmotic_ceiling_M,
        }
    if "ODE_PDE" in archetypes:
        spec["ode"] = {"cell_volume_l_gdw": CELL_VOLUME_L_GDW, "integrator": "MPRK22(1.0)"}
    return spec


def model_spec_bytes(spec: dict[str, Any]) -> bytes:
    return (json.dumps(spec, sort_keys=True, indent=1, allow_nan=False) + "\n").encode("utf-8")


def spec_seal(spec: dict[str, Any]) -> str:
    return seal_bytes(SealTag.SIM_ARCHIVE_ARTIFACT, model_spec_bytes(spec))


def growth_model_of(spec: dict[str, Any]) -> str:
    """`gam_atp_proxy` when the sealed chassis pack carries a growth-associated ATP demand, else `none` (mu_min cannot bind)."""
    return "gam_atp_proxy" if float(spec.get("gam") or 0.0) > 0.0 else "none"


# Archetypes the LP-only simulator cannot evaluate (standalone targets fail closed for them; the in-app run says so explicitly).
LP_ONLY_CAVEAT_ARCHETYPES: dict[str, str] = {
    "MILP_THERMO_LOOPLESS": "loopless / MILP thermodynamic feasibility (integer flux-direction constraints)",
    "CHEMO_GRAPH_RULE_CHECK": "chemistry graph-rule (SMARTS) checks",
}


def scope_caveat_for(archetypes: list[str] | tuple[str, ...]) -> str | None:
    omitted = [f"{a} ({LP_ONLY_CAVEAT_ARCHETYPES[a]})" for a in archetypes if a in LP_ONLY_CAVEAT_ARCHETYPES]
    if not omitted:
        return None
    return ("LP-only evaluation: this model also carries " + "; ".join(omitted) + ", which the simulator does NOT evaluate. Results are "
            "continuous-LP flux / MDF bounds of the sealed network, not MILP or chemistry-rule certificates; standalone targets fail closed.")


def growth_note_for(growth_model: str, mu_min: float | None = None) -> str | None:
    if growth_model != "none":
        return None
    return ("This chassis pack carries no growth-associated ATP demand, so `mu_min` is informational: it does not constrain the "
            "model and sweeps over it are flat. Only the pathway block is certified (host genome-scale presence unchecked).")


def scope_qualifier_for(chassis: str, certification_scope: str, growth_model: str) -> str:
    growth = ("growth coupled through the sealed GAM/NGAM ATP-demand proxy" if growth_model == "gam_atp_proxy"
              else "no growth model: mu_min is informational (CERTIFIED_PATHWAY_ONLY)")
    return f"{certification_scope or 'PATHWAY_ONLY_CHASSIS_UNCHECKED'} on {chassis}; {growth}"


def build_certified_domain_box(lock: dict[str, Any], init_lock_seal: str, growth_model: str = "gam_atp_proxy") -> CertifiedDomainBox:
    return CertifiedDomainBox(
        uptake_max=float(lock["uptake_max"]), mu_min=float(lock["mu_min"]), feedstock=str(lock["feedstock"]),
        product=str(lock["product"]), init_lock_seal=init_lock_seal, growth_model=growth_model,  # type: ignore[arg-type]
        mu_min_binding=growth_model != "none",
    )


def check_certified_domain(
    spec: dict[str, Any], glucose_uptake: float, mu_min: float, bound_overrides: dict[str, tuple[float, float]] | None = None
) -> DomainCheckResult:
    r = sim_core.check_domain(Model(spec), float(glucose_uptake), float(mu_min), bound_overrides or {})
    return DomainCheckResult(**r)


_ARG_DOCS: dict[str, dict[str, str]] = {
    "probe": {"glucose_uptake": "feedstock uptake ceiling (mmol/gDW/h)", "mu_min": "minimum growth (1/h, ATP-demand proxy)",
              "bound_overrides": "{rxn_id: [lo, hi]} reaction bound overrides"},
    "sweep_1d": {"axis": "glucose_uptake | mu_min", "start": "number", "stop": "number", "steps": "2..201"},
    "sweep_2d": {"x_axis": "axis", "y_axis": "axis", "x_start": "", "x_stop": "", "x_steps": "2..41", "y_start": "", "y_stop": "", "y_steps": "2..41"},
    "sensitivity": {"glucose_uptake": "operating point", "mu_min": "operating point"},
    "bound_scan": {"levels": "capacity fractions, default [0, 0.25, 0.5]"},
    "trajectory": {"t_end_h": "horizon (h)", "steps": "4..5000", "perturbation": "initial pool factor", "flux_scale": "0..10"},
    "pareto_query": {"n_points": "2..101", "glucose_uptake": "uptake ceiling"},
}


def derive_supported_functions(active_archetypes: list[str] | tuple[str, ...]) -> list[SimFunctionSpec]:
    """The 7 simulator functions; `trajectory` is enabled only when the ODE_PDE archetype is active."""
    out = []
    for name in ("probe", "sweep_1d", "sweep_2d", "sensitivity", "bound_scan", "trajectory", "pareto_query"):
        if name == "trajectory" and "ODE_PDE" not in active_archetypes:
            out.append(SimFunctionSpec(
                name=name, enabled=False, args=_ARG_DOCS[name],
                reason="Trajectory requires the ODE_PDE archetype, which is not active for this certified model."))
        else:
            out.append(SimFunctionSpec(name=name, enabled=True, args=_ARG_DOCS[name]))
    return out


# ------------------------------------------------------------------------------------------ native replay
def _native_problems(m: Model, rec: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for i in range(m.n_m):
        terms = [[j, float(a)] for j, a in m.S_frac[i]]
        if terms:
            rows.append({"terms": terms, "lb": 0.0, "ub": 0.0})
    probs = []
    for e in rec:
        probs.append({"c": e["c"], "col_lb": [None if math.isinf(v) else v for v in e["lb"]],
                      "col_ub": [None if math.isinf(v) else v for v in e["ub"]], "rows": rows, "maximize": e["maximize"]})
    return probs


def native_cross_check(m: Model, rec: list[dict[str, Any]]) -> dict[str, Any]:
    """Replay every recorded FBA LP in ONE Rust batch and report the worst objective discrepancy vs the HiGHS oracle."""
    if not rec:
        return {"available": False, "detail": "no LPs to replay"}
    st = native_status()
    if not st["available"]:
        return {"available": False, "detail": st.get("detail", "native runtime unavailable")}
    try:
        res = solve_lp_batch_native(_native_problems(m, rec))["results"]
    except NativeRuntimeUnavailable as exc:
        return {"available": False, "detail": str(exc)}
    worst, mism = 0.0, 0
    for e, r in zip(rec, res):
        py_ok, nat_ok = e.get("py_status") == "OPTIMAL", r["status"] == "OPTIMAL"
        if py_ok != nat_ok:
            mism += 1
        elif py_ok and r["objective"] is not None:
            worst = max(worst, abs(e["py_objective"] - r["objective"]))
    return {"available": True, "runtime": st.get("version", "biofax_sim_cli"), "n_problems": len(rec), "max_abs_err": worst,
            "status_mismatches": mism}


class ArchiveRuntime:
    """In-app execution of a sealed `model_spec.json` (zero LLM tokens)."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.model = Model(spec)

    def info(self) -> dict[str, Any]:
        return handle(self.model, {"function": "info", "args": {}})["result"]

    def run(self, function: str, args: dict[str, Any] | None = None, native_parity: bool = True) -> dict[str, Any]:
        rec: list[dict[str, Any]] = []
        resp = handle(self.model, {"function": function, "args": {} if args is None else args}, rec)
        if native_parity and function not in ("info", "batch", "trajectory"):
            resp["native_parity"] = native_cross_check(self.model, rec[:2000])
        return resp

    def batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        return handle(self.model, {"function": "batch", "args": {"requests": requests}})


# --------------------------------------------------------------------------------------- parity request set
def _splitmix64(state: int) -> tuple[int, int]:
    state = (state + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = state
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return state, z ^ (z >> 31)


def parity_requests(spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Deterministic differential-parity batch: 32 SplitMix64 probes (26 in-domain + 6 out-of-domain) + sweep_1d + bound_scan
    (+ trajectory when ODE_PDE is active). Seeded from the first 16 hex digits of the BioIR seal."""
    lock = spec["lock"]
    umax, mfloor = float(lock["uptake_max"]), float(lock["mu_min"])
    state = int((spec.get("bioir_seal") or "0")[:16] or "0", 16)

    def u() -> float:
        nonlocal state
        state, z = _splitmix64(state)
        return (z >> 11) * (1.0 / (1 << 53))

    reqs: list[dict[str, Any]] = []
    for _ in range(26):
        a, b = u(), u()
        mu = mfloor * (1.0 + 0.5 * b) if mfloor > 0 else 0.1 * b
        reqs.append({"function": "probe", "args": {"glucose_uptake": umax * (0.2 + 0.8 * a), "mu_min": mu}})
    for k in range(6):
        a, b = u(), u()
        if k % 2 == 0 or mfloor <= 0:
            reqs.append({"function": "probe", "args": {"glucose_uptake": umax * (1.1 + 0.9 * a), "mu_min": mfloor}})
        else:
            reqs.append({"function": "probe", "args": {"glucose_uptake": umax * (0.3 + 0.7 * a), "mu_min": mfloor * 0.9 * b}})
    reqs.append({"function": "sweep_1d", "args": {"axis": "glucose_uptake", "start": 0.0, "stop": 1.4 * umax, "steps": 7}})
    reqs.append({"function": "bound_scan", "args": {"levels": [0.0, 0.25, 0.5]}})
    if spec.get("ode") and "ODE_PDE" in spec.get("archetypes", []):
        reqs.append({"function": "trajectory", "args": {}})
    return reqs, {"probe_total": 32, "n_out_of_domain": 6}


__all__ = [
    "ArchiveRuntime", "IN_DOMAIN", "LP_ONLY_CAVEAT_ARCHETYPES", "growth_model_of", "growth_note_for", "scope_caveat_for", "scope_qualifier_for", "OUT_DOMAIN", "SimError", "build_certified_domain_box", "build_model_spec",
    "check_certified_domain", "derive_supported_functions", "model_spec_bytes", "native_cross_check", "parity_requests",
    "spec_seal",
]
