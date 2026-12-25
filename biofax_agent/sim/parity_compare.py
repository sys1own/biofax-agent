"""Differential comparison of two `batch` responses of the `biofax.sim_archive.v1` ABI.

Standard library only (no biofax imports): this file is also embedded verbatim into every emitted `verify_parity.py`,
so a clean-room unzip is checked with exactly the comparison the archive builder used.
"""

from __future__ import annotations

import math
from typing import Any

FLUX_TOL = 1e-4
TRAJ_TOL = 1e-6


def _non_finite(obj: Any) -> int:
    if isinstance(obj, float):
        return 0 if math.isfinite(obj) else 1
    if isinstance(obj, dict):
        return sum(_non_finite(v) for v in obj.values())
    if isinstance(obj, list):
        return sum(_non_finite(v) for v in obj)
    return 0


def compare_batches(expected: dict[str, Any], actual: dict[str, Any], tol: float = FLUX_TOL, traj_tol: float = TRAJ_TOL) -> dict[str, Any]:
    st = {"status_match": 0, "status_total": 0, "domain_match": 0, "domain_total": 0, "max_abs_err": 0.0, "mdf_max_abs_err": 0.0,
          "traj_max_abs_err": 0.0, "ecm_max_abs_err": 0.0, "n_ecm": 0, "non_finite": _non_finite(actual), "n_probe": 0, "n_in_domain": 0, "n_out_of_domain": 0,
          "n_sweep_points": 0, "n_bound_scan_cells": 0, "n_trajectory": 0, "errors": [], "functions": []}

    def status(a: Any, b: Any) -> None:
        st["status_total"] += 1
        st["status_match"] += int(a == b)

    def domain(a: Any, b: Any) -> None:
        st["domain_total"] += 1
        st["domain_match"] += int(a == b)

    def delta(a: Any, b: Any, key: str = "max_abs_err") -> None:
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            st[key] = max(st[key], abs(float(a) - float(b)))

    er, ar = expected.get("responses", []), actual.get("responses", [])
    if len(er) != len(ar):
        st["errors"].append(f"response count {len(ar)} != {len(er)}")
    for e, a in zip(er, ar):
        fn = e.get("function")
        if fn not in st["functions"]:
            st["functions"].append(fn)
        if not (e.get("ok") and a.get("ok")):
            st["errors"].append(f"{fn}: ok flag differs ({e.get('ok')} vs {a.get('ok')})")
            continue
        domain(e.get("domain_status"), a.get("domain_status"))
        er_, ar_ = e["result"], a["result"]
        if fn == "probe":
            st["n_probe"] += 1
            st["n_in_domain" if e["domain_status"] == "IN_CERTIFIED_DOMAIN" else "n_out_of_domain"] += 1
            status(er_["fba_status"], ar_["fba_status"])
            delta(er_.get("v_prod_max"), ar_.get("v_prod_max"))
            delta(er_.get("mdf_kj_mol"), ar_.get("mdf_kj_mol"), "mdf_max_abs_err")
            if isinstance(er_.get("ecm"), dict):
                ee, ae = er_["ecm"], ar_.get("ecm") or {}
                st["n_ecm"] += 1
                status((ee.get("status"), ee.get("reason")), (ae.get("status"), ae.get("reason")))
                for key in ("total_enzyme_mass_g_gdw", "total_osm_M", "min_driving_force_kj_mol"):
                    delta(ee.get(key), ae.get(key), "ecm_max_abs_err")
        elif fn in ("sweep_1d", "pareto_query"):
            for pe, pa in zip(er_["points"], ar_["points"]):
                st["n_sweep_points"] += 1
                status(pe["fba_status"], pa["fba_status"])
                domain(pe["domain_status"], pa["domain_status"])
                delta(pe.get("v_prod_max", pe.get("v_prod")), pa.get("v_prod_max", pa.get("v_prod")))
        elif fn == "sweep_2d":
            for pe, pa in zip(er_["cells"], ar_["cells"]):
                st["n_sweep_points"] += 1
                status(pe["fba_status"], pa["fba_status"])
                domain(pe["domain_status"], pa["domain_status"])
                delta(pe.get("v_prod_max"), pa.get("v_prod_max"))
        elif fn == "bound_scan":
            ar_by = {r["rxn_id"]: r for r in ar_["reactions"]}
            status(sorted(r["rxn_id"] for r in er_["reactions"]), sorted(ar_by))
            for r in er_["reactions"]:
                o = ar_by.get(r["rxn_id"])
                if o is None:
                    continue
                for ce, ca in zip(r["cells"], o["cells"]):
                    st["n_bound_scan_cells"] += 1
                    status(ce["fba_status"], ca["fba_status"])
                    delta(ce.get("v_prod_max"), ca.get("v_prod_max"))
        elif fn == "trajectory":
            st["n_trajectory"] += 1
            status((er_["positivity_ok"], er_["rho_conv_ok"]), (ar_["positivity_ok"], ar_["rho_conv_ok"]))
            for k, v in er_["final_mM"].items():
                delta(v, ar_["final_mM"].get(k), "traj_max_abs_err")
            delta(er_["min_rho_conv"], ar_["min_rho_conv"], "traj_max_abs_err")
    st["passed"] = bool(
        not st["errors"] and st["non_finite"] == 0 and st["status_match"] == st["status_total"] and st["domain_match"] == st["domain_total"]
        and st["max_abs_err"] <= tol and st["ecm_max_abs_err"] <= tol and st["traj_max_abs_err"] <= traj_tol and st["status_total"] > 0
    )
    return st
