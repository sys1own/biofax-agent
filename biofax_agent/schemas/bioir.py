"""Canonical biofax.bioir.v1 Pydantic v2 schemas (Pass 1 & Pass 2 Contracts)."""

from __future__ import annotations

from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RationalCoeff(BaseModel):
    model_config = ConfigDict(frozen=True)

    num: int
    den: int = Field(default=1, gt=0)

    def to_fraction(self) -> Fraction:
        return Fraction(self.num, self.den)

    @classmethod
    def from_int(cls, n: int) -> RationalCoeff:
        return cls(num=n, den=1)

    @classmethod
    def from_fraction(cls, f: Fraction) -> RationalCoeff:
        return cls(num=f.numerator, den=f.denominator)


class MetaboliteSpecies(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    compartment: Literal["c", "e", "p", "m", "x", "v", "r", "g", "n", "cf"] = "c"
    mnx_id: str | None = None
    chebi_id: str | None = None
    inchikey: str | None = None
    formula: dict[str, int]
    charge: int
    conc_bounds_M: tuple[float, float] = (1e-6, 1e-1)
    is_cofactor_pinned: bool = False
    pmf_proton_role: Literal["none", "aqueous_buffer", "translocated_pmf"] = "none"


class ReactionEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    rxn_id: str
    stoichiometry: dict[str, RationalCoeff]
    reversible: bool = True
    flux_bounds_mmol_gdw_h: tuple[float, float] = (-1000.0, 1000.0)
    dg0_prime_kj_mol: float | None = None
    dg_cov_row_idx: int | None = None
    dg_source: Literal["TECRDB_EXP", "EQUILIBRATOR_CC", "DGPREDICTOR", "USER_PRIOR"] | None = None
    kcat_fwd_s_inv: tuple[float, float] | None = None
    kcat_rev_s_inv: tuple[float, float] | None = None
    kcat_tier: Literal[
        "TIER_A_EXP", "TIER_B_CATPRED_UQ", "TIER_C_UNIKP_FALLBACK", "NON_ENZYMATIC"
    ] = "NON_ENZYMATIC"
    enzyme_mw_kda: float | None = None
    subunit_stoichiometry: dict[str, int] = Field(default_factory=dict)
    km_M: dict[str, float] = Field(default_factory=dict)
    smarts_rule_id: str | None = None
    smarts_radius: int | None = None
    rate_law_family: Literal[
        "NONE", "COMMON_MODULAR", "DIRECT_BINDING", "CONVENIENCE", "MASS_ACTION"
    ] = "NONE"
    is_exchange: bool = False
    is_heterologous: bool = False


class BioAssumptionRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    value_jcs: str
    source_tier: Literal["USER_LOCKED", "SEALED_PACK_EXP", "SEALED_PACK_ML_UQ", "LLM_INFERRED"]
    uncertainty_interval: tuple[float, float] | None = None
    pack_blake3: str | None = None


ChassisProfile = Literal[
    "ecoli_iML1515",
    "yeast_Yeast9",
    "bsub_iYO844",
    "cglu_iCW773",
    "pput_iJN1463",
    "cell_free_ecoli",
]

ALLOWLISTED_CHASSIS_PROFILES: tuple[str, ...] = (
    "ecoli_iML1515",
    "yeast_Yeast9",
    "bsub_iYO844",
    "cglu_iCW773",
    "pput_iJN1463",
    "cell_free_ecoli",
)


class FrozenBioSymbolTable(BaseModel):
    """Pass 1 Output: Immutable biochemical symbol table."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal["biofax.bioir.v1"] = "biofax.bioir.v1"
    chassis_profile: ChassisProfile
    compartment_env: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {"c": {"pH": 7.5, "I_M": 0.25, "pMg": 3.0, "T_K": 310.15}}
    )
    species: list[MetaboliteSpecies]
    reactions: list[ReactionEntry]
    conservation_pools: list[list[tuple[str, RationalCoeff]]] = Field(default_factory=list)
    proteome_budget_g_gdw: float | None = None
    osmotic_ceiling_M: float | None = None
    cofactor_ratio_bounds: list[tuple[str, str, float, float]] = Field(default_factory=list)
    assumptions_ledger: list[BioAssumptionRecord] = Field(default_factory=list)


class BioModelBodyDraft(BaseModel):
    """Pass 2 Output: Expressions and obligations bound to FrozenBioSymbolTable."""

    model_config = ConfigDict(frozen=True)

    target_archetypes: list[str]
    let_bindings: dict[str, str] = Field(default_factory=dict)
    dynamics_or_residuals: dict[str, str] = Field(default_factory=dict)
    observables: dict[str, str] = Field(default_factory=dict)
    obligations: list[dict[str, str]] = Field(default_factory=list)


class BioIR(BaseModel):
    """Complete compiled BioIR v1 bundle."""

    model_config = ConfigDict(frozen=True)

    symbol_table: FrozenBioSymbolTable
    body: BioModelBodyDraft
    bioir_seal: str | None = None
