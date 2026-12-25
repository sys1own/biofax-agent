"""Layer 0 frozen Pydantic v2 contracts for the optional hybrid coupled-modeling mode (`hybrid_mode`, default off).

A *hybrid* run couples the certified metabolic model to a small, verified process-engineering system: port bridges
(exact rational Q^7 unit algebra) carry metabolic outputs into engineering variables, a closed-form equation set (a
safe JSON AST, never executable code) sizes or evaluates the hardware, and a consistency gate decides whether any
coupled operating point exists. Every artifact is BLAKE3-sealed under the disjoint tag block 0x40-0x45 (plus 0x49 for the root-enclosure receipt).
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from biofax_agent.storage.sealing import SealTag, seal_jcs

HYBRID_CONTRACT_SCHEMA = "biofax.hybrid_contract.v1"
HYBRID_IR_SCHEMA = "biofax.hybrid_system_ir.v1"


class HybridDomain(str, Enum):
    """The only five process-engineering domains a hybrid run may couple to (hard allow-list)."""

    ELECTROCHEMICAL_CELL = "ELECTROCHEMICAL_CELL"
    BIOREACTOR_TRANSPORT = "BIOREACTOR_TRANSPORT"
    PHOTOREACTOR_OPTICS = "PHOTOREACTOR_OPTICS"
    MICROFLUIDIC_SENSOR = "MICROFLUIDIC_SENSOR"
    CONTINUOUS_FLOW_REACTOR = "CONTINUOUS_FLOW_REACTOR"


ALLOWLISTED_HYBRID_DOMAINS: tuple[HybridDomain, ...] = (
    HybridDomain.ELECTROCHEMICAL_CELL,
    HybridDomain.BIOREACTOR_TRANSPORT,
    HybridDomain.PHOTOREACTOR_OPTICS,
    HybridDomain.MICROFLUIDIC_SENSOR,
    HybridDomain.CONTINUOUS_FLOW_REACTOR,
)


class CouplingMode(str, Enum):
    DOWNSTREAM_SIZING = "DOWNSTREAM_SIZING"  # feed-forward: metabolic outputs size the hardware
    BIDIRECTIONAL_FEEDBACK = "BIDIRECTIONAL_FEEDBACK"  # closed loop: a cyclic algebraic block is solved by SCC tearing


class InfeasibilityOrigin(str, Enum):
    MODEL_INFEASIBLE = "MODEL_INFEASIBLE"
    PROCESS_INFEASIBLE = "PROCESS_INFEASIBLE"
    COUPLED_INTERFACE_INFEASIBLE = "COUPLED_INTERFACE_INFEASIBLE"


class PortBridgeSpec(BaseModel):
    """One metabolic port -> engineering variable bridge: target = source * prod(multipliers) + offset (units checked in Q^7)."""

    model_config = ConfigDict(frozen=True)

    bridge_id: str
    source_model_port: str
    source_unit: str
    target_engineering_var: str
    target_unit: str
    conversion_factors: tuple[tuple[str, float, str], ...] = ()  # (name, multiplier, si_unit)
    offset: float = 0.0
    proof_status: Literal["UNVERIFIED", "VERIFIED_Q7"] = "UNVERIFIED"


class HybridVarSpec(BaseModel):
    """A hardware design variable (box-bounded) or an empirical engineering prior (needs explicit sign-off)."""

    model_config = ConfigDict(frozen=True)

    name: str
    unit: str
    lo: float
    hi: float
    default_value: float
    is_empirical_prior: bool = False
    prior_source_tier: str = "USER_LOCKED"
    description: str = ""


class HybridEquationSpec(BaseModel):
    """`target_var = expr` (EXPLICIT) or `0 = expr` solved for `target_var` (RESIDUAL); `expr_ast` is a safe JSON AST."""

    model_config = ConfigDict(frozen=True)

    eq_id: str
    target_var: str
    target_unit: str
    expr_ast: dict[str, Any]
    form: Literal["EXPLICIT", "RESIDUAL"] = "EXPLICIT"
    domain_equation_label: str = ""


class HybridObjectiveSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    objective_id: str
    metric_var: str
    direction: Literal["MINIMIZE", "MAXIMIZE"]
    unit: str


class HybridConstraintSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    constraint_id: str
    metric_var: str
    comparator: Literal["<=", ">="]
    threshold: float
    unit: str
    origin: Literal["MODEL", "PROCESS", "INTERFACE"] = "PROCESS"


class HybridCouplingContract(BaseModel):
    """The user-visible, sealed (0x40) coupling contract written to `model/hybrid_contract.json`."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = HYBRID_CONTRACT_SCHEMA
    domain: HybridDomain
    coupling_mode: CouplingMode
    port_bridges: tuple[PortBridgeSpec, ...] = ()
    equations: tuple[HybridEquationSpec, ...] = ()
    hardware_vars: tuple[HybridVarSpec, ...] = ()
    empirical_priors: tuple[HybridVarSpec, ...] = ()
    objectives: tuple[HybridObjectiveSpec, ...] = ()
    constraints: tuple[HybridConstraintSpec, ...] = ()
    contract_seal: str | None = None

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.HYBRID_CONTRACT, self.model_dump(mode="json", exclude={"contract_seal"}))

    def sealed(self) -> HybridCouplingContract:
        return self.model_copy(update={"contract_seal": self.compute_seal()})


