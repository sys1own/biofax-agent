"""Zero-token, candidate-independent global-bound infeasibility proof (Diagnose stage).

A relaxed LP is only a *sound* proof of global infeasibility when its reaction set is a superset of every network a
legal candidate could use for that chassis.  The bundled prototype packs carry NO genome-scale reaction table, so for
them this module fails honestly (`UNAVAILABLE_PACK_GAP`) and the normal CEGIS search proceeds.  When a sealed chassis
pack DOES attest a complete reaction superset (``gem["reaction_superset"]`` with ``scope == "COMPLETE_FOR_CHASSIS"``),
the relaxed LP is built from it with every reaction made reversible and unbounded (a strict relaxation), the locked
feedstock-uptake ceiling / product floor / growth-maintenance ATP demand are applied, and an *exact rational Farkas ray*
(verified by the frozen exact verifier) is required before ``DEFINITIVE_INFEASIBILITY_CERTIFIED`` may be claimed.
Nothing here is invented: the superset comes from the BLAKE3-sealed pack or the proof is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from biofax_agent.control.llm_two_stage import COFACTOR_SPECIES
from biofax_agent.schemas.bioir import (
    FrozenBioSymbolTable,
    MetaboliteSpecies,
    RationalCoeff,
    ReactionEntry,
)
from biofax_agent.schemas.certificates import FarkasCertificate
from biofax_agent.sim.network_lp import BIG_M, build_flux_model, find_exact_farkas_certificate, solve_lp

INORGANIC_EXCHANGE = ("h2o_c", "h_c", "pi_c", "co2_c")
SUPERSET_SCOPE = "COMPLETE_FOR_CHASSIS"
EXCHANGE_PREFIX = "EX_"
ATPM_ID = "ATPM_DEMAND"

CERTIFIED = "CERTIFIED_INFEASIBLE"
FEASIBLE = "RELAXATION_FEASIBLE"
UNAVAILABLE = "UNAVAILABLE_PACK_GAP"
UNPROVEN = "UNPROVEN_NO_EXACT_RAY"

_ATP_SPECIES = ("atp_c", "adp_c", "h2o_c", "pi_c", "h_c")


@dataclass(frozen=True)
class GlobalBoundResult:
    status: str
    detail: str
    certificate: FarkasCertificate | None = None
    relaxed_max_atp: float | None = None
    required_atp: float | None = None
    n_reactions: int = 0


def _gap(chassis: str, why: str) -> GlobalBoundResult:
    return GlobalBoundResult(
        UNAVAILABLE,
        f"Global-bound proof not attempted for {chassis}: {why}. A relaxed LP would not be a sound superset of all legal candidate "
        "networks, so no global infeasibility is claimed and the candidate-specific CEGIS search proceeds (pack gap: no sealed "
        "genome-scale reaction superset).",
    )


def attempt_global_bound(
    *,
    chassis: str,
    gem: dict[str, Any],
    species_index: dict[str, dict[str, Any]],
    feedstock: str,
    product: str,
    uptake_max: float,
    prod_min: float,
    mu_min: float,
) -> GlobalBoundResult:
    sup = gem.get("reaction_superset")
    if not isinstance(sup, dict) or not sup.get("reactions"):
        return _gap(chassis, "the sealed chassis pack carries no reaction superset")
    if sup.get("scope") != SUPERSET_SCOPE:
        return _gap(chassis, f"the pack's reaction superset is scoped {sup.get('scope')!r}, not {SUPERSET_SCOPE!r}")
    gam = gem.get("gam_atp_mmol_gdw")
    if mu_min > 0 and gam is None:
        return _gap(chassis, "the pack has no growth-associated ATP demand, so mu_min cannot be encoded in the relaxed LP")
    env = gem["compartment_env"]["c"]
    required = float(env.get("ngam_atp", 0.0)) + float(gam or 0.0) * mu_min

    needed: list[str] = []

    def add(sym: str) -> None:
        if sym not in needed:
            needed.append(sym)

    rxns: list[ReactionEntry] = []
    for r in sup["reactions"]:
        stoich = {s: RationalCoeff.from_int(int(c)) for s, c in r["stoichiometry"].items()}
        for s in stoich:
            add(s)
        # strict relaxation: direction and magnitude are unconstrained, so only stoichiometric structure can prove emptiness
        rxns.append(ReactionEntry(rxn_id=str(r["rxn_id"]), stoichiometry=stoich, reversible=True, flux_bounds_mmol_gdw_h=(-BIG_M, BIG_M)))
    for s in (feedstock, product, *_ATP_SPECIES):
        add(s)
    unknown = [s for s in needed if s not in species_index]
    if unknown:
        return _gap(chassis, f"superset references species outside the sealed metabolite index: {', '.join(sorted(unknown)[:5])}")

    def ex(sym: str, lo: float, hi: float) -> ReactionEntry:
        return ReactionEntry(
            rxn_id=f"{EXCHANGE_PREFIX}{sym}", stoichiometry={sym: RationalCoeff.from_int(-1)}, reversible=True,
            flux_bounds_mmol_gdw_h=(lo, hi), is_exchange=True,
        )

    rxns.append(ex(feedstock, -uptake_max, 0.0))
    rxns.append(ex(product, prod_min, BIG_M))
    # Boundary set = the pipeline's legal boundary, relaxed upward: inorganic species freely exchangeable, every other
    # non-cofactor species may be exported (a candidate's byproducts are a subset), and cofactors have NO exchange at all.
    for s in needed:
        if s in (feedstock, product) or s in COFACTOR_SPECIES:
            continue
        rxns.append(ex(s, -BIG_M, BIG_M) if s in INORGANIC_EXCHANGE else ex(s, 0.0, BIG_M))
    rxns.append(
        ReactionEntry(
            rxn_id=ATPM_ID,
            stoichiometry={s: RationalCoeff.from_int(v) for s, v in (("atp_c", -1), ("h2o_c", -1), ("adp_c", 1), ("pi_c", 1), ("h_c", 1))},
            reversible=False, flux_bounds_mmol_gdw_h=(required, BIG_M),
        )
    )
    species = [
        MetaboliteSpecies(
            symbol=s, compartment="c", mnx_id=species_index[s].get("mnx_id"), chebi_id=species_index[s].get("chebi_id"),
            inchikey=species_index[s].get("inchikey"), formula=dict(species_index[s]["formula"]), charge=int(species_index[s]["charge"]),
            is_cofactor_pinned=False, pmf_proton_role=species_index[s].get("pmf_proton_role", "none"),
        )
        for s in needed
    ]
    table = FrozenBioSymbolTable(
        chassis_profile=chassis,  # type: ignore[arg-type]
        compartment_env={"c": dict(env)}, species=species, reactions=rxns, cofactor_ratio_bounds=[],
        proteome_budget_g_gdw=float(env.get("proteome_g_gdw", 0.5)), assumptions_ledger=[],
    )
    model = build_flux_model(table)
    lp = solve_lp(model, {f"{EXCHANGE_PREFIX}{product}": 1.0}, maximize=True)
    if lp["status"] == "OPTIMAL":
        return GlobalBoundResult(FEASIBLE, "Relaxed superset LP is feasible at the locked requirements: no global infeasibility.", n_reactions=len(rxns))
    cert = find_exact_farkas_certificate(model)
    if cert is None:
        return GlobalBoundResult(UNPROVEN, "Relaxed LP reported infeasible but no exact rational Farkas ray could be verified; not claimed.", n_reactions=len(rxns))
    return GlobalBoundResult(
        CERTIFIED,
        f"The relaxed LP over the sealed reaction superset ({len(sup['reactions'])} reactions, all reversible/unbounded) is empty at the locked "
        f"requirements (uptake <= {uptake_max:g}, product >= {prod_min:g}, ATP demand >= {required:.4g} mmol/gDW/h); {cert.detail}.",
        certificate=cert, required_atp=required, n_reactions=len(rxns),
    )
