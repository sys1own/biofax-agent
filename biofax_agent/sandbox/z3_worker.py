"""Single-thread Z3 worker strictly for MCC formula reconciliation and <=6-var kinetic boundaries."""

from __future__ import annotations

import json
import sys
from typing import Any

from biofax_agent.sandbox.limits import ResourceLimits
from biofax_agent.sandbox.runner import run_isolated_worker


def _handle_request(req: dict[str, Any]) -> dict[str, Any]:
    import z3

    z3.set_param("parallel.enable", False)
    z3.set_param("sat.random_seed", 0)
    z3.set_param("smt.random_seed", 0)

    mode = req.get("mode")
    if mode == "formula_reconciliation":
        # Check whether integer stoichiometric multipliers can reconcile a reaction's elemental/charge balance
        # req: {"reactants": [{"symbol": ..., "formula": {...}, "charge": int}], "products": [...]}
        s = z3.Solver()
        s.set("unsat_core", True)
        reactants = req.get("reactants", [])
        products = req.get("products", [])
        r_vars = [z3.Int(f"r_{i}") for i in range(len(reactants))]
        p_vars = [z3.Int(f"p_{i}") for i in range(len(products))]
        for i, rv in enumerate(r_vars):
            s.assert_and_track(rv >= 1, f"pos_r_{reactants[i]['symbol']}")
        for i, pv in enumerate(p_vars):
            s.assert_and_track(pv >= 1, f"pos_p_{products[i]['symbol']}")

        elements: set[str] = set()
        for sp in reactants + products:
            elements.update(sp.get("formula", {}).keys())

        for elem in sorted(elements):
            lhs = z3.Sum([rv * int(reactants[i]["formula"].get(elem, 0)) for i, rv in enumerate(r_vars)])
            rhs = z3.Sum([pv * int(products[i]["formula"].get(elem, 0)) for i, pv in enumerate(p_vars)])
            s.assert_and_track(lhs == rhs, f"elem_{elem}")

        lhs_q = z3.Sum([rv * int(reactants[i].get("charge", 0)) for i, rv in enumerate(r_vars)])
        rhs_q = z3.Sum([pv * int(products[i].get("charge", 0)) for i, pv in enumerate(p_vars)])
        s.assert_and_track(lhs_q == rhs_q, "charge_balance")

        res = s.check()
        if res == z3.sat:
            m = s.model()
            return {
                "status": "SAT",
                "reactant_coeffs": {reactants[i]["symbol"]: m[r_vars[i]].as_long() for i in range(len(reactants))},
                "product_coeffs": {products[i]["symbol"]: m[p_vars[i]].as_long() for i in range(len(products))},
            }
        core = [str(c) for c in s.unsat_core()]
        return {"status": "UNSAT", "unsat_core": core, "logic": "QF_LIA"}

    if mode == "kinetic_boundary":
        # Strictly <= 6 variables polynomial boundary check in QF_NRA
        variables = req.get("variables", [])
        if len(variables) > 6:
            return {"status": "REJECTED", "error": "Z3 kinetic boundary restricted to <= 6 variables"}
        s = z3.Solver()
        z3_vars = {v["name"]: z3.Real(v["name"]) for v in variables}
        for v in variables:
            zv = z3_vars[v["name"]]
            s.add(zv >= float(v["lo"]), zv <= float(v["hi"]))
        for c in req.get("linear_ineqs", []):
            # sum(coeff * var) <= rhs
            expr = z3.Sum([float(coeff) * z3_vars[name] for name, coeff in c["terms"].items()])
            s.add(expr <= float(c["rhs"]))
        res = s.check()
        return {"status": "SAT" if res == z3.sat else "UNSAT", "logic": "QF_NRA"}

    return {"status": "ERROR", "error": f"Unknown Z3 mode: {mode}"}


def check_formula_reconciliation_z3(
    reactants: list[dict[str, Any]],
    products: list[dict[str, Any]],
    limits: ResourceLimits | None = None,
) -> dict[str, Any]:
    return run_isolated_worker(
        "biofax_agent.sandbox.z3_worker",
        {"mode": "formula_reconciliation", "reactants": reactants, "products": products},
        limits=limits,
    )


def check_kinetic_boundary_z3(
    variables: list[dict[str, Any]],
    linear_ineqs: list[dict[str, Any]],
    limits: ResourceLimits | None = None,
) -> dict[str, Any]:
    return run_isolated_worker(
        "biofax_agent.sandbox.z3_worker",
        {"mode": "kinetic_boundary", "variables": variables, "linear_ineqs": linear_ineqs},
        limits=limits,
    )


if __name__ == "__main__":
    raw = sys.stdin.read()
    resp = _handle_request(json.loads(raw))
    sys.stdout.write(json.dumps(resp))
