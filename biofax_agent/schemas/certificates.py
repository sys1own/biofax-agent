"""Canonical 6 RefutationCertificate schemas with BLAKE3 sealing tags 0x20-0x23."""

from __future__ import annotations

from typing import Literal, Union

from pydantic import BaseModel, ConfigDict, Field

from biofax_agent.storage.sealing import SealTag, seal_jcs


class FarkasCertificate(BaseModel):
    """Tag 0x20: Exact rational Farkas infeasibility ray y^T A >= 0, y^T b < 0."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["FarkasCertificate"] = "FarkasCertificate"
    dual_ray: dict[str, tuple[int, int]]  # constraint_id -> exact (num, den)
    rhs_dot_product: tuple[int, int]      # strictly negative (num, den)
    support_constraints: list[str]
    sparsified: bool = False
    verified_exact_q: bool = True
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.CERT_FARKAS, self)


class MilpIisCertificate(BaseModel):
    """Tag 0x21: Exact MILP Irreducible Infeasible Subsystem + optional VIPR proof."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["MilpIisCertificate"] = "MilpIisCertificate"
    iis_constraints: list[str]
    iis_reactions: list[str] = Field(default_factory=list)
    vipr_proof_blake3: str | None = None
    exact_rational_mode: bool = False
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.CERT_VIPR_IIS, self)


class MdfBottleneckShadowCertificate(BaseModel):
    """Tag 0x22: Thermodynamic MDF / Conic ECM bottleneck shadow-price witness."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["MdfBottleneckShadowCertificate"] = "MdfBottleneckShadowCertificate"
    mdf_kj_mol: float
    bottleneck_reactions: list[str]
    shadow_prices: dict[str, float]
    pinned_cofactors: list[str] = Field(default_factory=list)
    proteome_shadow_price: float | None = None
    osmotic_shadow_price: float | None = None
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.CERT_MDF_CONIC, self)


class Z3MusCertificate(BaseModel):
    """Tag 0x23: Z3 Minimal Unsatisfiable Subset for formula/kinetic boundary checks."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["Z3MusCertificate"] = "Z3MusCertificate"
    unsat_core_labels: list[str]
    logic: str = "QF_LIA"
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.CERT_CHEMO_STOICH, self)


class AtomMapFailureWitness(BaseModel):
    """Tag 0x23: RDKit SMARTS / atom-mapping failure witness."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["AtomMapFailureWitness"] = "AtomMapFailureWitness"
    rxn_id: str
    smarts_rule_id: str | None = None
    unmapped_atoms: list[str] = Field(default_factory=list)
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.CERT_CHEMO_STOICH, self)


class StoichiometricImbalanceWitness(BaseModel):
    """Tag 0x23: Exact Q-rational elemental/charge deficit or proton role conflation."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["StoichiometricImbalanceWitness"] = "StoichiometricImbalanceWitness"
    rxn_id: str
    deficits: dict[str, tuple[int, int]]  # element or "charge" -> exact (num, den)
    proton_role_conflation: bool = False
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.CERT_CHEMO_STOICH, self)


RefutationCertificate = Union[
    FarkasCertificate,
    MilpIisCertificate,
    MdfBottleneckShadowCertificate,
    Z3MusCertificate,
    AtomMapFailureWitness,
    StoichiometricImbalanceWitness,
]
