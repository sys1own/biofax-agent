"""Portable deterministic multi-function metabolic simulator core (`biofax.sim_archive.v1` ABI).

This module imports NOTHING from `biofax_agent`: it needs only the standard library, numpy and scipy (HiGHS), so the
exact same file is (a) the in-app oracle behind `/simulator/run` and (b) emitted verbatim into every standalone
`sim_python.zip`.  Rust and C++20 targets re-implement these semantics and are held to this file by differential parity.

Wire contract (stdin/stdout JSON):  request  {"function": <name>, "args": {...}}
                                    response {"ok": true, "function", "domain_status", "domain_check", "result", "model_seal"}
Functions: info, probe, sweep_1d, sweep_2d, sensitivity, bound_scan, trajectory, pareto_query, batch
(+ the auxiliary total-function `math_eval`: {"ast": ..., "env": {...}} over the 25-operator math registry).
"""

from __future__ import annotations

import json
import math
import sys
from fractions import Fraction
from typing import Any

import numpy as np
from scipy.optimize import linprog

try:  # a standalone bundle: the verbatim copy emitted next to this file always wins (never an installed package)
    import biofax_portable_math as portable_math
except ImportError:  # in-app: the sibling module
    from biofax_agent.sim import portable_math  # type: ignore[no-redef]

BIG_M = 1000.0
ACTIVE_EPS = 1e-9
MDF_FLUX_EPS = 1e-6
R_GAS_KJ_MOL_K = 8.314462618e-3
MDF_SHADOW_EPS = 1e-3
IN_DOMAIN = "IN_CERTIFIED_DOMAIN"
OUT_DOMAIN = "OUT_OF_CERTIFIED_DOMAIN"
AXES = ("glucose_uptake", "mu_min")
FUNCTIONS = ("info", "probe", "sweep_1d", "sweep_2d", "sensitivity", "bound_scan", "trajectory", "pareto_query", "batch")
DEFAULT_LEVELS = (0.0, 0.25, 0.5)
MAX_SWEEP_1D = 201
MAX_SWEEP_2D = 41
ODE_DEFAULTS = {"t_end_h": 0.002, "steps": 200, "perturbation": 0.5}


