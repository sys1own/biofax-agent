"""Role-aware BudgetGovernor with protected 12.5% certification reserve, atomic call holds and hash-chained billing.

Every outbound metered call is preceded by a persisted ``HOLD`` row in the SQLite hash chain carrying the call's
worst-case USD cost. The hold is closed by a ``RELEASE`` row once the call(s) are settled (or failed before dispatch).
A hold that is still open when a new governor opens the same ledger (crash / ``kill -9`` mid-flight) is reconciled
conservatively: its worst-case amount is booked as settled spend (``HOLD_RECONCILED_WORST_CASE``), so provider-side
charges for an interrupted call can never be missing from the ledger.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from biofax_agent.storage.state_db import StateDB

KIND_HOLD = "HOLD"
KIND_RELEASE = "RELEASE"
KIND_RECONCILED = "HOLD_RECONCILED_WORST_CASE"


def open_holds(db: StateDB) -> dict[str, dict[str, Any]]:
    """Holds that have no RELEASE row yet (hold_id -> payload)."""
    holds: dict[str, dict[str, Any]] = {}
    for r in db._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq ASC").fetchall():  # noqa: SLF001
        p = json.loads(r["payload_jcs"])
        kind = p.get("kind")
        if kind == KIND_HOLD:
            holds[p["hold_id"]] = p
        elif kind in (KIND_RELEASE, KIND_RECONCILED):
            holds.pop(p.get("hold_id", ""), None)
    return holds


def reconcile_orphaned_holds(db: StateDB) -> float:
    """Book every still-open hold at its worst-case amount (idempotent). Returns the USD reconciled."""
    total = 0.0
    for hold_id, p in open_holds(db).items():
        amount = round(float(p.get("amount_usd", 0.0)), 8)
        db.append_billing(
            {
                "kind": KIND_RECONCILED,
                "hold_id": hold_id,
                "cycle": p.get("cycle", 0),
                "role": p.get("role", "SEARCH"),
                "tier": p.get("tier", "unknown"),
                "amount_usd": amount,
                "settled": True,
                "note": "interrupted before settlement; worst-case booked",
            }
        )
        total += amount
    return round(total, 8)


def worst_case_reconciled_usd(db: StateDB) -> float:
    """USD of this ledger that was booked at a hold's worst-case amount after a crash (`HOLD_RECONCILED_WORST_CASE` rows)."""
    total = 0.0
    for r in db._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq ASC").fetchall():  # noqa: SLF001
        p = json.loads(r["payload_jcs"])
        if p.get("kind") == KIND_RECONCILED:
            total += float(p.get("amount_usd", 0.0))
    return round(total, 8)


def worst_case_spend_note(db_path: str | Path) -> dict[str, Any]:
    """Disclosure fields for a run that failed or was interrupted: empty unless the ledger holds a crash-recovery worst-case booking."""
    p = Path(db_path)
    if not p.exists():
        return {}
    try:
        with StateDB(p) as db:
            usd = worst_case_reconciled_usd(db)
    except Exception:  # noqa: BLE001 - an unreadable ledger is reported by the audit, never by this disclosure
        return {}
    if usd <= 0:
        return {}
    return {
        "worst_case_reconciled_usd": usd,
        "spend_note": (
            f"The settled total includes ${usd:.4f} booked at the worst-case hold amount after a crash or restart: the interrupted "
            "provider call could not be settled exactly, so a conservative upper bound was recorded instead of a smaller guess. "
            "Actual provider charges are at most this amount."
        ),
    }


def reconcile_workspace_holds(db_path: str | Path) -> float:
    """Reconcile orphaned holds of a workspace's ledger (used after an interrupted run). No-op if there is no ledger."""
    p = Path(db_path)
    if not p.exists():
        return 0.0
    with StateDB(p) as db:
        return reconcile_orphaned_holds(db)


