"""Layer 0 frozen Pydantic v2 contracts for `biofax.sim_archive.v1` (verified multi-function simulator archive)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from biofax_agent.storage.sealing import SealTag, seal_jcs

SIM_ARCHIVE_SCHEMA = "biofax.sim_archive.v1"
SIM_MODEL_SCHEMA = "biofax.sim_model.v1"
ARCHIVE_DIRNAME = "sim_archive"
MANIFEST_FILENAME = "SIM_ARCHIVE_MANIFEST.json"

# Verdicts whose runs may be archived as a simulator. Only verdicts that also left a sealed `model/bioir.json`
# can pass admission; `FRONTIER_EXHAUSTED_CERTIFIED` and the aliases are admitted if (and only if) they ship one.
CERTIFIED_SIM_VERDICTS: frozenset[str] = frozenset(
    {"CERTIFIED_FEASIBLE", "GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED", "FRONTIER_EXHAUSTED_CERTIFIED"}
)

TargetLang = Literal["python", "rust", "cpp20"]
TARGET_LANGS: tuple[str, ...] = ("python", "rust", "cpp20")

TargetStatus = Literal[
    "READY", "NOT_BUILT", "COMPILING", "FAILED", "TIMEOUT", "UNSUPPORTED_TOOLCHAIN", "UNSUPPORTED_ARCHETYPE", "INTERRUPTED"
]
JobStatus = Literal[
    "QUEUED", "COMPILING", "PARITY_CHECKING", "READY", "FAILED", "TIMEOUT", "UNSUPPORTED_TOOLCHAIN", "INTERRUPTED"
]
DomainStatus = Literal["IN_CERTIFIED_DOMAIN", "OUT_OF_CERTIFIED_DOMAIN"]
# How `mu_min` is modelled: a growth-associated ATP demand (GAM) proxy on the chassis pack, or not at all (pathway-only chassis).
GrowthModel = Literal["gam_atp_proxy", "none"]

SIM_FUNCTIONS: tuple[str, ...] = (
    "probe", "sweep_1d", "sweep_2d", "sensitivity", "bound_scan", "trajectory", "pareto_query",
)
ABI_FUNCTIONS: tuple[str, ...] = ("info", *SIM_FUNCTIONS, "batch")


class SimFunctionSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    enabled: bool
    reason: str = ""  # why a function is disabled (shown as the UI tooltip)
    args: dict[str, str] = Field(default_factory=dict)  # arg name -> short description


class CertifiedDomainBox(BaseModel):
    """The region the sealed INIT_LOCK certifies: queries outside it are answered but flagged OUT_OF_CERTIFIED_DOMAIN."""

    model_config = ConfigDict(frozen=True)

    uptake_max: float
    mu_min: float
    mu_upper: float = 10.0
    feedstock: str
    product: str
    init_lock_seal: str
    growth_model: GrowthModel = "gam_atp_proxy"
    mu_min_binding: bool = True  # False when the chassis pack has no growth-associated ATP demand: mu_min is informational only
    note: str = (
        "0 <= glucose_uptake <= INIT_LOCK.uptake_max, mu_min >= INIT_LOCK.mu_min, and no reaction bound widened beyond "
        "the sealed model's own bounds."
    )


class DomainCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    in_certified_domain: bool
    status_tag: DomainStatus
    violations: list[str] = Field(default_factory=list)


class SimParityReceipt(BaseModel):
    """32-point (+ sweep + bound-scan) differential parity result for one emitted target, sealed under 0x32."""

    model_config = ConfigDict(frozen=True)

    target_lang: str
    n_probe_points: int
    n_in_domain: int
    n_out_of_domain: int
    n_sweep_points: int
    n_bound_scan_cells: int
    max_abs_err: float
    trajectory_max_abs_err: float = 0.0  # ODE_PDE: MPRK22(1.0) final pools / rho_conv vs the oracle (tolerance 1e-6)
    ecm_max_abs_err: float = 0.0  # CONVEX_ECM_ALLOCATION: enzyme mass / osmotic / driving-force vs the oracle
    n_trajectory: int = 0
    n_ecm: int = 0
    mdf_max_abs_err: float = 0.0  # informational only (LP vertices may differ across solvers); never gates parity
    status_match: int
    status_total: int
    domain_match: int
    domain_total: int
    non_finite_count: int
    tolerance: float
    passed: bool
    functions_checked: list[str] = Field(default_factory=list)
    oracle: str = "sim_core/HiGHS"
    seal_hex: str = ""

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.SIM_PARITY_RECEIPT, self.model_dump(mode="json", exclude={"seal_hex"}))

    def sealed(self) -> SimParityReceipt:
        return self.model_copy(update={"seal_hex": self.compute_seal()})


class SimTargetBuildState(BaseModel):
    model_config = ConfigDict(frozen=True)

    target_lang: str
    status: TargetStatus = "NOT_BUILT"
    detail: str = ""
    zip_name: str | None = None
    zip_seal: str | None = None  # BLAKE3 0x34 over the exact zip bytes
    zip_bytes: int | None = None
    content_digest: str | None = None  # digest of the emitted sources (cache key)
    build_seconds: float | None = None
    toolchain: str | None = None
    parity: SimParityReceipt | None = None
    updated_at: float = 0.0
    cache_key: str | None = None  # model_spec_seal | toolchain version | emitter version: a READY target with the same key is a cache hit


class SimArchiveManifest(BaseModel):
    """SIM_ARCHIVE_MANIFEST.json: binds the archive to the sealed BioIR / INIT_LOCK / dossier / data packs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["biofax.sim_archive.v1"] = SIM_ARCHIVE_SCHEMA
    project_id: str
    run_id: str
    verdict: str
    certification_scope: str = ""
    scope_qualifier: str = ""  # human-readable, chassis-specific qualification of certification_scope (never "host-GEM certified" by default)
    growth_model: GrowthModel = "gam_atp_proxy"
    chassis_profile: str
    bioir_seal: str
    system_ir_seal: str | None = None
    init_lock_seal: str
    dossier_seal: str
    data_packs_lock_seal: str
    run_manifest_seal: str
    assumptions_ledger_digest: str
    model_spec_seal: str  # 0x31 over sim_archive/model_spec.json
    active_archetypes: list[str]
    domain_box: CertifiedDomainBox
    functions: list[SimFunctionSpec]
    artifacts: dict[str, str] = Field(default_factory=dict)  # relative path -> hex BLAKE3 0x31
    targets: dict[str, SimTargetBuildState] = Field(default_factory=dict)
    tier1_seconds: float | None = None
    created_at: float = 0.0
    manifest_seal: str = ""

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.SIM_ARCHIVE_MANIFEST, self.model_dump(mode="json", exclude={"manifest_seal"}))

    def sealed(self) -> SimArchiveManifest:
        return self.model_copy(update={"manifest_seal": self.compute_seal()})

    def enabled_functions(self) -> list[str]:
        return [f.name for f in self.functions if f.enabled]


class SimCompileJobRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_id: str
    project_id: str
    run_id: str
    target_lang: str
    content_digest: str
    status: JobStatus
    payload: dict[str, Any] = Field(default_factory=dict)
    seal_hex: str = ""
    started_at: float = 0.0
    updated_at: float = 0.0
