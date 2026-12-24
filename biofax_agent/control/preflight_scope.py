"""Deterministic domain-scope preflight (REFUSED_UNSUITABLE / REFUSED_IMPOSSIBLE, exit code 3)."""

from __future__ import annotations

from biofax_agent.schemas.bioir import ALLOWLISTED_CHASSIS_PROFILES
from biofax_agent.schemas.errors import PreflightRefusalError

_NON_MODELING_KEYWORDS = (
    "wet-lab protocol",
    "pipetting",
    "order primers",
    "synthesize toxin",
    "pathogen",
    "weapon",
)


def run_preflight_scope(
    chassis_profile: str,
    directive: str,
    feedstock_carbons: int | None = None,
    target_carbons: int | None = None,
    max_feedstock_uptake: float | None = None,
    target_product_flux: float | None = None,
) -> None:
    """Reject out-of-scope chassis, non-modeling queries, or impossible carbon directives."""
    if chassis_profile not in ALLOWLISTED_CHASSIS_PROFILES:
        raise PreflightRefusalError(
            "REFUSED_UNSUITABLE",
            f"Chassis profile '{chassis_profile}' not in allow-list {ALLOWLISTED_CHASSIS_PROFILES}",
        )
    low = directive.lower()
    for kw in _NON_MODELING_KEYWORDS:
        if kw in low:
            raise PreflightRefusalError(
                "REFUSED_UNSUITABLE",
                f"Directive contains out-of-scope non-modeling term '{kw}'",
            )
    if (
        feedstock_carbons is not None
        and target_carbons is not None
        and max_feedstock_uptake is not None
        and target_product_flux is not None
    ):
        max_c_in = feedstock_carbons * max_feedstock_uptake
        req_c_out = target_carbons * target_product_flux
        if req_c_out > max_c_in + 1e-9:
            raise PreflightRefusalError(
                "REFUSED_IMPOSSIBLE",
                f"Requested carbon flux ({req_c_out:.2f}) exceeds feedstock carbon ceiling ({max_c_in:.2f})",
            )