class SimError(Exception):
    """A request-level failure with a stable machine code (HTTP 400 / 422 in the service)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ----------------------------------------------------------------------------------------------- model
class Model:
    def __init__(self, spec: dict[str, Any]) -> None:
        if spec.get("schema") != "biofax.sim_model.v1":
            raise SimError("BAD_MODEL", "unsupported model_spec schema")
        self.spec = spec
        self.species: list[str] = list(spec["species"])
        self.rxns: list[str] = list(spec["rxn_ids"])
        self.n_m, self.n = len(self.species), len(self.rxns)
        self.col = {r: j for j, r in enumerate(self.rxns)}
        self.sp_idx = {s: i for i, s in enumerate(self.species)}
        self.is_exchange: list[bool] = [bool(x) for x in spec["is_exchange"]]
        self.S_frac: list[list[tuple[int, Fraction]]] = [[] for _ in range(self.n_m)]
        self.A = np.zeros((self.n_m, self.n))
        self.col_terms: list[list[tuple[int, Fraction]]] = [[] for _ in range(self.n)]
        for i, j, num, den in spec["S"]:
            self.S_frac[i].append((j, Fraction(num, den)))
            self.col_terms[j].append((i, Fraction(num, den)))
            self.A[i, j] = num / den
        self.lb: list[float] = [-math.inf if v is None else float(v) for v in spec["lb"]]
        self.ub: list[float] = [math.inf if v is None else float(v) for v in spec["ub"]]
        lock = spec["lock"]
        self.lock = lock
        self.feed_ex, self.prod_ex, self.atpm = spec["feed_ex"], spec["prod_ex"], spec["atpm_id"]
        self.ngam, self.gam = float(spec["ngam"]), float(spec["gam"])
        self.seal = spec.get("bioir_seal") or ""
        self.archetypes: list[str] = list(spec.get("archetypes", []))
        self.mdf = spec.get("mdf") or {}
        self.ecm = spec.get("ecm")
        self.ode = spec.get("ode")
        self.reference_flux: dict[str, float] = dict(spec.get("reference_flux") or {})
        for need in (self.feed_ex, self.prod_ex, self.atpm):
            if need not in self.col:
                raise SimError("BAD_MODEL", f"reaction {need} missing from the sealed model")

    # ------------------------------------------------------------------------------ capabilities
    def functions(self) -> list[dict[str, Any]]:
        ode = self.ode is not None and "ODE_PDE" in self.archetypes
        out = []
        for name in FUNCTIONS:
            if name == "trajectory" and not ode:
                out.append({"name": name, "enabled": False,
                            "reason": "Trajectory requires the ODE_PDE archetype, which is not active for this certified model."})
            else:
                out.append({"name": name, "enabled": True, "reason": ""})
        return out

    def info(self) -> dict[str, Any]:
        return {
            "schema": "biofax.sim_archive.v1",
            "model_seal": self.seal,
            "chassis_profile": self.spec.get("chassis_profile"),
            "init_lock_seal": self.spec.get("init_lock_seal"),
            "n_reactions": self.n,
            "n_species": self.n_m,
            "feedstock": self.lock["feedstock"],
            "product": self.lock["product"],
            "archetypes": list(self.archetypes),
            "functions": self.functions(),
            "domain_box": self.domain_box(),
            "ecm_enabled": bool(self.ecm) and "CONVEX_ECM_ALLOCATION" in self.archetypes,
            "growth_model": "gam_atp_proxy" if self.gam > 0 else "none",
            "mu_min_binding": self.gam > 0,
        }

    def domain_box(self) -> dict[str, Any]:
        return {"glucose_uptake": [0.0, float(self.lock["uptake_max"])], "mu_min": [float(self.lock["mu_min"]), None],
                "reaction_bounds": "no sealed bound may be widened"}


# ------------------------------------------------------------------------------------------- LP solve
def _bounds(lb: list[float], ub: list[float]) -> list[tuple[float | None, float | None]]:
    return [(None if math.isinf(lo) else lo, None if math.isinf(hi) else hi) for lo, hi in zip(lb, ub)]


def solve_flux_lp(
    m: Model, c: list[float], lb: list[float], ub: list[float], maximize: bool = True, recorder: list | None = None
) -> dict[str, Any]:
    """HiGHS solve of max/min c.v  s.t.  S v = 0, lb <= v <= ub (the same LP the in-app /probe solves)."""
    entry: dict[str, Any] | None = None
    if recorder is not None:
        entry = {"c": list(c), "lb": list(lb), "ub": list(ub), "maximize": maximize}
        recorder.append(entry)
    out = _solve_flux_lp(m, c, lb, ub, maximize)
    if entry is not None:
        entry["py_status"], entry["py_objective"] = out["status"], out["objective"]
    return out


def _solve_flux_lp(m: Model, c: list[float], lb: list[float], ub: list[float], maximize: bool) -> dict[str, Any]:
    cc = np.array(c, dtype=float)
    if maximize:
        cc = -cc
    res = linprog(
        cc,
        A_eq=m.A if m.n_m else None,
        b_eq=np.zeros(m.n_m) if m.n_m else None,
        bounds=_bounds(lb, ub),
        method="highs",
    )
    if res.success:
        obj = float(-res.fun if maximize else res.fun)
        flux = [0.0 if abs(float(v)) < ACTIVE_EPS else float(v) for v in res.x]
        return {"status": "OPTIMAL", "objective": obj, "flux": flux}
    if res.status == 2:
        return {"status": "INFEASIBLE", "objective": math.nan, "flux": []}
    return {"status": "INCONCLUSIVE", "objective": math.nan, "flux": []}


def operating_bounds(m: Model, uptake: float, mu_min: float, overrides: dict[str, tuple[float, float]]) -> tuple[list[float], list[float]]:
    lb, ub = list(m.lb), list(m.ub)
    j = m.col[m.feed_ex]
    lb[j], ub[j] = -uptake, 0.0
    k = m.col[m.atpm]
    lb[k], ub[k] = m.ngam + m.gam * mu_min, BIG_M
    for rid, (lo, hi) in overrides.items():
        lb[m.col[rid]], ub[m.col[rid]] = lo, hi
    return lb, ub


def exact_residual(m: Model, lb: list[float], ub: list[float], flux: list[float]) -> float:
    """max(|S v|_inf in exact Q, worst bound violation): the float flux vector is converted to Q without rounding."""
    v = [Fraction(x) for x in flux]
    worst = Fraction(0)
    for row in m.S_frac:
        s = sum((a * v[j] for j, a in row), Fraction(0))
        worst = max(worst, abs(s))
    viol = 0.0
    for x, lo, hi in zip(v, lb, ub):
        if not math.isinf(lo):
            viol = max(viol, float(Fraction(repr(lo)) - x))
        if not math.isinf(hi):
            viol = max(viol, float(x - Fraction(repr(hi))))
    return max(float(worst), viol, 0.0)


# ------------------------------------------------------------------------------------------------ MDF
def _mdf_setup(m: Model, flux: list[float]) -> dict[str, Any]:
    md = m.mdf
    dg0 = md.get("dg0") or [None] * m.n
    active = [j for j in range(m.n) if not m.is_exchange[j] and abs(flux[j]) > MDF_FLUX_EPS]
    if not active:
        return {"status": "UNAVAILABLE", "reason": "no active internal reactions"}
    missing = [m.rxns[j] for j in active if dg0[j] is None]
    if missing:
        return {"status": "UNAVAILABLE", "reason": "missing dG0' for active reactions", "missing_dg0": missing}
    skip = set(md.get("activity_one", []))
    mets = sorted({m.species[i] for j in active for i, _ in m.col_terms[j]} - skip)
    midx = {s: i for i, s in enumerate(mets)}
    rows, d0 = [], []
    for j in active:
        sign = 1.0 if flux[j] > 0 else -1.0
        row = [0.0] * len(mets)
        for i, a in m.col_terms[j]:
            if m.species[i] in midx:
                row[midx[m.species[i]]] = sign * float(a)
        rows.append(row)
        d0.append(sign * float(dg0[j]))
    cb = md["conc_bounds_M"]
    ln_b = [(math.log(cb[m.sp_idx[s]][0]), math.log(cb[m.sp_idx[s]][1])) for s in mets]
    pins = [(midx[a], midx[b], math.log(lo), math.log(hi)) for a, b, lo, hi in md.get("ratio_pins", []) if a in midx and b in midx]
    return {"status": "OK", "active": active, "mets": mets, "rows": rows, "dg0": d0, "ln_b": ln_b, "pins": pins,
            "temp_k": float(md.get("temp_k", 310.15))}


def _mdf_solve(dg0: list[float], rows: list[list[float]], ln_b: list[tuple[float, float]], pins: list, temp_k: float) -> float | None:
    rt = R_GAS_KJ_MOL_K * temp_k
    n_met = len(ln_b)
    a_ub, b_ub = [], []
    for i, g in enumerate(dg0):
        a_ub.append([1.0] + [rt * float(rows[i][j]) for j in range(n_met)])
        b_ub.append(-float(g))
    for num, den, lo, hi in pins:
        r = [0.0] * (n_met + 1)
        r[1 + num], r[1 + den] = 1.0, -1.0
        a_ub.append(r)
        b_ub.append(float(hi))
        r2 = [0.0] * (n_met + 1)
        r2[1 + num], r2[1 + den] = -1.0, 1.0
        a_ub.append(r2)
        b_ub.append(-float(lo))
    c = np.array([-1.0] + [0.0] * n_met)
    res = linprog(c, A_ub=np.array(a_ub), b_ub=np.array(b_ub), bounds=[(None, None)] + [(lo, hi) for lo, hi in ln_b], method="highs")
    return float(res.x[0]) if res.success else None


def mdf_analysis(m: Model, flux: list[float], with_shadow: bool = False) -> dict[str, Any]:
    st = _mdf_setup(m, flux)
    if st["status"] != "OK":
        return {"status": "UNAVAILABLE", "mdf_kj_mol": None, "reason": st["reason"]}
    base = _mdf_solve(st["dg0"], st["rows"], st["ln_b"], st["pins"], st["temp_k"])
    if base is None:
        return {"status": "INFEASIBLE", "mdf_kj_mol": None, "reason": "MDF LP not optimal"}
    out: dict[str, Any] = {"status": "OPTIMAL", "mdf_kj_mol": base, "n_active_reactions": len(st["active"])}
    if with_shadow:
        shadows: dict[str, float] = {}
        for k, j in enumerate(st["active"]):
            bumped = list(st["dg0"])
            bumped[k] += MDF_SHADOW_EPS
            v = _mdf_solve(bumped, st["rows"], st["ln_b"], st["pins"], st["temp_k"])
            shadows[m.rxns[j]] = abs((v - base) / MDF_SHADOW_EPS) if v is not None else 0.0
        out["shadow_prices"] = shadows
    return out


# ----------------------------------------------------------------------------------------------- ECM
def ecm_evaluation(m: Model, flux: list[float]) -> dict[str, Any]:
    """Enzyme-cost + osmotic check at the sealed geometric-mean reference concentration profile (deterministic)."""
    e = m.ecm
    if not e:
        return {"status": "UNAVAILABLE", "reason": "model carries no kcat / molecular-weight data"}
    st = _mdf_setup(m, flux)
    if st["status"] != "OK":
        return {"status": "UNAVAILABLE", "reason": st["reason"]}
    ln_ref = [0.5 * (a + b) for a, b in st["ln_b"]]
    rt = R_GAS_KJ_MOL_K * st["temp_k"]
    kcat, mw = e["kcat_s_inv"], e["mw_kda"]
    total, min_df, per = 0.0, math.inf, {}
    for k, j in enumerate(st["active"]):
        df = -(st["dg0"][k] + rt * sum(st["rows"][k][q] * ln_ref[q] for q in range(len(ln_ref))))
        min_df = min(min_df, df)
        if df <= 1e-6:
            return {"status": "INFEASIBLE", "reason": f"near_equilibrium_stall_rxn_{m.rxns[j]}", "min_driving_force_kj_mol": df,
                    "profile": "geometric_mean_reference"}
        if kcat[j] is None or mw[j] is None:
            return {"status": "UNAVAILABLE", "reason": f"no kcat/MW for active reaction {m.rxns[j]}"}
        thermo = 1.0 / (1.0 - math.exp(-df / rt))
        mass = (abs(flux[j]) / 3.6e6) * (mw[j] * 1000.0) / max(kcat[j], 1e-9) * thermo
        per[m.rxns[j]] = mass
        total += mass
    osm = sum(math.exp(x) for x in ln_ref)
    budget, ceil = e.get("proteome_budget_g_gdw"), e.get("osmotic_ceiling_M")
    reason = "ok"
    if ceil is not None and osm > ceil + 1e-9:
        reason = "osmotic_ceiling_exceeded"
    elif budget is not None and total > budget + 1e-9:
        reason = "proteome_budget_exceeded"
    return {"status": "OPTIMAL" if reason == "ok" else "INFEASIBLE", "reason": reason, "total_enzyme_mass_g_gdw": total,
            "proteome_budget_g_gdw": budget, "total_osm_M": osm, "osmotic_ceiling_M": ceil,
            "min_driving_force_kj_mol": min_df, "profile": "geometric_mean_reference", "per_reaction_mass_g_gdw": per}


# ------------------------------------------------------------------------------------------ domain guard
def check_domain(m: Model, uptake: float, mu_min: float, overrides: dict[str, tuple[float, float]]) -> dict[str, Any]:
    v: list[str] = []
    umax, mfloor = float(m.lock["uptake_max"]), float(m.lock["mu_min"])
    if uptake > umax + 1e-9:
        v.append(f"glucose_uptake={uptake:g} > {umax:g} mmol/gDW/h (INIT_LOCK uptake ceiling)")
    if uptake < 0:
        v.append(f"glucose_uptake={uptake:g} < 0 mmol/gDW/h")
    if mu_min < mfloor - 1e-12:
        v.append(f"mu_min={mu_min:g} < {mfloor:g} 1/h (INIT_LOCK growth floor)")
    for rid, (lo, hi) in overrides.items():
        j = m.col[rid]
        if lo < m.lb[j] - 1e-12 or hi > m.ub[j] + 1e-12:
            v.append(f"bound override {rid}=[{lo:g}, {hi:g}] widens sealed bounds [{m.lb[j]:g}, {m.ub[j]:g}]")
    return {"in_certified_domain": not v, "status_tag": IN_DOMAIN if not v else OUT_DOMAIN, "violations": v}


def _merge_domain(checks: list[dict[str, Any]], what: str) -> dict[str, Any]:
    bad = [c for c in checks if not c["in_certified_domain"]]
    if not bad:
        return {"in_certified_domain": True, "status_tag": IN_DOMAIN, "violations": []}
    uniq: list[str] = []
    for c in bad:
        for s in c["violations"]:
            key = s.split("=")[0] if "=" in s else s
            if not any(u.startswith(key) for u in uniq):
                uniq.append(s)
    uniq.append(f"{len(bad)} of {len(checks)} {what} lie outside the certified domain")
    return {"in_certified_domain": False, "status_tag": OUT_DOMAIN, "violations": uniq}


# -------------------------------------------------------------------------------------------- arguments
# Strict argument contract (identical in the python, rust and cpp20 targets; see parity_compare.NEGATIVE_VECTORS):
#   * float args  : a finite JSON number (never bool / null / string / NaN / +-Inf / an overflowing literal); absent -> default
#   * integer args: a JSON integer literal (no fraction / exponent, never bool / string); range-checked
#   * bound_overrides: an object {reaction_id: [lo, hi]} with finite lo <= hi (exactly two numbers)
#   * include_flux: a JSON boolean;  axis: a string;  levels: 1-8 finite numbers in [0, 1)
# Every violation is a BAD_ARGUMENT -- there is no silent coercion to a default.
def _is_json_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _to_finite(raw: Any, what: str) -> float:
    if not _is_json_number(raw):
        raise SimError("BAD_ARGUMENT", f"{what} must be a finite JSON number")
    try:
        val = float(raw)
    except OverflowError as exc:
        raise SimError("BAD_ARGUMENT", f"{what} must be a finite JSON number") from exc
    if not math.isfinite(val):
        raise SimError("BAD_ARGUMENT", f"{what} must be a finite JSON number")
    return val


def _num(args: dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    val = _to_finite(args[key], f"'{key}'") if key in args else float(default)
    if not (lo <= val <= hi):
        raise SimError("BAD_ARGUMENT", f"'{key}' must be within [{lo:g}, {hi:g}]")
    return val


def _int(args: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    if key in args:
        raw = args[key]
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise SimError("BAD_ARGUMENT", f"'{key}' must be an integer")
        val = raw
    else:
        val = int(default)
    if not (lo <= val <= hi):
        raise SimError("BAD_ARGUMENT", f"'{key}' must be within [{lo}, {hi}]")
    return val


def _overrides(m: Model, raw: Any) -> dict[str, tuple[float, float]]:
    if not isinstance(raw, dict):
        raise SimError("BAD_ARGUMENT", "bound_overrides must be an object {reaction_id: [lo, hi]}")
    ov: dict[str, tuple[float, float]] = {}
    for rid, pair in raw.items():
        if rid not in m.col:
            raise SimError("BAD_ARGUMENT", f"unknown reaction '{rid}' in bound_overrides")
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise SimError("BAD_ARGUMENT", f"bound_overrides[{rid}] must be exactly [lo, hi]")
        lo, hi = _to_finite(pair[0], f"bound_overrides[{rid}][0]"), _to_finite(pair[1], f"bound_overrides[{rid}][1]")
        if not (lo <= hi):
            raise SimError("BAD_ARGUMENT", f"bound_overrides[{rid}] needs lo <= hi")
        ov[rid] = (lo, hi)
    return ov


def _flag(args: dict[str, Any], key: str) -> bool:
    if key not in args:
        return False
    if not isinstance(args[key], bool):
        raise SimError("BAD_ARGUMENT", f"'{key}' must be a JSON boolean")
    return bool(args[key])


def _point(m: Model, args: dict[str, Any]) -> tuple[float, float, dict[str, tuple[float, float]]]:
    unknown = sorted(set(args) - {"glucose_uptake", "mu_min", "bound_overrides", "include_flux"})
    if unknown:
        raise SimError("BAD_ARGUMENT", f"unknown probe argument(s): {', '.join(unknown)}")
    uptake = _num(args, "glucose_uptake", float(m.lock["uptake_max"]), 0.0, 1000.0)
    mu_min = _num(args, "mu_min", float(m.lock["mu_min"]), 0.0, 10.0)
    ov = _overrides(m, args["bound_overrides"]) if "bound_overrides" in args else {}
    return uptake, mu_min, ov


def _finite(x: float | None) -> float | None:
    return None if x is None or not math.isfinite(x) else x


# ------------------------------------------------------------------------------------------- functions
def _probe_core(m: Model, uptake: float, mu_min: float, ov: dict[str, tuple[float, float]], rec: list | None,
                full: bool = True, flux_out: bool = False) -> dict[str, Any]:
    lb, ub = operating_bounds(m, uptake, mu_min, ov)
    c = [0.0] * m.n
    c[m.col[m.prod_ex]] = 1.0
    sol = solve_flux_lp(m, c, lb, ub, True, rec)
    dom = check_domain(m, uptake, mu_min, ov)
    out: dict[str, Any] = {"glucose_uptake": uptake, "mu_min": mu_min, "fba_status": sol["status"],
                           "v_prod_max": _finite(sol["objective"]) if sol["status"] == "OPTIMAL" else None,
                           "domain_status": dom["status_tag"], "violations": dom["violations"]}
    if sol["status"] == "OPTIMAL" and full:
        flux = sol["flux"]
        out["residual"] = exact_residual(m, lb, ub, flux)
        mdf = mdf_analysis(m, flux)
        out["mdf_status"] = mdf["status"]
        out["mdf_kj_mol"] = mdf.get("mdf_kj_mol")
        out["active_reactions"] = sum(1 for j in range(m.n) if not m.is_exchange[j] and abs(flux[j]) > ACTIVE_EPS)
        if "CONVEX_ECM_ALLOCATION" in m.archetypes and m.ecm:
            out["ecm"] = ecm_evaluation(m, flux)
        if flux_out:
            out["flux"] = {m.rxns[j]: flux[j] for j in range(m.n) if flux[j] != 0.0}
    out["_dom"] = dom
    return out


def fn_probe(m: Model, args: dict[str, Any], rec: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    uptake, mu_min, ov = _point(m, args)
    r = _probe_core(m, uptake, mu_min, ov, rec, True, _flag(args, "include_flux"))
    dom = r.pop("_dom")
    return r, dom


def _axis_values(args: dict[str, Any], prefix: str, default_hi: float, max_steps: int) -> list[float]:
    start = _num(args, f"{prefix}start", 0.0, 0.0, 1000.0)
    stop = _num(args, f"{prefix}stop", default_hi, 0.0, 1000.0)
    steps = _int(args, f"{prefix}steps", 25 if max_steps > 100 else 5, 2, max_steps)
    return [start + (stop - start) * k / (steps - 1) for k in range(steps)]


def _axis_default_hi(m: Model, axis: str) -> float:
    return 1.4 * float(m.lock["uptake_max"]) if axis == "glucose_uptake" else max(0.5, 2.0 * float(m.lock["mu_min"]))


def _check_axis(axis: Any) -> str:
    if not isinstance(axis, str) or axis not in AXES:
        raise SimError("BAD_ARGUMENT", f"axis must be one of {', '.join(AXES)}")
    return str(axis)


def _fixed(m: Model, args: dict[str, Any]) -> tuple[float, float]:
    return (_num(args, "glucose_uptake", float(m.lock["uptake_max"]), 0.0, 1000.0),
            _num(args, "mu_min", float(m.lock["mu_min"]), 0.0, 10.0))


def fn_sweep_1d(m: Model, args: dict[str, Any], rec: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    axis = _check_axis(args.get("axis", "glucose_uptake"))
    xs = _axis_values({k: v for k, v in args.items()}, "", _axis_default_hi(m, axis), MAX_SWEEP_1D)
    u0, mu0 = _fixed(m, args)
    pts, checks = [], []
    for x in xs:
        u, mu = (x, mu0) if axis == "glucose_uptake" else (u0, x)
        r = _probe_core(m, u, mu, {}, rec, full=False)
        checks.append(r.pop("_dom"))
        pts.append({"x": x, "fba_status": r["fba_status"], "v_prod_max": r["v_prod_max"], "domain_status": r["domain_status"]})
    boundary = float(m.lock["uptake_max"]) if axis == "glucose_uptake" else float(m.lock["mu_min"])
    return {"axis": axis, "points": pts, "certified_boundary": boundary,
            "boundary_kind": "upper" if axis == "glucose_uptake" else "lower"}, _merge_domain(checks, "sweep points")


def fn_sweep_2d(m: Model, args: dict[str, Any], rec: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    xa, ya = _check_axis(args.get("x_axis", "glucose_uptake")), _check_axis(args.get("y_axis", "mu_min"))
    if xa == ya:
        raise SimError("BAD_ARGUMENT", "x_axis and y_axis must differ")
    xs = _axis_values(args, "x_", _axis_default_hi(m, xa), MAX_SWEEP_2D)
    ys = _axis_values(args, "y_", _axis_default_hi(m, ya), MAX_SWEEP_2D)
    cells, checks = [], []
    for y in ys:
        for x in xs:
            u, mu = (x, y) if xa == "glucose_uptake" else (y, x)
            r = _probe_core(m, u, mu, {}, rec, full=False)
            checks.append(r.pop("_dom"))
            cells.append({"x": x, "y": y, "fba_status": r["fba_status"], "v_prod_max": r["v_prod_max"], "domain_status": r["domain_status"]})
    bnd = lambda a: float(m.lock["uptake_max"]) if a == "glucose_uptake" else float(m.lock["mu_min"])  # noqa: E731
    return {"x_axis": xa, "y_axis": ya, "xs": xs, "ys": ys, "cells": cells, "x_boundary": bnd(xa), "y_boundary": bnd(ya),
            "x_boundary_kind": "upper" if xa == "glucose_uptake" else "lower",
            "y_boundary_kind": "upper" if ya == "glucose_uptake" else "lower"}, _merge_domain(checks, "grid cells")


def fn_sensitivity(m: Model, args: dict[str, Any], rec: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    uptake, mu_min, ov = _point(m, {k: v for k, v in args.items() if k in ("glucose_uptake", "mu_min", "bound_overrides")})
    base = _probe_core(m, uptake, mu_min, ov, rec, full=False)
    dom = base.pop("_dom")
    out: dict[str, Any] = {"glucose_uptake": uptake, "mu_min": mu_min, "fba_status": base["fba_status"], "v_prod_max": base["v_prod_max"],
                           "dv_du": None, "dv_dmu": None, "binding_constraints": [], "mdf_shadow_prices": {}, "method": "one-sided finite difference"}
    if base["fba_status"] != "OPTIMAL":
        return out, dom

    def fd(axis: str) -> float | None:
        h = 1e-3 * max(1.0, abs(uptake if axis == "glucose_uptake" else mu_min))
        for sgn in (1.0, -1.0):
            u2, m2 = (uptake + sgn * h, mu_min) if axis == "glucose_uptake" else (uptake, mu_min + sgn * h)
            if u2 < 0 or m2 < 0:
                continue
            r = _probe_core(m, u2, m2, ov, rec, full=False)
            r.pop("_dom")
            if r["fba_status"] == "OPTIMAL":
                return sgn * (r["v_prod_max"] - base["v_prod_max"]) / h
        return None

    out["dv_du"], out["dv_dmu"] = fd("glucose_uptake"), fd("mu_min")
    lb, ub = operating_bounds(m, uptake, mu_min, ov)
    c = [0.0] * m.n
    c[m.col[m.prod_ex]] = 1.0
    sol = solve_flux_lp(m, c, lb, ub, True, rec)
    bind = []
    for j in range(m.n):
        v = sol["flux"][j]
        for kind, bound in (("lower", lb[j]), ("upper", ub[j])):
            if math.isfinite(bound) and abs(bound) < BIG_M - 1 and abs(v - bound) <= 1e-7 * max(1.0, abs(bound)):
                bind.append({"reaction": m.rxns[j], "kind": kind, "bound": bound, "flux": v})
    out["binding_constraints"] = bind
    mdf = mdf_analysis(m, sol["flux"], with_shadow=True)
    out["mdf_status"] = mdf["status"]
    out["mdf_kj_mol"] = mdf.get("mdf_kj_mol")
    out["mdf_shadow_prices"] = mdf.get("shadow_prices", {})
    return out, dom


def fn_bound_scan(m: Model, args: dict[str, Any], rec: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    levels = args["levels"] if "levels" in args else list(DEFAULT_LEVELS)
    if not isinstance(levels, list) or not levels or len(levels) > 8:
        raise SimError("BAD_ARGUMENT", "levels must be a list of 1-8 capacity fractions in [0, 1)")
    lv = []
    for x in levels:
        f = _to_finite(x, "levels[]")
        if not (0.0 <= f < 1.0):
            raise SimError("BAD_ARGUMENT", "levels must be capacity fractions in [0, 1)")
        lv.append(f)
    uptake, mu_min = _fixed(m, args)
    base = _probe_core(m, uptake, mu_min, {}, rec, full=False)
    dom = base.pop("_dom")
    out: dict[str, Any] = {"glucose_uptake": uptake, "mu_min": mu_min, "levels": lv, "baseline_v_prod_max": base["v_prod_max"],
                           "baseline_status": base["fba_status"], "reactions": [],
                           "attenuation": "flux capacity of one reaction limited to level x its sealed reference flux"}
    if base["fba_status"] != "OPTIMAL":
        return out, dom
    lb0, ub0 = operating_bounds(m, uptake, mu_min, {})
    c = [0.0] * m.n
    c[m.col[m.prod_ex]] = 1.0
    for j in range(m.n):
        ref = m.reference_flux.get(m.rxns[j], 0.0)
        if m.is_exchange[j] or abs(ref) <= ACTIVE_EPS:
            continue
        cells = []
        for f in lv:
            lb, ub = list(lb0), list(ub0)
            if ref > 0:
                ub[j] = min(ub[j], f * ref)
            else:
                lb[j] = max(lb[j], f * ref)
            sol = solve_flux_lp(m, c, lb, ub, True, rec)
            v = sol["objective"] if sol["status"] == "OPTIMAL" else None
            cells.append({"level": f, "fba_status": sol["status"], "v_prod_max": _finite(v),
                          "retention": (v / base["v_prod_max"]) if v is not None and base["v_prod_max"] else None})
        ko = cells[0] if lv and lv[0] == 0.0 else None
        out["reactions"].append({"rxn_id": m.rxns[j], "reference_flux": ref, "cells": cells,
                                 "essential": bool(ko is not None and ko["fba_status"] != "OPTIMAL")})
    return out, dom


def fn_pareto_query(m: Model, args: dict[str, Any], rec: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    uptake = _num(args, "glucose_uptake", float(m.lock["uptake_max"]), 0.0, 1000.0)
    n = _int(args, "n_points", 9, 2, 101)
    lb, ub = operating_bounds(m, uptake, 0.0, {})
    c = [0.0] * m.n
    c[m.col[m.atpm]] = 1.0
    top = solve_flux_lp(m, c, lb, ub, True, rec)
    if top["status"] != "OPTIMAL" or m.gam <= 0:
        return {"glucose_uptake": uptake, "mu_max": None, "points": [], "fba_status": top["status"]}, check_domain(m, uptake, float(m.lock["mu_min"]), {})
    mu_max = max(0.0, (top["objective"] - m.ngam) / m.gam)
    mu_lo = _num(args, "mu_lo", float(m.lock["mu_min"]), 0.0, 10.0)
    mu_hi = _num(args, "mu_hi", mu_max, 0.0, 10.0)
    pts, checks = [], []
    for k in range(n):
        mu = mu_lo + (mu_hi - mu_lo) * k / (n - 1)
        r = _probe_core(m, uptake, mu, {}, rec, full=False)
        checks.append(r.pop("_dom"))
        pts.append({"mu": mu, "fba_status": r["fba_status"], "v_prod": r["v_prod_max"], "domain_status": r["domain_status"]})
    return {"glucose_uptake": uptake, "mu_max": mu_max, "mu_lo": mu_lo, "mu_hi": mu_hi, "points": pts, "fba_status": "OPTIMAL"}, _merge_domain(checks, "frontier points")


# ---------------------------------------------------------------------------------------- trajectory
def _pools(m: Model) -> list[int]:
    skip = set(m.mdf.get("activity_one", []))
    out = []
    for i in range(m.n_m):
        if m.species[i] in skip:
            continue
        f = 0.5 * sum(abs(float(a)) * abs(m.reference_flux.get(m.rxns[j], 0.0)) for j, a in m.S_frac[i])
        if f > ACTIVE_EPS:
            out.append(i)
    return out


def fn_trajectory(m: Model, args: dict[str, Any], rec: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """MPRK22(1.0) positivity-preserving relaxation of metabolite pools around the sealed reference steady state."""
    if m.ode is None or "ODE_PDE" not in m.archetypes:
        raise SimError("SIM_FUNCTION_DISABLED", "trajectory requires the ODE_PDE archetype, which is not active for this certified model")
    t_end = _num(args, "t_end_h", ODE_DEFAULTS["t_end_h"], 1e-6, 10.0)
    steps = _int(args, "steps", int(ODE_DEFAULTS["steps"]), 4, 5000)
    pert = _num(args, "perturbation", ODE_DEFAULTS["perturbation"], 0.05, 20.0)
    scale = _num(args, "flux_scale", 1.0, 0.0, 10.0)
    vol = float(m.ode["cell_volume_l_gdw"])
    pools = _pools(m)
    pidx = {i: k for k, i in enumerate(pools)}
    ref_x = []
    for i in pools:
        lo, hi = m.mdf["conc_bounds_M"][i]
        ref_x.append(1e3 * math.sqrt(lo * hi))
    v = [scale * m.reference_flux.get(r, 0.0) for r in m.rxns]
    # per reaction: |v|, substrates [(pool_k, stoich_abs)], products [(pool_k, stoich)]
    rxn_terms = []
    for j in range(m.n):
        if abs(v[j]) <= ACTIVE_EPS:
            continue
        d = 1.0 if v[j] > 0 else -1.0
        subs, prods = [], []
        for i, a in m.col_terms[j]:
            if i not in pidx:
                continue
            s = d * float(a)
            (subs if s < 0 else prods).append((pidx[i], abs(s)))
        rxn_terms.append((abs(v[j]), subs, prods))

    def pd(x: list[float]) -> tuple[list[float], list[float]]:
        P, D = [0.0] * len(pools), [0.0] * len(pools)
        for av, subs, prods in rxn_terms:
            r = av
            for k, a in subs:
                r *= (x[k] / ref_x[k]) ** a if a != 1.0 else (x[k] / ref_x[k])
            for k, a in prods:
                P[k] += a * r / vol
            for k, a in subs:
                D[k] += a * r / vol
        return P, D

    x = [pert * r for r in ref_x]
    dt = t_end / steps
    sample_every = max(1, steps // 40)
    times, series = [0.0], [list(x)]
    min_val = min(x)
    for s in range(steps):
        p0, d0 = pd(x)
        y1 = [(x[k] + dt * p0[k]) / (1.0 + dt * d0[k] / x[k]) for k in range(len(x))]
        p1, d1 = pd(y1)
        x = [(x[k] + dt * 0.5 * (p0[k] + p1[k])) / (1.0 + dt * 0.5 * (d0[k] + d1[k]) / y1[k]) for k in range(len(x))]
        min_val = min(min_val, min(x))
        if (s + 1) % sample_every == 0 or s == steps - 1:
            times.append((s + 1) * dt)
            series.append(list(x))
    pr, dr = pd(list(ref_x))
    rho = min((dr[k] / ref_x[k] for k in range(len(pools))), default=0.0)
    names = [m.species[i] for i in pools]
    top = sorted(range(len(pools)), key=lambda k: (-dr[k], k))[:6]
    uptake_eff = abs(v[m.col[m.feed_ex]])
    dom = check_domain(m, uptake_eff, float(m.lock["mu_min"]), {})
    final = {names[k]: x[k] for k in range(len(pools))}
    return {
        "t_end_h": t_end, "steps": steps, "perturbation": pert, "flux_scale": scale, "integrator": "MPRK22(1.0)",
        "pools": names, "reference_mM": {names[k]: ref_x[k] for k in range(len(pools))}, "final_mM": final,
        "times_h": times, "series": {names[k]: [row[k] for row in series] for k in top},
        "max_rel_deviation_final": max((abs(x[k] - ref_x[k]) / ref_x[k] for k in range(len(pools))), default=0.0),
        "min_value_mM": min_val, "positivity_ok": min_val > 0.0,
        "min_rho_conv": rho, "rho_conv_ok": rho > 0.05,
        "steady_state_residual_mM_h": max((abs(pr[k] - dr[k]) for k in range(len(pools))), default=0.0),
    }, dom


# ------------------------------------------------------------------------------------------- dispatch
_FUNCS = {"probe": fn_probe, "sweep_1d": fn_sweep_1d, "sweep_2d": fn_sweep_2d, "sensitivity": fn_sensitivity,
          "bound_scan": fn_bound_scan, "trajectory": fn_trajectory, "pareto_query": fn_pareto_query}


def handle(m: Model, request: dict[str, Any], rec: list | None = None) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise SimError("BAD_REQUEST", "request must be a JSON object")
    fname = request.get("function")
    args = request.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise SimError("BAD_REQUEST", "args must be an object")
    if fname == "info":
        return {"ok": True, "function": "info", "domain_status": IN_DOMAIN, "domain_check": {"in_certified_domain": True, "status_tag": IN_DOMAIN, "violations": []},
                "result": m.info(), "model_seal": m.seal}
    if fname == "batch":
        reqs = args.get("requests")
        if not isinstance(reqs, list):
            raise SimError("BAD_REQUEST", "batch needs args.requests (list)")
        resps = []
        for r in reqs:
            try:
                resps.append(handle(m, r, rec))
            except SimError as exc:
                resps.append({"ok": False, "function": (r or {}).get("function") if isinstance(r, dict) else None,
                              "error": {"code": exc.code, "message": exc.message}})
        return {"ok": True, "function": "batch", "responses": resps, "model_seal": m.seal}
    if fname == "math_eval":  # auxiliary total-function math (not part of the 9-function LP ABI listed by `info`)
        try:
            math_result = portable_math.math_eval_request(args)
        except ValueError as exc:
            raise SimError("BAD_ARGUMENT", str(exc)) from exc
        return {"ok": True, "function": "math_eval", "result": math_result, "model_seal": m.seal}
    fn = _FUNCS.get(str(fname))
    if fn is None:
        raise SimError("UNKNOWN_FUNCTION", f"unknown function '{fname}'; allowed: {', '.join(FUNCTIONS)}")
    result, dom = fn(m, args, rec)
    return {"ok": True, "function": fname, "domain_status": dom["status_tag"], "domain_check": dom, "result": result, "model_seal": m.seal}


def _reject_constant(name: str) -> Any:
    raise SimError("BAD_ARGUMENT", f"non-finite JSON literal '{name}' is not allowed")


def _parse_float(text: str) -> float:
    val = float(text)
    if not math.isfinite(val):
        raise SimError("BAD_ARGUMENT", f"numeric literal '{text[:24]}' overflows a finite double")
    return val


def parse_request_text(text: str) -> Any:
    """Strict JSON parse shared by every Python entry point: NaN / Infinity / overflowing literals are BAD_ARGUMENT."""
    return json.loads(text, parse_constant=_reject_constant, parse_float=_parse_float)


def handle_text(m: Model, text: str) -> tuple[int, dict[str, Any]]:
    """One raw JSON request -> (exit code, response). Exit 0 on a handled request, 2 on a rejected / malformed one."""
    try:
        return 0, handle(m, parse_request_text(text))
    except SimError as exc:
        return 2, {"ok": False, "error": {"code": exc.code, "message": exc.message}}
    except (ValueError, TypeError, RecursionError) as exc:
        return 2, {"ok": False, "error": {"code": "BAD_REQUEST", "message": str(exc)[:300]}}


def run_stdio(spec: dict[str, Any]) -> int:
    """stdin: one JSON request; stdout: one JSON response. Exit 0 on a handled request, 2 on a rejected / malformed one."""
    code, resp = handle_text(Model(spec), sys.stdin.read())
    sys.stdout.write(json.dumps(resp, allow_nan=False))
    return code
