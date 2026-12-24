"""Infeasibility Prover: Produces exact Q-rational FarkasCertificate or SCIP MilpIisCertificate."""

from __future__ import annotations

from fractions import Fraction

from biofax_agent.hypo_verify.solvers.farkas_exact import verify_farkas_ray_exact
from biofax_agent.schemas.certificates import FarkasCertificate


def prove_infeasibility(
    constraint_names: list[str],
    A: list[list[Fraction]],
    b: list[Fraction],
    candidate_ray: list[Fraction],
) -> FarkasCertificate | None:
    """Certify exact Q-rational infeasibility y >= 0, y^T A >= 0, y^T b < 0."""
    valid, rhs_dot, support = verify_farkas_ray_exact(A, b, candidate_ray)
    if not valid:
        return None
    dual_ray = {
        constraint_names[i]: (candidate_ray[i].numerator, candidate_ray[i].denominator)
        for i in support
    }
    return FarkasCertificate(
        dual_ray=dual_ray,
        rhs_dot_product=(rhs_dot.numerator, rhs_dot.denominator),
        support_constraints=[constraint_names[i] for i in support],
        sparsified=len(support) < len(constraint_names),
        verified_exact_q=True,
        detail=f"Exact Q Farkas ray verified over {len(support)} support constraints",
    )