class HybridSccBlock(BaseModel):
    model_config = ConfigDict(frozen=True)

    block_id: str
    kahn_layer: int
    nodes: tuple[str, ...]
    is_cyclic_scc: bool = False
    tear_edges: tuple[tuple[str, str], ...] = ()
    solver_strategy: Literal["SEQUENTIAL_EVAL", "DEUFLHARD_NEWTON_ANDERSON"] = "SEQUENTIAL_EVAL"


class HybridSystemIR(BaseModel):
    """The wired, Tarjan-condensed engineering system (sealed 0x41) written to `model/hybrid_ir.json`."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = HYBRID_IR_SCHEMA
    bioir_seal: str | None = None
    contract_seal: str | None = None
    domain: HybridDomain
    coupling_mode: CouplingMode
    port_bridges: tuple[PortBridgeSpec, ...] = ()
    equations: tuple[HybridEquationSpec, ...] = ()
    hardware_vars: tuple[HybridVarSpec, ...] = ()
    empirical_priors: tuple[HybridVarSpec, ...] = ()
    objectives: tuple[HybridObjectiveSpec, ...] = ()
    constraints: tuple[HybridConstraintSpec, ...] = ()
    scc_blocks: tuple[HybridSccBlock, ...] = ()
    tear_variables: tuple[str, ...] = ()
    hybrid_ir_seal: str | None = None

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.HYBRID_SYSTEM_IR, self.model_dump(mode="json", exclude={"hybrid_ir_seal"}))

    def sealed(self) -> HybridSystemIR:
        return self.model_copy(update={"hybrid_ir_seal": self.compute_seal()})

    @property
    def n_cyclic_sccs(self) -> int:
        return sum(1 for b in self.scc_blocks if b.is_cyclic_scc)


class HybridInfeasibilityCertificate(BaseModel):
    """Sealed (0x44) proof that no coupled operating point exists, attributed to the metabolic model, the hardware, or the interface."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["HybridInfeasibilityCertificate"] = "HybridInfeasibilityCertificate"
    origin: InfeasibilityOrigin
    method: Literal["Z3_QF_NRA_MUS", "INTERVAL_BND", "FARKAS_EXACT_Q"] = "Z3_QF_NRA_MUS"
    mus_labels: list[str] = Field(default_factory=list)
    mus_expressions: list[str] = Field(default_factory=list)
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.HYBRID_CERT_INTERFACE, self)


class HybridParityReceipt(BaseModel):
    """Sealed (0x42) 32-point Rust-vs-Python differential parity of the coupled solve."""

    model_config = ConfigDict(frozen=True)

    domain: HybridDomain
    coupling_mode: CouplingMode
    n_points: int
    status_match: bool
    max_rel_err: float
    max_abs_err: float
    tolerance: float
    passed: bool
    runtime_version: str = ""
    seal_hex: str = ""

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.HYBRID_PARITY_RECEIPT, self.model_dump(mode="json", exclude={"seal_hex"}))

    def sealed(self) -> HybridParityReceipt:
        return self.model_copy(update={"seal_hex": self.compute_seal()})


class HybridRootEnclosureReceipt(BaseModel):
    """Sealed (0x49) outward-rounded interval Krawczyk root enclosure of the cyclic SCC blocks (Level 3b of the hybrid gate).

    `UNIQUE_ROOT` is the only status that lets a coupled run proceed: every enclosed operating point had exactly one root in the
    declared state box, no box was left undecided, and the Python mirror and the Rust runtime agreed. The sampled points are the
    nominal point plus the deterministic hardware points (a point-sampled statement, not a proof over every hardware value).
    """

    model_config = ConfigDict(frozen=True)

    domain: HybridDomain
    coupling_mode: CouplingMode
    status: Literal["UNIQUE_ROOT", "MULTISTABLE", "UNRESOLVED", "MISMATCH"]
    n_points: int
    n_points_unsolved: int = 0
    n_cyclic_blocks: int
    max_roots: int
    unresolved_boxes: int
    stability: Literal["CertifiedStable", "CertifiedUnstable", "Unknown"]
    max_boxes: int
    state_box_factor: float
    python_rust_agree: bool
    runtime_version: str = ""
    detail: str = ""
    nominal: list[dict[str, Any]] = Field(default_factory=list)
    per_point: list[dict[str, Any]] = Field(default_factory=list)
    seal_hex: str = ""

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.HYBRID_ROOT_ENCLOSURE, self.model_dump(mode="json", exclude={"seal_hex"}))

    def sealed(self) -> HybridRootEnclosureReceipt:
        return self.model_copy(update={"seal_hex": self.compute_seal()})
