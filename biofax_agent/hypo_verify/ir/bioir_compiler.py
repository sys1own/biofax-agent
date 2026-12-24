"""Pass 3 deterministic BioIR compiler: exact E*S=0, MNXM1/MNXM01 separation, Haldane check, JCS seal."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction

from biofax_agent.hypo_verify.ir.capabilities import UniversalArchetype
from biofax_agent.schemas.bioir import BioIR, BioModelBodyDraft, FrozenBioSymbolTable
from biofax_agent.schemas.certificates import StoichiometricImbalanceWitness
from biofax_agent.storage.sealing import SealTag, seal_jcs

R_GAS_KJ_MOL_K = 8.314462618e-3


@dataclass(frozen=True)
class Pass3Result:
    ok: bool
    bioir_seal: str | None = None
    witnesses: list[StoichiometricImbalanceWitness] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class BioIRCompiler:
    """Deterministic Pass 3 verifier and BLAKE3 sealer for biofax.bioir.v1."""

    def compile_and_seal(
        self,
        symbol_table: FrozenBioSymbolTable,
        body: BioModelBodyDraft,
    ) -> tuple[BioIR | None, Pass3Result]:
        errors: list[str] = []
        witnesses: list[StoichiometricImbalanceWitness] = []

        # 1. Validate target archetypes against frozen registry
        valid_archetypes = {a.value for a in UniversalArchetype}
        for arch in body.target_archetypes:
            if arch not in valid_archetypes:
                errors.append(f"Unknown archetype: {arch}")

        # 2. Build species lookup and check injective symbol resolution
        species_map = {}
        for sp in symbol_table.species:
            if sp.symbol in species_map:
                errors.append(f"AmbiguousAliasPoisoned: duplicate symbol '{sp.symbol}'")
            species_map[sp.symbol] = sp

        # 3. Exact Z/Q elemental & charge balance E * S_int = 0 + MNXM1/MNXM01 separation + Haldane
        temp_k = next(iter(symbol_table.compartment_env.values()), {}).get("T_K", 310.15)
        for rxn in symbol_table.reactions:
            if rxn.is_exchange:
                continue
            elem_bal: dict[str, Fraction] = {}
            charge_bal = Fraction(0)
            has_aq_h = False
            has_pmf_h = False
            unknown_sp = False

            for sym, rcoeff in rxn.stoichiometry.items():
                sp = species_map.get(sym)
                if sp is None:
                    errors.append(f"UnknownSpecies in {rxn.rxn_id}: {sym}")
                    unknown_sp = True
                    continue
                if sp.pmf_proton_role == "aqueous_buffer" or sp.mnx_id == "MNXM1":
                    has_aq_h = True
                if sp.pmf_proton_role == "translocated_pmf" or sp.mnx_id == "MNXM01":
                    has_pmf_h = True
                f = rcoeff.to_fraction()
                for el, cnt in sp.formula.items():
                    elem_bal[el] = elem_bal.get(el, Fraction(0)) + f * cnt
                charge_bal += f * sp.charge

            if unknown_sp:
                continue

            deficits: dict[str, tuple[int, int]] = {}
            for el, val in sorted(elem_bal.items()):
                if val != 0:
                    deficits[el] = (val.numerator, val.denominator)
            if charge_bal != 0:
                deficits["charge"] = (charge_bal.numerator, charge_bal.denominator)

            proton_conflation = has_aq_h and has_pmf_h
            if deficits or proton_conflation:
                detail_parts = []
                if deficits:
                    detail_parts.append(f"Elemental/charge deficits: {deficits}")
                if proton_conflation:
                    detail_parts.append("ProtonRoleConflation: MNXM1 (aqueous) and MNXM01 (PMF) conflated")
                witnesses.append(
                    StoichiometricImbalanceWitness(
                        rxn_id=rxn.rxn_id,
                        deficits=deficits,
                        proton_role_conflation=proton_conflation,
                        detail="; ".join(detail_parts),
                    )
                )
                errors.append(f"Conservation failure in {rxn.rxn_id}: {'; '.join(detail_parts)}")

            # Haldane thermodynamic consistency check
            if (
                rxn.dg0_prime_kj_mol is not None
                and rxn.kcat_fwd_s_inv is not None
                and rxn.kcat_rev_s_inv is not None
                and len(rxn.km_M) >= 2
            ):
                kf = rxn.kcat_fwd_s_inv[0]
                kr = rxn.kcat_rev_s_inv[0]
                sub_kms = [rxn.km_M[s] for s, c in rxn.stoichiometry.items() if c.num < 0 and s in rxn.km_M]
                prod_kms = [rxn.km_M[s] for s, c in rxn.stoichiometry.items() if c.num > 0 and s in rxn.km_M]
                if kr > 0 and sub_kms and prod_kms:
                    rt = R_GAS_KJ_MOL_K * temp_k
                    expected_keq = math.exp(-rxn.dg0_prime_kj_mol / rt)
                    implied_keq = (kf * math.prod(prod_kms)) / (kr * math.prod(sub_kms))
                    rel_err = abs(implied_keq - expected_keq) / max(expected_keq, 1e-12)
                    if rel_err > 1e-2:
                        errors.append(
                            f"HaldaneThermodynamicMismatch in {rxn.rxn_id}: "
                            f"expected Keq={expected_keq:.4g}, implied={implied_keq:.4g}"
                        )

        if errors or witnesses:
            return None, Pass3Result(ok=False, witnesses=witnesses, errors=errors)

        draft = BioIR(symbol_table=symbol_table, body=body)
        seal = seal_jcs(SealTag.BIOIR, draft.model_dump(mode="json", exclude={"bioir_seal"}))
        sealed = BioIR(symbol_table=symbol_table, body=body, bioir_seal=seal)
        return sealed, Pass3Result(ok=True, bioir_seal=seal)
