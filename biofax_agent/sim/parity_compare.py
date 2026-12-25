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


# ------------------------------------------------------------------------------------ negative-vector conformance
# One strict argument contract for the in-app runtime and every standalone target. Each vector is a *raw JSON request text* (so
# the non-finite literals NaN / Infinity / 1e999 that a Python dict cannot carry are exercised too) that every target must
# reject: ok=false, a typed error and a non-zero exit -- never a silent coercion to a default and never a crash.
LITERAL_CODES = ("BAD_ARGUMENT", "BAD_REQUEST")  # a strict RFC-8259 parser may refuse NaN / overflow before the argument layer
ARG = ("BAD_ARGUMENT",)


def negative_vectors(rxn_id: str) -> list[dict[str, Any]]:
    """The deterministic negative corpus. `rxn_id` is any reaction id of the sealed model (used for bound_overrides)."""
    def req(function: str, args_json: str) -> str:
        return '{"function": "%s", "args": %s}' % (function, args_json)

    q = '"%s"' % rxn_id
    v: list[tuple[str, str, tuple[str, ...]]] = []

    def add(name: str, function: str, args_json: str, codes: tuple[str, ...] = ARG) -> None:
        v.append((name, req(function, args_json), codes))

    add("uptake_nan_literal", "probe", '{"glucose_uptake": NaN}', LITERAL_CODES)
    add("uptake_inf_literal", "probe", '{"glucose_uptake": Infinity}', LITERAL_CODES)
    add("uptake_neg_inf_literal", "probe", '{"glucose_uptake": -Infinity}', LITERAL_CODES)
    add("uptake_overflow_literal", "probe", '{"glucose_uptake": 1e999}', LITERAL_CODES)
    add("mu_neg_overflow_literal", "probe", '{"mu_min": -1e999}', LITERAL_CODES)
    add("uptake_null", "probe", '{"glucose_uptake": null}')
    add("mu_bool", "probe", '{"mu_min": true}')
    add("uptake_string_number", "probe", '{"glucose_uptake": "5"}')
    add("uptake_string_nan", "probe", '{"glucose_uptake": "nan"}')
    add("uptake_negative", "probe", '{"glucose_uptake": -1}')
    add("uptake_above_range", "probe", '{"glucose_uptake": 1000.5}')
    add("mu_above_range", "probe", '{"mu_min": 10.5}')
    add("include_flux_string", "probe", '{"include_flux": "yes"}')
    add("unknown_probe_argument", "probe", '{"glucose_upake": 5}')
    add("overrides_null", "probe", '{"bound_overrides": null}')
    add("overrides_array", "probe", '{"bound_overrides": []}')
    add("overrides_string", "probe", '{"bound_overrides": "x"}')
    add("overrides_number", "probe", '{"bound_overrides": 5}')
    add("overrides_unknown_reaction", "probe", '{"bound_overrides": {"__no_such_rxn__": [0, 1]}}')
    add("overrides_pair_overflow", "probe", '{"bound_overrides": {%s: [0, 1e999]}}' % q, LITERAL_CODES)
    add("overrides_pair_nan", "probe", '{"bound_overrides": {%s: [NaN, 1]}}' % q, LITERAL_CODES)
    add("overrides_pair_not_array", "probe", '{"bound_overrides": {%s: 5}}' % q)
    add("overrides_pair_short", "probe", '{"bound_overrides": {%s: [0]}}' % q)
    add("overrides_pair_long", "probe", '{"bound_overrides": {%s: [0, 1, 2]}}' % q)
    add("overrides_pair_string", "probe", '{"bound_overrides": {%s: ["0", "1"]}}' % q)
    add("overrides_pair_bool", "probe", '{"bound_overrides": {%s: [false, true]}}' % q)
    add("overrides_pair_null", "probe", '{"bound_overrides": {%s: [null, 1]}}' % q)
    add("overrides_pair_inverted", "probe", '{"bound_overrides": {%s: [2, 1]}}' % q)
    add("sensitivity_overrides_array", "sensitivity", '{"bound_overrides": []}')
    add("steps_float", "sweep_1d", '{"steps": 5.5}')
    add("steps_integral_float", "sweep_1d", '{"steps": 5.0}')
    add("steps_exponent_literal", "sweep_1d", '{"steps": 1e1}')
    add("steps_bool", "sweep_1d", '{"steps": true}')
    add("steps_string", "sweep_1d", '{"steps": "5"}')
    add("steps_null", "sweep_1d", '{"steps": null}')
    add("steps_zero", "sweep_1d", '{"steps": 0}')
    add("steps_one", "sweep_1d", '{"steps": 1}')
    add("steps_negative", "sweep_1d", '{"steps": -3}')
    add("steps_above_range", "sweep_1d", '{"steps": 202}')
    add("sweep_start_nan", "sweep_1d", '{"start": NaN}', LITERAL_CODES)
    add("sweep_stop_string", "sweep_1d", '{"stop": "7"}')
    add("sweep_axis_number", "sweep_1d", '{"axis": 5}')
    add("sweep_axis_unknown", "sweep_1d", '{"axis": "bogus"}')
    add("sweep2d_x_steps_float", "sweep_2d", '{"x_steps": 3.5}')
    add("sweep2d_y_steps_bool", "sweep_2d", '{"y_steps": false}')
    add("sweep2d_same_axis", "sweep_2d", '{"x_axis": "mu_min", "y_axis": "mu_min"}')
    add("levels_not_list", "bound_scan", '{"levels": 0.25}')
    add("levels_null", "bound_scan", '{"levels": null}')
    add("levels_empty", "bound_scan", '{"levels": []}')
    add("levels_too_many", "bound_scan", '{"levels": [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]}')
    add("levels_bool", "bound_scan", '{"levels": [true]}')
    add("levels_string", "bound_scan", '{"levels": ["0.25"]}')
    add("levels_one", "bound_scan", '{"levels": [1.0]}')
    add("levels_negative", "bound_scan", '{"levels": [-0.1]}')
    add("levels_nan", "bound_scan", '{"levels": [NaN]}', LITERAL_CODES)
    add("pareto_n_points_float", "pareto_query", '{"n_points": 9.5}')
    add("pareto_n_points_one", "pareto_query", '{"n_points": 1}')
    add("pareto_uptake_null", "pareto_query", '{"glucose_uptake": null}')
    v.append(("args_is_array", '{"function": "probe", "args": []}', ("BAD_REQUEST",)))
    v.append(("args_is_string", '{"function": "probe", "args": "x"}', ("BAD_REQUEST",)))
    v.append(("request_is_array", "[]", ("BAD_REQUEST",)))
    v.append(("unknown_function", '{"function": "frobnicate", "args": {}}', ("UNKNOWN_FUNCTION",)))
    return [{"name": n, "request": r, "codes": list(c)} for n, r, c in v]


