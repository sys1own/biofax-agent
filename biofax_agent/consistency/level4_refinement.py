"""Level 4 Consistency Gate: Refinement, supersession, and Patankar steady-state reliability guard."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Level4Result:
    ok: bool
    rho_conv: float
    detail: str


def check_level4_refinement(rho_conv: float, min_rho_threshold: float = 0.05) -> Level4Result:
    """Reject pseudo-steady-state Patankar stalls where rho_conv < threshold (Duhem-Quine guard)."""
    ok = rho_conv >= min_rho_threshold
    return Level4Result(
        ok=ok,
        rho_conv=rho_conv,
        detail="Steady-state convergence verified" if ok else f"Patankar stall detected (rho_conv={rho_conv:.4f} < {min_rho_threshold})",
    )
