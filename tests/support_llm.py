"""Test-only scripted LLM provider and reference networks. Never imported by the package."""

from __future__ import annotations

import copy
from typing import Any

from biofax_agent.control.deepseek_provider import ModelPricing, load_deepseek_pricing
from biofax_agent.control.llm_two_stage import CallUsage, ProviderError, TwoStageJsonResult
from biofax_agent.governance.budget_governor import BudgetGovernor


def rxn(rid: str, stoich: dict[str, Any], dg0: float | None, reversible: bool = True, het: bool = False) -> dict[str, Any]:
    return {"id": rid, "stoichiometry": stoich, "reversible": reversible, "heterologous": het, "dg0_prime_kj_mol": dg0}


# Textbook E. coli mixed-acid fermentation core (glycolysis + PFL + ethanol/acetate branches), hand-checked balanced.
MIXED_ACID_NETWORK: dict[str, Any] = {
    "pathway_name": "mixed-acid ethanol fermentation core",
    "rationale": "Glycolysis to pyruvate, PFL to acetyl-CoA, ethanol and acetate branches balance NADH and make ATP.",
    "reactions": [
        rxn("HEX1", {"glc__D_c": -1, "atp_c": -1, "g6p_c": 1, "adp_c": 1, "h_c": 1}, -16.7, reversible=False),
        rxn("PGI", {"g6p_c": -1, "f6p_c": 1}, 2.5),
        rxn("PFK", {"f6p_c": -1, "atp_c": -1, "fdp_c": 1, "adp_c": 1, "h_c": 1}, -14.2, reversible=False),
        rxn("FBA", {"fdp_c": -1, "dhap_c": 1, "g3p_c": 1}, 22.8),
        rxn("TPI", {"dhap_c": -1, "g3p_c": 1}, 5.5),
        rxn("GAPD", {"g3p_c": -1, "nad_c": -1, "pi_c": -1, "13dpg_c": 1, "nadh_c": 1, "h_c": 1}, 6.3),
        rxn("PGK", {"13dpg_c": -1, "adp_c": -1, "3pg_c": 1, "atp_c": 1}, -18.8),
        rxn("PGM", {"3pg_c": -1, "2pg_c": 1}, 4.4),
        rxn("ENO", {"2pg_c": -1, "pep_c": 1, "h2o_c": 1}, 1.8),
        rxn("PYK", {"pep_c": -1, "adp_c": -1, "h_c": -1, "pyr_c": 1, "atp_c": 1}, -27.5, reversible=False),
        rxn("PFL", {"pyr_c": -1, "coa_c": -1, "accoa_c": 1, "for_c": 1}, -16.3, reversible=False),
        rxn("ACALD", {"accoa_c": -1, "nadh_c": -1, "h_c": -1, "acald_c": 1, "nad_c": 1, "coa_c": 1}, -3.4),
        rxn("ALCD", {"acald_c": -1, "nadh_c": -1, "h_c": -1, "etoh_c": 1, "nad_c": 1}, -23.7),
        rxn("PTAACK", {"accoa_c": -1, "adp_c": -1, "pi_c": -1, "ac_c": 1, "atp_c": 1, "coa_c": 1}, -9.0, reversible=False),
    ],
    "byproducts": ["ac_c", "for_c"],
}

# Redox/energy-imbalanced first draft: ethanol only, no ATP-making branch (infeasible at mu_min=0.2, uptake 10).
ETHANOL_ONLY_NETWORK: dict[str, Any] = {
    **copy.deepcopy(MIXED_ACID_NETWORK),
    "reactions": [r for r in copy.deepcopy(MIXED_ACID_NETWORK)["reactions"] if r["id"] != "PTAACK"],
    "byproducts": ["for_c"],
}

UNBALANCED_NETWORK: dict[str, Any] = {
    **copy.deepcopy(MIXED_ACID_NETWORK),
    "reactions": [
        # missing proton: charge/H imbalance the exact verifier must catch
        rxn("HEX1", {"glc__D_c": -1, "atp_c": -1, "g6p_c": 1, "adp_c": 1}, -16.7, reversible=False),
        *[r for r in copy.deepcopy(MIXED_ACID_NETWORK)["reactions"] if r["id"] != "HEX1"],
    ],
}


class ScriptedProvider:
    """Replays queued Stage-B JSON proposals while metering synthetic-but-priced usage on the governor."""

    PROMPT_TOK, COMPLETION_TOK = 3200, 1800

    def __init__(
        self,
        budget: BudgetGovernor,
        proposals: list[dict[str, Any]],
        fail_with: ProviderError | None = None,
        fast_payload: dict[str, Any] | None = None,
    ) -> None:
        self.budget = budget
        self.fast_payload = fast_payload if fast_payload is not None else {}
        self.proposals = list(proposals)
        self.calls: list[dict[str, Any]] = []
        self.fail_with = fail_with
        _, pricing = load_deepseek_pricing()
        self.pricing: dict[str, ModelPricing] = pricing

    def _meter(self, model: str, cycle: int) -> CallUsage:
        p = self.pricing[model]
        cost = p.compute_usd(self.PROMPT_TOK, 1000, self.COMPLETION_TOK)
        if not self.budget.reserve(cost * 1.2):
            raise ProviderError("BUDGET_EXHAUSTED", "scripted budget exhausted")
        self.budget.settle(cost, "SEARCH", model, cycle, {"prompt_tokens": self.PROMPT_TOK, "completion_tokens": self.COMPLETION_TOK})
        return CallUsage(model, self.PROMPT_TOK, 1000, self.COMPLETION_TOK, cost)

    def two_stage_json(self, *, system: str, user: str, stage_b_instruction: str, cycle: int, role: str = "SEARCH", use_reasoner: bool = True) -> TwoStageJsonResult:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append({"system": system, "user": user, "cycle": cycle})
        if not self.proposals:
            raise ProviderError("PROVIDER_EMPTY_OUTPUT", "scripted provider has no more proposals")
        data = self.proposals.pop(0)
        usages = (self._meter("deepseek-reasoner", cycle + 1), self._meter("deepseek-chat", cycle + 1))  # 1-based CEGIS cycle, like the real provider
        return TwoStageJsonResult(stage_a_text="scripted reasoning", stage_b_json=copy.deepcopy(data), usages=usages)

    def fast_json(self, *, system: str, user: str, cycle: int, role: str = "SEARCH", max_tokens: int = 1200) -> tuple[dict[str, Any], CallUsage]:
        if self.fail_with is not None:
            raise self.fail_with
        return copy.deepcopy(self.fast_payload), self._meter("deepseek-chat", cycle)
