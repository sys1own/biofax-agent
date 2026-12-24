"""Frozen Core Z3 ladder delegating strictly to Layer 1 isolated z3_worker."""

from __future__ import annotations

from typing import Any

from biofax_agent.sandbox.z3_worker import check_formula_reconciliation_z3
from biofax_agent.schemas.certificates import Z3MusCertificate


def run_z3_reconciliation(
    reactants: list[dict[str, Any]],
    products: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any] | Z3MusCertificate]:
    res = check_formula_reconciliation_z3(reactants, products)
    if res.get("status") == "SAT":
        return True, res
    cert = Z3MusCertificate(
        unsat_core_labels=res.get("unsat_core", ["reconciliation_unsat"]),
        logic=res.get("logic", "QF_LIA"),
        detail="No positive integer stoichiometry reconciles elemental and charge balance",
    )
    return False, cert
