"""Sealed ProblemMap tracker recording open, certified, refuted, and proven-limit regions."""

from __future__ import annotations

from biofax_agent.schemas.problem_map import ProblemMap, ProblemMapEntry
from biofax_agent.storage.sealing import SealTag
from biofax_agent.storage.state_db import StateDB


class ProblemMapTracker:
    def __init__(self, db: StateDB, run_id: str, chassis_profile: str) -> None:
        self.db = db
        self.run_id = run_id
        self.chassis_profile = chassis_profile
        self._entries: dict[str, ProblemMapEntry] = {}

    def record_region(self, entry: ProblemMapEntry) -> str:
        self._entries[entry.region_id] = entry
        pm = self.snapshot()
        return self.db.set_metadata("problem_map", pm, tag=SealTag.PROBLEM_MAP)

    def snapshot(self) -> ProblemMap:
        return ProblemMap(
            run_id=self.run_id,
            chassis_profile=self.chassis_profile,
            entries=[self._entries[k] for k in sorted(self._entries.keys())],
        )
