"""Isolated SCIP 10.0 exact rational MILP + IIS worker with fail-closed fallback."""

from __future__ import annotations

import json
import sys
from typing import Any

from biofax_agent.sandbox.limits import ResourceLimits
from biofax_agent.sandbox.runner import run_isolated_worker


def _handle_request(req: dict[str, Any]) -> dict[str, Any]:
    try:
        import pyscipopt
    except ImportError:
        return {
            "status": "INCONCLUSIVE_UNVERIFIED",
            "exact_rational_mode": False,
            "detail": "pyscipopt not installed; fail-closed fallback",
        }

    m = pyscipopt.Model("biofax_exact_milp")
    m.hideOutput()

    exact_requested = bool(req.get("exact_rational", True))
    exact_enabled = False
    if exact_requested and hasattr(m, "enableExactSolving"):
        try:
            m.enableExactSolving(True)
            exact_enabled = True
        except Exception:
            exact_enabled = False

    if exact_requested and not exact_enabled and req.get("require_exact", False):
        return {
            "status": "INCONCLUSIVE_UNVERIFIED",
            "exact_rational_mode": False,
            "detail": "SCIP exact rational mode unavailable on host; fail-closed",
        }

    variables: dict[str, Any] = {}
    for v in req.get("variables", []):
        vtype = v.get("vtype", "C")
        lb = v.get("lb", 0.0)
        ub = v.get("ub", None)
        variables[v["name"]] = m.addVar(name=v["name"], vtype=vtype, lb=lb, ub=ub)

    for c in req.get("constraints", []):
        expr = sum(float(coeff) * variables[name] for name, coeff in c["terms"].items())
        sense = c.get("sense", "<=")
        rhs = float(c["rhs"])
        cname = c["name"]
        if sense == "<=":
            m.addCons(expr <= rhs, name=cname)
        elif sense == ">=":
            m.addCons(expr >= rhs, name=cname)
        elif sense == "==":
            m.addCons(expr == rhs, name=cname)

    obj_terms = req.get("objective", {})
    if obj_terms:
        obj_expr = sum(float(coeff) * variables[name] for name, coeff in obj_terms.items())
        m.setObjective(obj_expr, sense=req.get("sense", "maximize"))

    m.optimize()
    status = m.getStatus()
    if status == "optimal":
        sol = {name: float(m.getVal(var)) for name, var in variables.items()}
        return {
            "status": "OPTIMAL",
            "exact_rational_mode": exact_enabled,
            "objective": float(m.getObjVal()),
            "solution": sol,
        }
    if status == "infeasible":
        iis_names: list[str] = []
        if hasattr(m, "generateIIS"):
            try:
                m.generateIIS()
                iis = m.getIIS()
                if iis is not None and hasattr(iis, "getConss"):
                    iis_names = [c.name for c in iis.getConss()]
            except Exception:
                iis_names = [c["name"] for c in req.get("constraints", [])]
        if not iis_names:
            iis_names = [c["name"] for c in req.get("constraints", [])]
        return {
            "status": "INFEASIBLE",
            "exact_rational_mode": exact_enabled,
            "iis_constraints": iis_names,
        }
    return {
        "status": "INCONCLUSIVE_UNVERIFIED",
        "exact_rational_mode": exact_enabled,
        "detail": f"SCIP status={status}",
    }


def solve_milp_exact_or_iis(
    variables: list[dict[str, Any]],
    constraints: list[dict[str, Any]],
    objective: dict[str, float] | None = None,
    sense: str = "maximize",
    exact_rational: bool = True,
    require_exact: bool = False,
    limits: ResourceLimits | None = None,
) -> dict[str, Any]:
    return run_isolated_worker(
        "biofax_agent.sandbox.scip_worker",
        {
            "variables": variables,
            "constraints": constraints,
            "objective": objective or {},
            "sense": sense,
            "exact_rational": exact_rational,
            "require_exact": require_exact,
        },
        limits=limits,
    )


if __name__ == "__main__":
    raw = sys.stdin.read()
    resp = _handle_request(json.loads(raw))
    sys.stdout.write(json.dumps(resp))
