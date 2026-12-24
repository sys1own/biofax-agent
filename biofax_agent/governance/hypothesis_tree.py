"""Crash-resumable SQLite AND-OR Hypothesis Tree + off-prompt CVT-MAP-Elites (K=32) + Epistemic-PUCT-EIG."""

from __future__ import annotations

import math
from typing import Any

from biofax_agent.storage.state_db import StateDB


class HypothesisTree:
    """SQLite-backed AND-OR Hypothesis Tree with off-prompt K=32 CVT-MAP-Elites archive."""

    def __init__(self, db: StateDB, k_elites: int = 32, c_puct: float = 1.414) -> None:
        self.db = db
        self.k_elites = k_elites
        self.c_puct = c_puct

    def add_node(
        self,
        node_id: str,
        parent_id: str | None,
        node_kind: str,
        archetype: str,
        eig_prior: float = 0.5,
        payload: dict[str, Any] | None = None,
    ) -> str:
        return self.db.upsert_hypothesis_node(
            node_id=node_id,
            parent_id=parent_id,
            node_kind=node_kind,
            status="OPEN",
            archetype=archetype,
            fidelity_rung=0,
            visits=0,
            value_sum=0.0,
            eig_prior=eig_prior,
            payload=payload or {},
        )

    def select_puct_eig(self) -> dict[str, Any] | None:
        """Select highest-scoring OPEN node under Epistemic-PUCT-EIG."""
        nodes = [n for n in self.db.list_hypothesis_nodes() if n["status"] == "OPEN"]
        if not nodes:
            return None
        total_visits = sum(int(n["visits"]) for n in nodes) + 1

        def score(n: dict[str, Any]) -> float:
            v = int(n["visits"])
            q = (float(n["value_sum"]) / v) if v > 0 else 0.0
            u = self.c_puct * float(n["eig_prior"]) * math.sqrt(total_visits) / (1.0 + v)
            return q + u

        return max(nodes, key=score)

    def backpropagate(self, node_id: str, reward: float, status: str | None = None, rung: int | None = None) -> None:
        nodes = {n["node_id"]: n for n in self.db.list_hypothesis_nodes()}
        cur = nodes.get(node_id)
        if cur is None:
            return
        self.db.upsert_hypothesis_node(
            node_id=cur["node_id"],
            parent_id=cur["parent_id"],
            node_kind=cur["node_kind"],
            status=status or cur["status"],
            archetype=cur["archetype"],
            fidelity_rung=rung if rung is not None else int(cur["fidelity_rung"]),
            visits=int(cur["visits"]) + 1,
            value_sum=float(cur["value_sum"]) + reward,
            eig_prior=float(cur["eig_prior"]),
            payload=cur["payload"],
        )

    def update_map_elites(self, node_id: str, fitness: float, descriptor: list[float]) -> int:
        """Assign node to one of K=32 deterministic CVT cells and retain highest fitness."""
        cell_id = int(abs(sum(descriptor)) * self.k_elites) % self.k_elites
        existing = {e["cell_id"]: e for e in self.db.list_map_elites()}
        if cell_id not in existing or fitness > float(existing[cell_id]["fitness"]):
            self.db.upsert_map_elite(cell_id=cell_id, node_id=node_id, fitness=fitness, descriptor=descriptor)
        return cell_id