class BudgetGovernor:
    """Enforces hard USD cap with a protected 12.5% final certification tranche."""

    def __init__(self, db: StateDB, cap_usd: float = 10.0, reserve_fraction: float = 0.125) -> None:
        self.db = db
        self.cap_usd = cap_usd
        self.reserve_usd = cap_usd * reserve_fraction
        reconcile_orphaned_holds(db)
        self.spent_usd = db.billing_total_usd()
        self._held: dict[str, float] = {}
        self._on_change: Callable[[BudgetGovernor], None] | None = None

    def set_on_change(self, cb: Callable[[BudgetGovernor], None] | None) -> None:
        """Register a callback fired after every hold / settle / release / charge (spend and reservations are live, not end-of-stage).

        The callback is observational: an exception inside it can never affect the ledger or the cap, so it is swallowed.
        """
        self._on_change = cb

    def _notify(self) -> None:
        cb = self._on_change
        if cb is None:
            return
        try:
            cb(self)
        except Exception:  # noqa: BLE001  (telemetry must never break billing)
            pass

    @property
    def search_cap_usd(self) -> float:
        return self.cap_usd - self.reserve_usd

    @property
    def remaining_total_usd(self) -> float:
        return max(0.0, self.cap_usd - self.spent_usd - self.held_usd)

    @property
    def held_usd(self) -> float:
        return sum(self._held.values())

    def can_spend(self, amount_usd: float, role: str = "SEARCH") -> bool:
        """Reserve check: SEARCH roles cannot dip into the 12.5% CERTIFY reserve; open holds count as committed."""
        committed = self.spent_usd + self.held_usd
        if role == "CERTIFY":
            return (committed + amount_usd) <= self.cap_usd + 1e-9
        return (committed + amount_usd) <= self.search_cap_usd + 1e-9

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
        self._notify()
        return True

    def reserve(self, worst_case_usd: float, role: str = "SEARCH") -> bool:
        """Non-persistent check that a worst-case cost fits under the cap (compat); prefer `hold`."""
        return self.can_spend(max(0.0, worst_case_usd), role=role)

    # ------------------------------------------------------------------------------------- holds
    def hold(self, worst_case_usd: float, role: str, tier: str, cycle: int, label: str = "call") -> str | None:
        """Atomically reserve a worst-case amount and persist a pending HOLD row BEFORE any outbound dispatch.

        Returns the hold id, or None when the amount does not fit under the cap (nothing is written then).
        """
        amount = max(0.0, float(worst_case_usd))
        if not self.can_spend(amount, role=role):
            return None
        hold_id = uuid.uuid4().hex[:16]
        self.db.append_billing(
            {
                "kind": KIND_HOLD,
                "hold_id": hold_id,
                "cycle": cycle,
                "role": role,
                "tier": tier,
                "label": label,
                "amount_usd": round(amount, 8),
                "settled": False,
            }
        )
        self._held[hold_id] = amount
        self._notify()
        return hold_id

    def release(self, hold_id: str | None, reason: str = "settled") -> None:
        """Close a hold (after its calls were settled, or because dispatch never happened)."""
        if hold_id is None or hold_id not in self._held:
            return
        self._held.pop(hold_id)
        self.db.append_billing({"kind": KIND_RELEASE, "hold_id": hold_id, "reason": reason, "settled": False, "amount_usd": 0.0})
        self._notify()

    def settle(
        self,
        actual_usd: float,
        role: str,
        tier: str,
        cycle: int,
        usage: dict[str, Any] | None = None,
        hold_id: str | None = None,
        finish_reason: str | None = None,
    ) -> float:
        """Record the *actual* provider-reported cost of a completed call on the hash-chained ledger.

        Real spend is never dropped: a settled call is always recorded (the preceding hold/reserve is what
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
        if hold_id:
            payload["hold_id"] = hold_id
        if finish_reason:
            payload["finish_reason"] = finish_reason
        if usage:
            payload["usage"] = usage
        self.db.append_billing(payload)
        self._notify()
        return self.spent_usd
