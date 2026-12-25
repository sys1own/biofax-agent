"""Two-stage (Reasoning prose -> Fast JSON) pathway proposal contract, prompts, and strict validation.

The LLM only *proposes* internal reactions over a sealed species vocabulary. Species identities,
formulas and charges always come from the sealed data pack; exchange / boundary reactions are added by
the deterministic verifier. Nothing here decides a verdict.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Protocol

from biofax_agent.schemas.bioir import RationalCoeff, ReactionEntry

RESERVED_RXN_PREFIXES = ("EX_", "ATPM", "DISS_", "DM_", "BIOMASS")
_RXN_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,23}$")
COFACTOR_SPECIES = frozenset(
    {"atp_c", "adp_c", "amp_c", "nad_c", "nadh_c", "nadp_c", "nadph_c", "coa_c", "accoa_c"}
)


class ProviderError(RuntimeError):
    """Structured, actionable live-provider failure (never silently converted to placeholder output)."""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.hint = hint


class ProviderCancelled(RuntimeError):
    """Raised by a provider when the cooperative cancel token fired while a metered call was streaming.

    The partial output is discarded (never used); spend already incurred is settled on the ledger before this is raised.
    """


@dataclass(frozen=True)
class CallUsage:
    model: str
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    cost_usd: float
    finish_reason: str = "stop"


@dataclass(frozen=True)
class TwoStageJsonResult:
    stage_a_text: str
    stage_b_json: dict[str, Any]
    usages: tuple[CallUsage, ...]

    @property
    def total_cost_usd(self) -> float:
        return sum(u.cost_usd for u in self.usages)

    @property
    def prompt_tokens(self) -> int:
        return sum(u.prompt_tokens for u in self.usages)

    @property
    def cached_tokens(self) -> int:
        return sum(u.cached_tokens for u in self.usages)

    @property
    def completion_tokens(self) -> int:
        return sum(u.completion_tokens for u in self.usages)


class LLMProvider(Protocol):
    """Metered live-provider contract. Implementations must settle real spend on the BudgetGovernor."""

    def two_stage_json(
        self,
        *,
        system: str,
        user: str,
        stage_b_instruction: str,
        cycle: int,
        role: str = "SEARCH",
        use_reasoner: bool = True,
    ) -> TwoStageJsonResult: ...

    def fast_json(
        self, *, system: str, user: str, cycle: int, role: str = "SEARCH", max_tokens: int = 1200
    ) -> tuple[dict[str, Any], CallUsage]: ...


# --------------------------------------------------------------------------------------------- prompts


def build_block_a(chassis_profile: str, species_index: dict[str, dict[str, Any]], lock: dict[str, Any]) -> str:
    vocab = []
    for sym, rec in sorted(species_index.items()):
        if rec.get("pmf_proton_role") == "translocated_pmf":
            continue
        formula = "".join(f"{el}{n if n != 1 else ''}" for el, n in rec["formula"].items())
        vocab.append(f"{sym}\t{formula}\t{rec['charge']:+d}")
    vocab_txt = "\n".join(vocab)
    return (
        "You are the pathway proposer inside Biofax-Agent, a deterministic constraint-based metabolic "
        "verification workspace. You only PROPOSE reactions; independent exact solvers decide everything "
        "else. Benign textbook metabolic modelling only.\n\n"
        f"Chassis profile: {chassis_profile}. Aeration regime: {lock['aeration']}.\n"
        f"Feedstock: {lock['feedstock']} (uptake ceiling {lock['uptake_max']} mmol/gDW/h). "
        f"Target product: {lock['product']}.\n"
        f"Locked requirements: growth modelled as ATP-demand proxy for mu_min={lock['mu_min']} 1/h; "
        f"minimum product flux {lock['prod_min']} mmol/gDW/h; NADH/NAD+ and ATP/ADP pools are pinned.\n"
        f"User directive (verbatim): {lock['directive']}\n\n"
        "RULES\n"
        "1. Use ONLY the species symbols below (symbol, formula, charge). Anything else is rejected.\n"
        "2. Propose ONLY internal reactions with >= 2 distinct species. The verifier adds feedstock uptake, "
        "product/by-product secretion, H2O/H+/Pi/CO2 exchange and the ATP-maintenance sink itself - never "
        "propose boundary, biomass or maintenance reactions.\n"
        "3. Every reaction must balance exactly in each element AND charge (include h_c, h2o_c, pi_c). "
        "Negative coefficient = consumed, positive = produced; use integers or \"a/b\" strings.\n"
        "4. Cofactor pools (ATP/ADP/AMP, NAD/NADH, NADP/NADPH, CoA/AcCoA) are pinned: they may only be "
        "interconverted by your reactions, never created from nothing.\n"
        "5. THERMODYNAMICS (mandatory): the sealed thermodynamic pack covers ONLY the ATP-maintenance reaction, which the "
        "verifier adds itself. For EVERY reaction you propose you MUST give dg0_prime_kj_mol (transformed standard Gibbs "
        "energy of the reaction AS WRITTEN, pH 7.5, I=0.25 M, 37 C) as a finite number from textbook thermodynamics. "
        "A null or missing value for any reaction that carries flux is refuted immediately (\"Thermodynamics unavailable: "
        "missing dG0'\"). The values are recorded as unverified LLM_INFERRED assumptions in the assumptions ledger: the "
        "user must approve them before the run can be certified, so give your best textbook estimate rather than null.\n"
        "6. Mark heterologous=true only for reactions absent from the native host.\n"
        "7. Keep the network minimal but complete: every intermediate must be producible from the feedstock "
        "and every cofactor must be regenerated within the network.\n\n"
        "SPECIES (symbol<TAB>formula<TAB>charge)\n"
        f"{vocab_txt}\n"
    )


def build_stage_a_user(block_b: str, block_c: str, cycle: int, max_cycles: int, history: str = "") -> str:
    return (
        f"CEGIS cycle {cycle + 1} of {max_cycles}.\n"
        f"[Block B - locked requirements and sealed world model]\n{block_b}\n\n"
        f"[Block C - active repair-sufficient state from the last counterexample]\n{block_c}\n\n"
        f"[Refuted candidates so far, with exact diagnoses]\n{history or 'No earlier candidates in this run.'}\n\n"
        "Design the network. Reason step by step: list each reaction with an explicit balanced equation, "
        "check C/H/O/N/P/charge balance of every line, then check the net ATP and NADH/NAD+ balance of the "
        "whole route. If a counterexample is given above, fix exactly what it reports.\n"
        "Be efficient: this is a textbook pathway, so do not re-derive stoichiometry or thermodynamics from first principles - "
        "write each reaction once, check its balance once, and give a dg0_prime_kj_mol NUMBER for every reaction "
        "(null is refuted as missing thermodynamics). End with the complete final reaction list."
    )


STAGE_B_INSTRUCTION = (
    "Project the analysis above into ONE JSON object and return ONLY that JSON, no prose, no code fence:\n"
    '{"pathway_name": str, "rationale": str (<= 40 words),\n'
    ' "reactions": [{"id": str (letters/digits/underscore, <= 24 chars, unique),\n'
    '                "stoichiometry": {species_symbol: integer or "a/b" string, ...},\n'
    '                "reversible": bool, "heterologous": bool, "dg0_prime_kj_mol": number (REQUIRED, copy it from the analysis; null only if the analysis truly gives none)}],\n'
    ' "byproducts": [species_symbol, ...]}\n'
    "byproducts lists species the cell may secrete (export only). Use only symbols from the SPECIES list."
)

PLAN_SYSTEM = (
    "You are the planning assistant (Flash) of Biofax-Agent, a constraint-based metabolic verification "
    "workspace. You fill a structured 6-field plan from a user's modelling goal. Benign textbook metabolic "
    "modelling only. Numbers the user typed (uptake ceiling, mu_min, min_product_flux, hardware limits) are authoritative: "
    "return them unchanged unless the modelling goal itself states a different number. Every value you choose yourself "
    "is shown to the user as an assumption they must approve. Return ONLY a JSON object."
)


# ------------------------------------------------------------------------------------------ validation


@dataclass(frozen=True)
class ProposalIssue:
    code: str
    detail: str


@dataclass
class ParsedProposal:
    pathway_name: str
    rationale: str
    reactions: list[ReactionEntry]
    byproducts: list[str]
    raw: dict[str, Any] = field(default_factory=dict)


def _coeff(value: Any) -> RationalCoeff:
    if isinstance(value, bool) or value is None:
        raise ValueError("coefficient must be a number or a/b string")
    try:
        frac = Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"unparseable coefficient {value!r}") from exc
    if frac == 0:
        raise ValueError("zero coefficient")
    if abs(frac) > 100:
        raise ValueError(f"implausible coefficient {value!r}")
    return RationalCoeff.from_fraction(frac)


def parse_network_proposal(
    data: dict[str, Any],
    species_index: dict[str, dict[str, Any]],
    max_reactions: int = 40,
) -> tuple[ParsedProposal | None, list[ProposalIssue]]:
    """Strictly validate the Stage-B JSON. Returns (proposal, []) or (None, issues) - never partial."""
    issues: list[ProposalIssue] = []
    rxns_in = data.get("reactions")
    if not isinstance(rxns_in, list) or not rxns_in:
        return None, [ProposalIssue("EMPTY_PROPOSAL", "reactions must be a non-empty list")]
    if len(rxns_in) > max_reactions:
        return None, [ProposalIssue("TOO_MANY_REACTIONS", f"{len(rxns_in)} > {max_reactions}")]

    out: list[ReactionEntry] = []
    seen_ids: set[str] = set()
    for k, r in enumerate(rxns_in):
        if not isinstance(r, dict):
            issues.append(ProposalIssue("MALFORMED_REACTION", f"reaction #{k} is not an object"))
            continue
        rid = str(r.get("id", ""))
        if not _RXN_ID_RE.match(rid):
            issues.append(ProposalIssue("BAD_REACTION_ID", f"{rid!r}: use letters/digits/underscore, <= 24 chars"))
            continue
        if rid.upper().startswith(RESERVED_RXN_PREFIXES):
            issues.append(ProposalIssue("RESERVED_REACTION_ID", f"{rid}: boundary/maintenance reactions are added by the verifier"))
            continue
        if rid in seen_ids:
            issues.append(ProposalIssue("DUPLICATE_REACTION_ID", rid))
            continue
        seen_ids.add(rid)
        stoich_in = r.get("stoichiometry")
        if not isinstance(stoich_in, dict) or len(stoich_in) < 2:
            issues.append(
                ProposalIssue("BOUNDARY_OR_EMPTY_REACTION", f"{rid}: needs >= 2 distinct species (exchanges are added by the verifier)")
            )
            continue
        stoich: dict[str, RationalCoeff] = {}
        ok = True
        for sym, val in stoich_in.items():
            if sym not in species_index:
                issues.append(
                    ProposalIssue("UNKNOWN_SPECIES", f"{rid}: '{sym}' is not in the sealed species vocabulary")
                )
                ok = False
                continue
            try:
                stoich[sym] = _coeff(val)
            except ValueError as exc:
                issues.append(ProposalIssue("BAD_COEFFICIENT", f"{rid}/{sym}: {exc}"))
                ok = False
        if not ok:
            continue
        if not any(c.num < 0 for c in stoich.values()) or not any(c.num > 0 for c in stoich.values()):
            issues.append(ProposalIssue("ONE_SIDED_REACTION", f"{rid}: needs both consumed and produced species"))
            continue
        dg0 = r.get("dg0_prime_kj_mol")
        if dg0 is not None:
            try:
                dg0 = float(dg0)
                if not (-500.0 <= dg0 <= 500.0):
                    raise ValueError
            except (TypeError, ValueError):
                issues.append(ProposalIssue("BAD_DG0", f"{rid}: dg0_prime_kj_mol must be a number in [-500, 500] or null"))
                continue
        reversible = bool(r.get("reversible", True))
        out.append(
            ReactionEntry(
                rxn_id=rid,
                stoichiometry=stoich,
                reversible=reversible,
                flux_bounds_mmol_gdw_h=(-1000.0, 1000.0) if reversible else (0.0, 1000.0),
                dg0_prime_kj_mol=dg0,
                dg_source="USER_PRIOR" if dg0 is not None else None,
                is_exchange=False,  # structural fact enforced by the verifier, never taken from the LLM
                is_heterologous=bool(r.get("heterologous", False)),
            )
        )

    byproducts_in = data.get("byproducts", [])
    byproducts: list[str] = []
    if not isinstance(byproducts_in, list):
        issues.append(ProposalIssue("BAD_BYPRODUCTS", "byproducts must be a list of species symbols"))
    else:
        for sym in byproducts_in:
            rec = species_index.get(str(sym))
            if rec is None:
                issues.append(ProposalIssue("UNKNOWN_SPECIES", f"byproduct '{sym}' is not in the sealed vocabulary"))
            elif str(sym) in COFACTOR_SPECIES or rec["formula"].get("P"):
                issues.append(ProposalIssue("CANNOT_SECRETE", f"byproduct '{sym}' is a pinned cofactor or phosphorylated intermediate"))
            elif str(sym) not in byproducts:
                byproducts.append(str(sym))
    if issues:
        return None, issues
    return (
        ParsedProposal(
            pathway_name=str(data.get("pathway_name", "proposed_pathway"))[:80],
            rationale=str(data.get("rationale", ""))[:400],
            reactions=out,
            byproducts=byproducts,
            raw=json.loads(json.dumps(data)),
        ),
        [],
    )
