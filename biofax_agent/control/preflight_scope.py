"""Deterministic domain-scope preflight (REFUSED_UNSUITABLE / REFUSED_IMPOSSIBLE, exit code 3).

Two independent gates must both pass before any paid call is made:

1. a **positive** gate: the directive must express a constraint-based metabolic-modeling intent (a recognised modeling
   term, or the name of a species from the sealed metabolite pack), so unrelated requests are refused rather than being
   forced through the glucose-to-ethanol defaults;
2. a **negative** gate: wet-lab / biosecurity terms are refused outright.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from biofax_agent.composition.hybrid_wiring import contract_from_dict
from biofax_agent.schemas.bioir import ALLOWLISTED_CHASSIS_PROFILES
from biofax_agent.schemas.errors import HybridUnitMismatchError, PreflightRefusalError
from biofax_agent.schemas.hybrid import ALLOWLISTED_HYBRID_DOMAINS, HybridDomain
from biofax_agent.schemas.math_ops import UnsupportedMathWitness, check_ast_supported

_NON_MODELING_KEYWORDS = (
    "wet-lab protocol",
    "pipetting",
    "order primers",
    "synthesize toxin",
    "pathogen",
    "weapon",
)

# Recognised constraint-based metabolic-modeling vocabulary (whole-word-prefix match, case-insensitive).
_MODELING_INTENT = re.compile(
    r"\b(metabol\w*|pathway\w*|flux\w*|fba|fva|ecfba|stoichiometr\w*|conservation|"
    r"glycoly\w*|ferment\w*|anaerob\w*|aerob\w*|respirat\w*|biosynth\w*|catabol\w*|anabol\w*|"
    r"yield\w*|titer|titre|growth|biomass|mu_?min|maintenance|ngam|"
    r"thermodynam\w*|mdf|gibbs|delta-?g\w*|driving\s+force|cofactor\w*|redox|nad\w*|atp|adp|"
    r"enzyme\w*|proteome|kcat|k_cat|chassis|genome-?scale|feedstock|"
    r"glucose|xylose|glycerol|acetate|ethanol|lactate|succinate|formate|pyruvate|butanol|citrate|malate|fumarate)\b",
    re.IGNORECASE,
)


def has_modeling_intent(directive: str, known_terms: Iterable[str] | None = None) -> bool:
    """True if the directive names a metabolic-modeling concept or a sealed-pack species."""
    if _MODELING_INTENT.search(directive):
        return True
    low = directive.lower()
    for term in known_terms or ():
        t = str(term).strip().lower()
        if len(t) >= 4 and re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", low):
            return True
    return False


def pack_species_terms(species_index: dict[str, dict]) -> list[str]:
    """Human-readable names and symbols from the sealed species index (used as extra positive-intent terms)."""
    terms: list[str] = []
    for sym, rec in species_index.items():
        terms.append(sym)
        terms.extend(str(n) for n in rec.get("names", []))
    return terms


def run_preflight_scope(
    chassis_profile: str,
    directive: str,
    feedstock_carbons: int | None = None,
    target_carbons: int | None = None,
    max_feedstock_uptake: float | None = None,
    target_product_flux: float | None = None,
    known_terms: Iterable[str] | None = None,
    hybrid_contract: dict[str, Any] | None = None,
) -> None:
    """Reject out-of-scope chassis, non-modeling queries, or impossible carbon directives (fail closed).

    With `hybrid_contract` (hybrid mode only) the coupling contract is also checked here, at zero cost: a domain outside the
    five allow-listed process-engineering domains is `REFUSED_UNSUITABLE`; a port bridge or equation whose exact Q^7
    dimensions do not close is `REFUSED_IMPOSSIBLE` (`E_HYBRID_UNIT_MISMATCH`).
    """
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
    if not has_modeling_intent(directive, known_terms):
        raise PreflightRefusalError(
            "REFUSED_UNSUITABLE",
            "Directive does not describe a constraint-based metabolic-modeling task "
            "(no pathway, flux, yield, thermodynamic, growth or pack-species term found)",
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
    if hybrid_contract is not None:
        run_hybrid_preflight(hybrid_contract)


def run_hybrid_preflight(hybrid_contract: dict[str, Any]) -> None:
    """Zero-spend scope + dimensional check of a hybrid coupling contract (raises PreflightRefusalError)."""
    dom = hybrid_contract.get("domain") if isinstance(hybrid_contract, dict) else None
    if dom not in {d.value for d in ALLOWLISTED_HYBRID_DOMAINS}:
        raise PreflightRefusalError(
            "REFUSED_UNSUITABLE",
            f"hybrid domain {dom!r} is outside the allow-list ({', '.join(d.value for d in ALLOWLISTED_HYBRID_DOMAINS)})",
        )
    HybridDomain(dom)
    try:
        contract_from_dict(hybrid_contract)
    except HybridUnitMismatchError as exc:
        raise PreflightRefusalError("REFUSED_IMPOSSIBLE", f"{exc.code}: {exc.detail}") from exc
    except ValueError as exc:
        raise PreflightRefusalError("REFUSED_UNSUITABLE", f"hybrid contract rejected: {exc}") from exc


def preflight_check_math_ast(ast: Any) -> UnsupportedMathWitness | None:
    """Zero-spend structural check of a proposed math AST: the first unknown operator / arity mismatch as a witness, else None.

    The caller routes a witness to a CEGIS reformulation (`transduce_unsupported_math_witness`) before any solver call is paid for.
    """
    return check_ast_supported(ast)
