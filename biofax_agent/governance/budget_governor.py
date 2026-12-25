"""Role-aware BudgetGovernor with protected 12.5% final certification reserve and hash-chained billing."""

from __future__ import annotations

from typing import Any

from biofax_agent.storage.state_db import StateDB


class BudgetGovernor:
    """Enforces hard USD cap with a protected 12.5% final certification tranche."""

    def __init__(self, db: StateDB, cap_usd: float = 10.0, reserve_fraction: float = 0.125) -> None:
        self.db = db
        self.cap_usd = cap_usd
        self.reserve_usd = cap_usd * reserve_fraction
        self.spent_usd = 0.0

    @property
    def search_cap_usd(self) -> float:
        return self.cap_usd - self.reserve_usd

    @property
    def remaining_total_usd(self) -> float:
        return max(0.0, self.cap_usd - self.spent_usd)

    def can_spend(self, amount_usd: float, role: str = "SEARCH") -> bool:
        """Reserve check: SEARCH roles cannot dip into the 12.5% CERTIFY reserve."""
        if role == "CERTIFY":
            return (self.spent_usd + amount_usd) <= self.cap_usd + 1e-9
        return (self.spent_usd + amount_usd) <= self.search_cap_usd + 1e-9

    def charge(self, amount_usd: float, role: str, tier: str, cycle: int) -> bool:
        if not self.can_spend(amount_usd, role=role):
            return False
        self.spent_usd += amount_usd
        self.db.append_billing(
            {
                "cycle": cycle,
                "role": role,
                "tier": tier,
                "amount_usd": round(amount_usd, 6),
                "spent_usd": round(self.spent_usd, 6),
            }
        )
        return True

    def reserve(self, worst_case_usd: float, role: str = "SEARCH") -> bool:
        """Pre-flight reservation: True only if the worst-case cost of a metered call fits under the cap."""
        return self.can_spend(max(0.0, worst_case_usd), role=role)

    def settle(
        self,
        actual_usd: float,
        role: str,
        tier: str,
        cycle: int,
        usage: dict[str, Any] | None = None,
    ) -> float:
        """Record the *actual* provider-reported cost of a completed call on the hash-chained ledger.

        Real spend is never dropped: a settled call is always recorded (the preceding `reserve` is what
        enforces the hard cap). Returns the cumulative settled USD.
        """
        amount = max(0.0, float(actual_usd))
        self.spent_usd += amount
        payload: dict[str, Any] = {
            "cycle": cycle,
            "role": role,
            "tier": tier,
            "amount_usd": round(amount, 8),
            "spent_usd": round(self.spent_usd, 8),
            "settled": True,
        }
        if usage:
            payload["usage"] = usage
        self.db.append_billing(payload)
        return self.spent_usd
