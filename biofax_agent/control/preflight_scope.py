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
    check_carbon_ceiling(feedstock_carbons, target_carbons, max_feedstock_uptake, target_product_flux)
    if hybrid_contract is not None:
        run_hybrid_preflight(hybrid_contract)


def check_carbon_ceiling(
    feedstock_carbons: int | None,
    target_carbons: int | None,
    max_feedstock_uptake: float | None,
    target_product_flux: float | None,
) -> None:
    """REFUSED_IMPOSSIBLE when the required product carbon flux provably exceeds the carbon the feedstock ceiling can supply."""
    if feedstock_carbons is None or target_carbons is None or max_feedstock_uptake is None or target_product_flux is None:
        return
    max_c_in = feedstock_carbons * max_feedstock_uptake
    req_c_out = target_carbons * target_product_flux
    if req_c_out > max_c_in + 1e-9:
        raise PreflightRefusalError(
            "REFUSED_IMPOSSIBLE",
            f"Requested carbon flux ({req_c_out:.2f}) exceeds feedstock carbon ceiling ({max_c_in:.2f})",
        )


def check_growth_model(chassis_profile: str, mu_min: float | None, has_growth_model: bool | None) -> None:
    """`mu_min > 0` needs a sealed growth-associated ATP demand (GAM); refuse it up front instead of failing after work was done."""
    if mu_min is None or mu_min <= 0 or has_growth_model is not False:
        return
    raise PreflightRefusalError(
        "GROWTH_MODEL_UNAVAILABLE",
        f"Sealed pack for {chassis_profile} carries no growth-associated ATP demand, so mu_min={mu_min:g} cannot be enforced. "
        f"Set mu_min to 0 (default for this chassis) or choose ecoli_iML1515.",
    )


def _resolve_text(loader: Any, text: str | None) -> str | None:
    raw = str(text or "")
    return loader.resolve_species(raw) or loader.resolve_species(re.sub(r"\(.*$", "", raw).strip())


def run_species_preflight(
    loader: Any,
    chassis_profile: str,
    feedstock_text: str | None,
    target_text: str | None,
    max_feedstock_uptake: float | None,
    mu_min: float | None,
    prod_min: float | None,
    *,
    require_resolved: bool = False,
) -> tuple[str | None, str | None]:
    """Deterministic, zero-spend pack-only refusals shared by `/projects`, `/plan`, `/runs` and `biofax run`.

    Order: growth-model readiness (mu_min > 0 on a chassis without a sealed GAM), then species resolution, then the carbon-ceiling
    check. Without `require_resolved`, a species that does not resolve is simply not checked (a later gate owns that refusal).
    Returns the resolved (feedstock, target) symbols.
    """
    try:
        has_growth = loader.load_chassis_gem(chassis_profile).get("gam_atp_mmol_gdw") is not None
    except Exception:  # noqa: BLE001 - an unreadable chassis pack is reported by the readiness gate, not guessed here
        has_growth = None
    check_growth_model(chassis_profile, mu_min, has_growth)
    feed, prod = _resolve_text(loader, feedstock_text), _resolve_text(loader, target_text)
    if require_resolved:
        for label, text, sym in (("feedstock", feedstock_text, feed), ("target product", target_text, prod)):
            if sym is None:
                raise PreflightRefusalError("REFUSED_UNSUITABLE", f"Cannot resolve {label} '{text}' to a species in the sealed metabolite pack")
    if feed is not None and prod is not None:
        idx = loader.species_index()
        check_carbon_ceiling(
            int(idx[feed]["formula"].get("C", 0)), int(idx[prod]["formula"].get("C", 0)), max_feedstock_uptake, prod_min,
        )
    return feed, prod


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