def check_negative_response(vector: dict[str, Any], exit_code: int, stdout: str) -> str | None:
    """None when the target rejected `vector` as the contract demands, else a one-line description of the violation."""
    import json as _json

    try:
        body = _json.loads(stdout)
    except ValueError:
        return f"{vector['name']}: no JSON error body (exit {exit_code}, stdout {stdout[:80]!r})"
    if not isinstance(body, dict) or body.get("ok") is not False:
        return f"{vector['name']}: accepted an invalid request (silent coercion): {stdout[:120]!r}"
    code = (body.get("error") or {}).get("code")
    if code not in vector["codes"]:
        return f"{vector['name']}: error code {code!r}, expected one of {vector['codes']}"
    if exit_code == 0:
        return f"{vector['name']}: rejected with exit code 0 (must be non-zero)"
    return None


def run_negative_vectors(vectors: list[dict[str, Any]], run: Any) -> list[str]:
    """Execute the corpus against one target. `run(raw_request_text) -> (exit_code, stdout_text)`.

    Value-level vectors travel together in ONE `batch` (each item must come back as a typed error); vectors carrying a raw
    non-finite literal (NaN / Infinity / 1e999) cannot sit inside a batch because they are refused when the request is parsed,
    so each one gets its own process. Returns the list of contract violations (empty == conformant)."""
    import json as _json

    errs: list[str] = []
    batched = [v for v in vectors if v["codes"] != list(LITERAL_CODES)]
    literal = [v for v in vectors if v["codes"] == list(LITERAL_CODES)]
    if batched:
        code, out = run('{"function": "batch", "args": {"requests": [%s]}}' % ", ".join(v["request"] for v in batched))
        try:
            body = _json.loads(out)
        except ValueError:
            body = None
        rs = body.get("responses") if isinstance(body, dict) else None
        if not isinstance(rs, list) or len(rs) != len(batched):
            errs.append(f"negative batch: malformed or short response (exit {code}): {out[:160]!r}")
        else:
            for v, r in zip(batched, rs):
                e = check_negative_response(v, 2, _json.dumps(r))
                if e:
                    errs.append(e)
    for v in literal:
        code, out = run(v["request"])
        e = check_negative_response(v, code, out)
        if e:
            errs.append(e)
    return errs
