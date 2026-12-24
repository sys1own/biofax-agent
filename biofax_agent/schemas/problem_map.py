"""Layer 0 schemas for ProblemMap, SystemModelIR, and Data Packs."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ProblemMapEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    region_id: str
    status: str  # "OPEN" | "CERTIFIED_FEASIBLE" | "REFUTED" | "PROVEN_LIMIT"
    archetype: str
    certificate_seal: str | None = None
    summary: str = ""


class ProblemMap(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    chassis_profile: str
    entries: list[ProblemMapEntry] = Field(default_factory=list)


class SystemPort(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    compartment: str
    inchikey: str | None = None
    mnx_id: str | None = None


class SystemModuleIR(BaseModel):
    model_config = ConfigDict(frozen=True)

    module_id: str
    role: str  # "CHASSIS_GEM" | "HETEROLOGOUS_PATHWAY" | "COFACTOR_REGEN"
    inputs: list[SystemPort] = Field(default_factory=list)
    outputs: list[SystemPort] = Field(default_factory=list)
    reaction_ids: list[str] = Field(default_factory=list)


class SystemModelIR(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: str = "biofax.system_ir.v1"
    chassis_profile: str
    modules: list[SystemModuleIR] = Field(default_factory=list)
    wiring_edges: list[tuple[str, str, str]] = Field(default_factory=list)  # (src_mod, dst_mod, species_sym)
    scc_tear_points: list[str] = Field(default_factory=list)


class DataPackEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    pack_id: str
    version: str
    rel_path: str
    blake3: str
    kind: str  # "CHASSIS_GEM" | "THERMO_COV" | "METABOLITE_INDEX" | "SUPPLY_ENVELOPE" | "RETRORULES"


class DataPacksLock(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: str = "biofax.data_packs_lock.v1"
    packs: list[DataPackEntry]
    aggregate_blake3: str
