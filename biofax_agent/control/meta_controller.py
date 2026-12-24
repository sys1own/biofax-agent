"""Non-gameable Delta P_t progress functional, 6-mode Meta-Controller, and 3-tier Stall Detector."""

from __future__ import annotations

from biofax_agent.schemas.control_contracts import MetaControllerMode, StallTier


class AdaptiveMetaController:
    """Drives 6-mode search transitions from non-gameable verified progress Delta P_t."""

    def __init__(self) -> None:
        self.best_rung_reached: int = 0
        self.verified_regions: int = 0
        self.certified_feasible: int = 0
        self.zero_progress_streak: int = 0
        self.local_repair_streak: int = 0
        self.current_mode: MetaControllerMode = MetaControllerMode.EXPLORE

    def compute_delta_progress(
        self,
        new_rung: int,
        new_certificate_recorded: bool,
        certified_feasible_now: bool,
    ) -> float:
        """Non-gameable Delta P_t: strictly zero unless a new rung, sealed certificate, or feasible proof occurs."""
        delta = 0.0
        if new_rung > self.best_rung_reached:
            delta += 0.25 * (new_rung - self.best_rung_reached)
            self.best_rung_reached = new_rung
        if new_certificate_recorded:
            delta += 0.15
            self.verified_regions += 1
        if certified_feasible_now:
            delta += 1.0
            self.certified_feasible += 1
        return delta

    def detect_stall(self, delta_p: float, same_node_repair: bool) -> StallTier:
        if delta_p > 1e-9:
            self.zero_progress_streak = 0
            self.local_repair_streak = 0
            return StallTier.NONE

        self.zero_progress_streak += 1
        if same_node_repair:
            self.local_repair_streak += 1

        if self.zero_progress_streak >= 6:
            return StallTier.TIER_3_GLOBAL_FRONTIER_STALL
        if self.zero_progress_streak >= 4:
            return StallTier.TIER_2_BASIN_EXHAUSTION
        if self.local_repair_streak >= 2:
            return StallTier.TIER_1_LOCAL_REPAIR_LOOP
        return StallTier.NONE

    def next_mode(
        self,
        stall: StallTier,
        has_open_nodes: bool,
        budget_in_certify_reserve: bool,
        has_feasible_candidate: bool,
    ) -> MetaControllerMode:
        if budget_in_certify_reserve:
            self.current_mode = (
                MetaControllerMode.CERTIFY if has_feasible_candidate else MetaControllerMode.TERMINATE
            )
            return self.current_mode
        if not has_open_nodes or stall == StallTier.TIER_3_GLOBAL_FRONTIER_STALL:
            self.current_mode = (
                MetaControllerMode.CERTIFY if has_feasible_candidate else MetaControllerMode.TERMINATE
            )
            return self.current_mode
        if stall == StallTier.TIER_2_BASIN_EXHAUSTION:
            self.current_mode = MetaControllerMode.DIVERSIFY
            return self.current_mode
        if stall == StallTier.TIER_1_LOCAL_REPAIR_LOOP:
            self.current_mode = MetaControllerMode.EXPLORE
            return self.current_mode
        if has_feasible_candidate:
            self.current_mode = MetaControllerMode.EXPLOIT
            return self.current_mode
        self.current_mode = MetaControllerMode.REPAIR
        return self.current_mode
