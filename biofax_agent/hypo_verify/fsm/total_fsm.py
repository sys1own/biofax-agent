"""6-absorbing-state Total Verification FSM with Lyapunov budgets (2, 2, 2)."""

from __future__ import annotations

from enum import Enum

from biofax_agent.schemas.exit_codes import BiofaxExitCode


class AbsorbingVerdict(str, Enum):
    CERTIFIED_FEASIBLE = "CERTIFIED_FEASIBLE"
    VERIFIED_FALSIFICATION = "VERIFIED_FALSIFICATION"
    DEFINITIVE_INFEASIBILITY_CERTIFIED = "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    FRONTIER_EXHAUSTED_CERTIFIED = "FRONTIER_EXHAUSTED_CERTIFIED"
    REFUSED_UNSUITABLE = "REFUSED_UNSUITABLE"
    INCONCLUSIVE_UNVERIFIED = "INCONCLUSIVE_UNVERIFIED"


VERDICT_EXIT_CODE: dict[AbsorbingVerdict, BiofaxExitCode] = {
    AbsorbingVerdict.CERTIFIED_FEASIBLE: BiofaxExitCode.CERTIFIED_OK,
    AbsorbingVerdict.FRONTIER_EXHAUSTED_CERTIFIED: BiofaxExitCode.CERTIFIED_OK,
    AbsorbingVerdict.VERIFIED_FALSIFICATION: BiofaxExitCode.VERIFIED_FALSIFICATION,
    AbsorbingVerdict.DEFINITIVE_INFEASIBILITY_CERTIFIED: BiofaxExitCode.VERIFIED_FALSIFICATION,
    AbsorbingVerdict.REFUSED_UNSUITABLE: BiofaxExitCode.PREFLIGHT_REFUSED,
    AbsorbingVerdict.INCONCLUSIVE_UNVERIFIED: BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR,
}


class TotalVerificationFSM:
    """Enforces bounded Lyapunov repair budgets (2, 2, 2) and total termination."""

    def __init__(self, budgets: tuple[int, int, int] = (2, 2, 2)) -> None:
        self.budgets = list(budgets)
        self.verdict: AbsorbingVerdict | None = None

    def consume_repair(self, tier: int) -> bool:
        if self.verdict is not None:
            return False
        if tier < 0 or tier >= len(self.budgets) or self.budgets[tier] <= 0:
            self.verdict = AbsorbingVerdict.INCONCLUSIVE_UNVERIFIED
            return False
        self.budgets[tier] -= 1
        return True

    def finalize(self, verdict: AbsorbingVerdict) -> BiofaxExitCode:
        self.verdict = verdict
        return VERDICT_EXIT_CODE[verdict]
