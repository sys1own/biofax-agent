"""Layer 0 contracts for Layer 3/4 Control & Governance (biofax-2.txt)."""

from __future__ import annotations

from enum import Enum, IntEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ProbeActionType(str, Enum):
    """7 typed probe actions mapped across the 10 frozen archetypes."""

    STOICH_CONSERVATION_PROBE = "STOICH_CONSERVATION_PROBE"
    FBA_SUPPLY_ENVELOPE_PROBE = "FBA_SUPPLY_ENVELOPE_PROBE"
    MDF_THERMO_BOTTLENECK_PROBE = "MDF_THERMO_BOTTLENECK_PROBE"
    LOOPLESS_TIC_EGC_PROBE = "LOOPLESS_TIC_EGC_PROBE"
    CONIC_ECM_PROTEOME_PROBE = "CONIC_ECM_PROTEOME_PROBE"
    KINETIC_STABILITY_ODE_PROBE = "KINETIC_STABILITY_ODE_PROBE"
    CHEMO_SMARTS_RULE_PROBE = "CHEMO_SMARTS_RULE_PROBE"


class FidelityRung(IntEnum):
    """6-rung fidelity ladder (Rung 0 = sub-ms negative-constraint pre-filter .. Rung 5 = full certification)."""

    RUNG_0_PREFILTER = 0
    RUNG_1_STOICH_BALANCE = 1
    RUNG_2_LP_FBA_MDF = 2
    RUNG_3_LOOPLESS_MILP = 3
    RUNG_4_CONIC_ECM_OSMOTIC = 4
    RUNG_5_KINETIC_ODE_FULL_CERT = 5


class MetaControllerMode(str, Enum):
    """6-mode Adaptive Meta-Controller states."""

    EXPLORE = "EXPLORE"
    EXPLOIT = "EXPLOIT"
    REPAIR = "REPAIR"
    DIVERSIFY = "DIVERSIFY"
    CERTIFY = "CERTIFY"
    TERMINATE = "TERMINATE"


class StallTier(str, Enum):
    """3-tier Hierarchical Stall Detector."""

    NONE = "NONE"
    TIER_1_LOCAL_REPAIR_LOOP = "TIER_1_LOCAL_REPAIR_LOOP"
    TIER_2_BASIN_EXHAUSTION = "TIER_2_BASIN_EXHAUSTION"
    TIER_3_GLOBAL_FRONTIER_STALL = "TIER_3_GLOBAL_FRONTIER_STALL"


class RepairSufficientState(BaseModel):
    """5-channel typed Repair-Sufficient State (RSS) compiled from raw solver certificates."""

    model_config = ConfigDict(frozen=True)

    verdict_channel: str
    violated_invariant_channel: str
    witness_support_channel: list[str]
    quantitative_gap_channel: dict[str, float]
    allowed_repair_moves_channel: list[str]


class CycleBrief(BaseModel):
    """Epoch-Pinned Three-Tier Context Compiler output (Block A || Block B || Block C <= 10,600 tokens)."""

    model_config = ConfigDict(frozen=True)

    epoch: int
    cycle: int
    block_a_immutable: str
    block_b_epoch_world_model: str
    block_c_active_rss: str
    tokens_a: int = Field(le=4500)
    tokens_b: int = Field(le=3500)
    tokens_c: int = Field(le=2600)
    total_tokens: int = Field(le=10600)
    prefix_cache_key: str


class ControlStepDecision(BaseModel):
    """Deterministic control decision emitted per CEGIS cycle."""

    model_config = ConfigDict(frozen=True)

    cycle: int
    mode: MetaControllerMode
    stall_tier: StallTier
    selected_node_id: str
    probe_action: ProbeActionType
    target_rung: FidelityRung
    delta_progress: float
    llm_tier: str = "FAST"
    metadata: dict[str, Any] = Field(default_factory=dict)
