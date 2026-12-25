"""Exact-rational flux model of a BioIR symbol table with HiGHS/Rust LP solving, exact Q residuals,
exact Farkas infeasibility rays, and MDF thermodynamic analysis.

Everything here is deterministic and model-agnostic: it consumes whatever `FrozenBioSymbolTable` the
control plane compiled, never constants baked in for a particular pathway.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

import numpy as np

from biofax_agent.hypo_verify.solvers.farkas_exact import verify_farkas_ray_exact
from biofax_agent.schemas.bioir import FrozenBioSymbolTable
from biofax_agent.schemas.certificates import FarkasCertificate
from biofax_agent.sim.python_oracle import solve_fba_highs, solve_mdf_highs

BIG_M = 1000.0
# Species excluded from the thermodynamic concentration vector: dG0' is already pH-adjusted and the
# solvent activity is 1 (standard eQuilibrator / MDF convention).
MDF_ACTIVITY_ONE = frozenset({"h2o_c", "h_c", "h_pmf"})


def _q(x: float) -> Fraction:
    """Exact decimal interpretation of a float as written (repr), e.g. 0.2 -> 1/5."""
    return Fraction(repr(float(x)))


@dataclass(frozen=True)
class FluxModel:
    species: tuple[str, ...]
    rxn_ids: tuple[str, ...]
    S: tuple[tuple[Fraction, ...], ...]
    lb: tuple[float, ...]
    ub: tuple[float, ...]

    def col(self, rxn_id: str) -> int:
        return self.rxn_ids.index(rxn_id)

    def with_bounds(self, overrides: dict[str, tuple[float, float]]) -> FluxModel:
        lb, ub = list(self.lb), list(self.ub)
        for rid, (lo, hi) in overrides.items():
            j = self.col(rid)
            lb[j], ub[j] = float(lo), float(hi)
        return FluxModel(self.species, self.rxn_ids, self.S, tuple(lb), tuple(ub))


def build_flux_model(table: FrozenBioSymbolTable) -> FluxModel:
    species = tuple(sp.symbol for sp in table.species)
    idx = {s: i for i, s in enumerate(species)}
    rxns = list(table.reactions)
    S = [[Fraction(0)] * len(rxns) for _ in species]
    lb: list[float] = []
    ub: list[float] = []
    for j, r in enumerate(rxns):
        for sym, coeff in r.stoichiometry.items():
            S[idx[sym]][j] = coeff.to_fraction()
        lo, hi = r.flux_bounds_mmol_gdw_h
        if not r.reversible:
            lo = max(lo, 0.0)
        lb.append(float(lo))
        ub.append(float(hi))
    return FluxModel(species, tuple(r.rxn_id for r in rxns), tuple(tuple(row) for row in S), tuple(lb), tuple(ub))


def operating_point_model(model: FluxModel, feed_ex: str, uptake: float, atpm_id: str, ngam: float, gam: float, mu_min: float) -> FluxModel:
    """The ONE constraint set for an (uptake, mu_min) operating point, shared by the Pareto sweep and /probe.

    Feedstock uptake ceiling + the ATP-demand growth proxy lower bound (NGAM + GAM * mu_min); every other bound is the sealed model's own
    (including the locked product floor).  Using a single definition keeps the frontier's upper mu identical to /probe's feasibility boundary.
    """
    return model.with_bounds({feed_ex: (-uptake, 0.0), atpm_id: (ngam + gam * mu_min, BIG_M)})


def max_growth_rate(model: FluxModel, feed_ex: str, uptake: float, atpm_id: str, ngam: float, gam: float) -> float | None:
    """Largest mu (1/h) for which the operating-point LP stays feasible: maximise ATP demand under the same bounds /probe applies."""
    if gam <= 0:
        return None
    top = solve_lp(operating_point_model(model, feed_ex, uptake, atpm_id, ngam, gam, 0.0), {atpm_id: 1.0}, maximize=True)
    if top["status"] != "OPTIMAL":
        return None
    return max(0.0, (float(top["objective"]) - ngam) / gam)


def solve_lp(model: FluxModel, objective: dict[str, float], maximize: bool = True) -> dict[str, Any]:
    """Deterministic HiGHS solve of  max/min c.v  s.t.  S v = 0, lb <= v <= ub."""
    n = len(model.rxn_ids)
    c = [0.0] * n
    for rid, coef in objective.items():
        c[model.col(rid)] = float(coef)
    res = solve_fba_highs(
        c=c,
        A_eq=[[float(v) for v in row] for row in model.S] if model.species else None,
        b_eq=[0.0] * len(model.species) if model.species else None,
        bounds=list(zip(model.lb, model.ub)),
        maximize=maximize,
    )
    if res["status"] == "OPTIMAL":
        flux = {rid: (0.0 if abs(v) < 1e-9 else float(v)) for rid, v in zip(model.rxn_ids, res["primal"])}
        return {"status": "OPTIMAL", "objective": float(res["objective"]), "flux": flux}
    return {"status": res["status"], "objective": math.nan, "flux": {}, "message": res.get("message", "")}


def balance_gap_analysis(
    model: FluxModel,
    protected: frozenset[str] = frozenset(),
    allowed: frozenset[str] | None = None,
    tol: float = 1e-7,
) -> list[dict[str, Any]]:
    """Elastic-filter diagnosis of an empty flux polytope.

    Minimises the total L1 slack on the steady-state balances S v + s+ - s- = 0 under the model's own bounds. A species
    with s- > 0 is a *surplus* the network produces but cannot consume or export; s+ > 0 is a *deficit* it consumes but
    cannot make. This is the minimal set of balance violations, i.e. what a repair has to remove. `protected` species
    (the locked feedstock/product) get no slack: the locked requirements themselves are never what gets relaxed.
    """
    n, m = len(model.rxn_ids), len(model.species)
    if m == 0:
        return []
    c = [0.0] * n + [1.0] * (2 * m)
    A = []
    for i, row in enumerate(model.S):
        slack_p = [0.0] * m
        slack_m = [0.0] * m
        slack_p[i], slack_m[i] = 1.0, -1.0
        A.append([float(v) for v in row] + slack_p + slack_m)
    slack_bounds: list[tuple[float | None, float | None]] = [
        (0.0, 0.0) if sp in protected or (allowed is not None and sp not in allowed) else (0.0, None)
        for _ in range(2)
        for sp in model.species
    ]
    bounds: list[tuple[float | None, float | None]] = [*zip(model.lb, model.ub), *slack_bounds]
    res = solve_fba_highs(c=c, A_eq=A, b_eq=[0.0] * m, bounds=bounds, maximize=False)
    if res["status"] != "OPTIMAL":
        return []
    x = res["primal"]
    out = []
    for i, sp in enumerate(model.species):
        deficit, surplus = x[n + i], x[n + m + i]
        if surplus > tol:
            out.append({"species": sp, "kind": "surplus", "amount": float(surplus)})
        if deficit > tol:
            out.append({"species": sp, "kind": "deficit", "amount": float(deficit)})
    return sorted(out, key=lambda d: (-d["amount"], d["species"]))


def single_species_repairs(model: FluxModel, protected: frozenset[str] = frozenset(), limit: int = 12) -> list[dict[str, Any]]:
    """Every species whose *sole* net consumption/production would make the flux polytope feasible.

    Elastic repairs are rarely unique; listing every single-species candidate (cheapest first) tells the proposer exactly
    which intermediates lack a sink/source instead of an arbitrary one chosen by the LP tie-break.
    """
    found = []
    for sp in model.species:
        if sp in protected:
            continue
        gap = balance_gap_analysis(model, protected=protected, allowed=frozenset({sp}))
        if gap:
            found.append(gap[0])
    return sorted(found, key=lambda d: (d["amount"], d["species"]))[:limit]


def to_native_problem(model: FluxModel, objective: dict[str, float], maximize: bool = True) -> dict[str, Any]:
    """Serialise the same LP for the Rust runtime (`biofax_sim_cli`)."""
    n = len(model.rxn_ids)
    c = [0.0] * n
    for rid, coef in objective.items():
        c[model.col(rid)] = float(coef)
    rows = []
    for i in range(len(model.species)):
        terms = [[j, float(model.S[i][j])] for j in range(n) if model.S[i][j] != 0]
        if terms:
            rows.append({"terms": terms, "lb": 0.0, "ub": 0.0})
    return {
        "c": c,
        "col_lb": [None if math.isinf(v) else v for v in model.lb],
        "col_ub": [None if math.isinf(v) else v for v in model.ub],
        "rows": rows,
        "maximize": maximize,
    }


def exact_residual(model: FluxModel, flux: dict[str, float]) -> float:
    """max(|S v|_inf computed in exact Q, worst bound violation) for a float flux vector."""
    v = [Fraction(flux.get(rid, 0.0)) for rid in model.rxn_ids]  # float -> exact rational (no rounding)
    worst = Fraction(0)
    for row in model.S:
        s = sum((a * x for a, x in zip(row, v)), Fraction(0))
        worst = max(worst, abs(s))
    bound_viol = 0.0
    for x, lo, hi in zip(v, model.lb, model.ub):
        if not math.isinf(lo):
            bound_viol = max(bound_viol, float(_q(lo) - x))
        if not math.isinf(hi):
            bound_viol = max(bound_viol, float(x - _q(hi)))
    return max(float(worst), bound_viol, 0.0)


def _nullspace(rows: list[list[Fraction]], ncols: int) -> list[list[Fraction]]:
    """Exact nullspace basis of a matrix given as rows (Gauss-Jordan over Q)."""
    mat = [r[:] for r in rows]
    pivots: list[int] = []
    r = 0
    for c in range(ncols):
        pr = next((i for i in range(r, len(mat)) if mat[i][c] != 0), None)
        if pr is None:
            continue
        mat[r], mat[pr] = mat[pr], mat[r]
        piv = mat[r][c]
        mat[r] = [x / piv for x in mat[r]]
        for i in range(len(mat)):
            if i != r and mat[i][c] != 0:
                f = mat[i][c]
                mat[i] = [a - f * b for a, b in zip(mat[i], mat[r])]
        pivots.append(c)
        r += 1
        if r == len(mat):
            break
    free = [c for c in range(ncols) if c not in pivots]
    basis: list[list[Fraction]] = []
    for fcol in free:
        vec = [Fraction(0)] * ncols
        vec[fcol] = Fraction(1)
        for i, pc in enumerate(pivots):
            vec[pc] = -mat[i][fcol]
        basis.append(vec)
    return basis


def find_exact_farkas_certificate(model: FluxModel) -> FarkasCertificate | None:
    """Return an exactly-verified Q-rational Farkas certificate if (and only if) the flux polytope is empty.

    The system  S v = 0, lb <= v <= ub  (v free) is written A x <= b and split x = x+ - x-, so the frozen
    verifier's `y >= 0, y^T A' >= 0, y^T b < 0` check certifies emptiness exactly in Q.
    """
    n = len(model.rxn_ids)
    A: list[list[Fraction]] = []
    b: list[Fraction] = []
    names: list[str] = []
    for i, sp in enumerate(model.species):
        row = list(model.S[i])
        if any(x != 0 for x in row):
            A.append(row)
            b.append(Fraction(0))
            names.append(f"mass_balance_le[{sp}]")
            A.append([-x for x in row])
            b.append(Fraction(0))
            names.append(f"mass_balance_ge[{sp}]")
    for j, rid in enumerate(model.rxn_ids):
        e = [Fraction(0)] * n
        e[j] = Fraction(1)
        if not math.isinf(model.ub[j]):
            A.append(e[:])
            b.append(_q(model.ub[j]))
            names.append(f"flux_ub[{rid}]")
        if not math.isinf(model.lb[j]):
            A.append([-x for x in e])
            b.append(-_q(model.lb[j]))
            names.append(f"flux_lb[{rid}]")
    m = len(A)
    if m == 0:
        return None

    # Float search for a ray:  y >= 0, A^T y = 0, b^T y = -1, minimise sum(y).
    res = solve_fba_highs(
        c=[1.0] * m,
        A_eq=[[float(A[i][j]) for i in range(m)] for j in range(n)] + [[float(x) for x in b]],
        b_eq=[0.0] * n + [-1.0],
        bounds=[(0.0, None)] * m,
        maximize=False,
    )
    if res["status"] != "OPTIMAL":
        return None
    y_f = [max(0.0, float(v)) for v in res["primal"]]
    support = [i for i, v in enumerate(y_f) if v > 1e-9]
    if not support:
        return None

    # Exact repair: solve A_supp^T y_supp = 0 exactly and pick the nullspace vector nearest the float ray.
    at_rows = [[A[i][j] for i in support] for j in range(n)]
    basis = _nullspace(at_rows, len(support))
    if not basis:
        return None
    if len(basis) == 1:
        coeffs = [Fraction(1)]
    else:
        nmat = np.array([[float(x) for x in vec] for vec in basis]).T
        sol, *_ = np.linalg.lstsq(nmat, np.array([y_f[i] for i in support]), rcond=None)
        coeffs = [Fraction(float(c)).limit_denominator(10**6) for c in sol]
    y_sup = [sum((coeffs[k] * basis[k][t] for k in range(len(basis))), Fraction(0)) for t in range(len(support))]
    if all(v <= 0 for v in y_sup):
        y_sup = [-v for v in y_sup]
    y = [Fraction(0)] * m
    for t, i in enumerate(support):
        y[i] = y_sup[t]

    # Verify against the frozen exact verifier on the split system A' = [A | -A].
    a_split = [row + [-x for x in row] for row in A]
    valid, rhs_dot, supp_idx = verify_farkas_ray_exact(a_split, b, y)
    if not valid:
        return None
    return FarkasCertificate(
        dual_ray={names[i]: (y[i].numerator, y[i].denominator) for i in supp_idx},
        rhs_dot_product=(rhs_dot.numerator, rhs_dot.denominator),
        support_constraints=[names[i] for i in supp_idx],
        sparsified=len(supp_idx) < m,
        verified_exact_q=True,
        detail=f"Exact Q Farkas ray over {len(supp_idx)} of {m} constraints proves the flux polytope empty",
    )


MDF_MIN_FLUX = 1e-6  # default activity cut-off: a reaction with |flux| <= this is *not* an MDF constraint (a declared, recorded policy)
MDF_SUPPORT_FLOOR = 1e-12  # below this a flux is numerically zero: the reaction is outside the primal support
MDF_VERDICT_THRESHOLD_KJ_MOL = 1e-6  # the pipeline refutes an MDF at or below this


def _mdf_over(
    table: FrozenBioSymbolTable,
    flux: dict[str, float],
    active: list[Any],
    ratio_pins: dict[tuple[str, str], tuple[float, float]] | None,
) -> dict[str, Any]:
    """Max-min driving force LP over exactly the reactions in `active` (all with a known dG0', direction taken from `flux`)."""
    sp_by_sym = {s.symbol: s for s in table.species}
    mets = sorted({sym for r in active for sym in r.stoichiometry if sym not in MDF_ACTIVITY_ONE})
    midx = {s: i for i, s in enumerate(mets)}
    rows: list[list[float]] = []
    dg0: list[float] = []
    for r in active:
        sign = 1.0 if flux[r.rxn_id] > 0 else -1.0
        row = [0.0] * len(mets)
        for sym, coeff in r.stoichiometry.items():
            if sym in midx:
                row[midx[sym]] = sign * float(coeff.to_fraction())
        rows.append(row)
        dg0.append(sign * float(r.dg0_prime_kj_mol))
    ln_bounds = [
        (math.log(sp_by_sym[s].conc_bounds_M[0]), math.log(sp_by_sym[s].conc_bounds_M[1])) for s in mets
    ]
    pins: list[tuple[int, int, float, float]] = []
    pinned_present: list[str] = []
    for (num, den), (rlo, rhi) in (ratio_pins or {}).items():
        if num in midx and den in midx:
            pins.append((midx[num], midx[den], math.log(rlo), math.log(rhi)))
            pinned_present.append(f"{num}/{den}")
    temp_k = next(iter(table.compartment_env.values()), {}).get("T_K", 310.15)
    res = solve_mdf_highs(dg0, rows, ln_bounds, temp_k=temp_k, cofactor_ratio_ln_bounds=pins)
    if res["status"] != "OPTIMAL":
        return {"status": res["status"], "reason": "MDF LP not optimal", "mdf_kj_mol": None}
    return {
        "status": "OPTIMAL",
        "mdf_kj_mol": float(res["mdf_kj_mol"]),
        "bottleneck_reactions": [active[i].rxn_id for i in res["bottleneck_indices"]],
        "shadow_prices": {r.rxn_id: float(res["shadow_prices"][i]) for i, r in enumerate(active)},
        "pinned_ratios": pinned_present,
    }


def mdf_analysis(
    table: FrozenBioSymbolTable,
    flux: dict[str, float],
    ratio_pins: dict[tuple[str, str], tuple[float, float]] | None = None,
    min_flux: float = MDF_MIN_FLUX,
    support_floor: float = MDF_SUPPORT_FLOOR,
) -> dict[str, Any]:
    """Max-min driving force over reactions that carry flux, with pinned cofactor ratios.

    `min_flux` (the activity cut-off) and `support_floor` are explicit parameters and are recorded in the result (G8): MDF depends on
    the *sign pattern* of the fluxes, not their magnitude, so the cut-off is a numerical policy that must never decide a verdict
    silently. `support_sensitivity` re-solves the MDF LP with every reaction in the band `(support_floor, min_flux]` included
    (adding reactions can only lower the MDF): if that flips the verdict (nominal MDF above the verdict threshold, extended MDF at or
    below it) the status is `MDF_SUPPORT_DISCONTINUITY` and `mdf_kj_mol` is the *extended* (conservative) value, never the nominal.

    Returns status UNAVAILABLE (never a made-up number) when any active internal reaction lacks dG0'.
    """
    policy = {
        "min_flux": float(min_flux), "support_floor": float(support_floor),
        "verdict_threshold_kj_mol": MDF_VERDICT_THRESHOLD_KJ_MOL,
    }
    internal = [r for r in table.reactions if not r.is_exchange]
    active = [r for r in internal if abs(flux.get(r.rxn_id, 0.0)) > min_flux]
    band = [r for r in internal if support_floor < abs(flux.get(r.rxn_id, 0.0)) <= min_flux]
    if not active:
        return {"status": "UNAVAILABLE", "reason": "no active internal reactions", "mdf_kj_mol": None, **policy}
    missing = [r.rxn_id for r in active if r.dg0_prime_kj_mol is None]
    if missing:
        return {
            "status": "UNAVAILABLE",
            "reason": "missing dG0' for active reactions",
            "missing_dg0": missing,
            "mdf_kj_mol": None,
            **policy,
        }
    nominal = _mdf_over(table, flux, active, ratio_pins)
    if nominal["status"] != "OPTIMAL":
        return {"status": nominal["status"], "reason": nominal["reason"], "mdf_kj_mol": None, **policy}
    out: dict[str, Any] = {
        "status": "OPTIMAL",
        "mdf_kj_mol": nominal["mdf_kj_mol"],
        "bottleneck_reactions": nominal["bottleneck_reactions"],
        "shadow_prices": nominal["shadow_prices"],
        "pinned_ratios": nominal["pinned_ratios"],
        "n_active_reactions": len(active),
        **policy,
    }
    sens: dict[str, Any] = {
        "status": "NO_BAND", "band_reactions": [], "n_band_reactions": 0, "mdf_nominal_kj_mol": nominal["mdf_kj_mol"],
        "mdf_extended_kj_mol": None, "sign_flip": False,
    }
    if band:
        sens["status"] = "STABLE"
        sens["n_band_reactions"] = len(band)
        sens["band_reactions"] = [
            {"rxn_id": r.rxn_id, "flux": float(flux[r.rxn_id]), "dg0_prime_kj_mol": None if r.dg0_prime_kj_mol is None else float(r.dg0_prime_kj_mol)}
            for r in band
        ]
        unassessed = [r.rxn_id for r in band if r.dg0_prime_kj_mol is None]
        sens["unassessed_missing_dg0"] = unassessed
        extended = _mdf_over(table, flux, active + [r for r in band if r.dg0_prime_kj_mol is not None], ratio_pins)
        if extended["status"] != "OPTIMAL":
            sens["status"] = "INCONCLUSIVE_UNVERIFIED"  # the extended LP could not be solved: never certify on the nominal alone
            sens["reason"] = f"extended MDF LP is {extended['status']}"
        else:
            sens["mdf_extended_kj_mol"] = extended["mdf_kj_mol"]
            thr = MDF_VERDICT_THRESHOLD_KJ_MOL
            if nominal["mdf_kj_mol"] > thr and extended["mdf_kj_mol"] <= thr:
                sens["status"] = "MDF_SUPPORT_DISCONTINUITY"
                sens["sign_flip"] = True
                out["status"] = "MDF_SUPPORT_DISCONTINUITY"
                out["mdf_nominal_kj_mol"] = nominal["mdf_kj_mol"]
                out["mdf_kj_mol"] = extended["mdf_kj_mol"]  # conservative: includes every nonzero-flux reaction
                out["bottleneck_reactions"] = extended["bottleneck_reactions"]
                out["shadow_prices"] = extended["shadow_prices"]
                out["pinned_ratios"] = extended["pinned_ratios"]
                out["reason"] = (
                    f"MDF_SUPPORT_DISCONTINUITY: the MDF verdict flips from {nominal['mdf_kj_mol']:.4g} to {extended['mdf_kj_mol']:.4g} kJ/mol "
                    f"when the {len(band)} reaction(s) with {support_floor:g} < |flux| <= {min_flux:g} are counted "
                    f"({', '.join(r.rxn_id for r in band)}); the activity cut-off alone would decide it"
                )
    if unassessed_note := (sens.get("unassessed_missing_dg0") or None):
        sens["note"] = f"band reaction(s) without dG0' cannot be assessed: {', '.join(unassessed_note)}"
    out["support_sensitivity"] = sens
    return out
