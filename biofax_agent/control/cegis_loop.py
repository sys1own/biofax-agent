"""Closed-loop crash-resumable CEGIS controller integrating Layer 3 Governance & Layer 4 Control."""

from __future__ import annotations

from typing import Any, Callable

from biofax_agent.control.context_builder import EpochContextCompiler
from biofax_agent.control.meta_controller import AdaptiveMetaController
from biofax_agent.governance.budget_governor import BudgetGovernor
from biofax_agent.governance.feedback_transducer import transduce_certificate_to_rss
from biofax_agent.governance.hypothesis_tree import HypothesisTree
from biofax_agent.governance.refutation_ledger import RefutationLedger
from biofax_agent.schemas.certificates import RefutationCertificate
from biofax_agent.schemas.control_contracts import (
    ControlStepDecision,
    FidelityRung,
    MetaControllerMode,
    ProbeActionType,
    RepairSufficientState,
)
from biofax_agent.storage.state_db import StateDB


class CEGISController:
    """Deterministic closed-loop verification controller with SQLite WAL crash-resumability."""

    def __init__(
        self,
        db: StateDB,
        init_lock_summary: str,
        cap_usd: float = 10.0,
    ) -> None:
        self.db = db
        self.budget = BudgetGovernor(db, cap_usd=cap_usd)
        self.ledger = RefutationLedger(db)
        self.tree = HypothesisTree(db, k_elites=32)
        self.compiler = EpochContextCompiler(init_lock_summary, refresh_interval_k=4)
        self.meta = AdaptiveMetaController()
        self.history: list[ControlStepDecision] = []

    def run_cycles(
        self,
        max_cycles: int,
        policy_fn: Callable[[int, dict[str, Any], Any], dict[str, Any]],
        oracle_fn: Callable[[dict[str, Any]], dict[str, Any]],
        start_cycle: int = 0,
    ) -> list[ControlStepDecision]:
        active_rss: RepairSufficientState | None = None
        last_node_id: str | None = None
        has_feasible = False

        for cycle in range(start_cycle, start_cycle + max_cycles):
            node = self.tree.select_puct_eig()
            if node is None:
                break

            world_summary = f"nodes={len(self.db.list_hypothesis_nodes())},refutations={len(self.ledger.list_all())}"
            brief = self.compiler.compile(cycle, world_summary, active_rss)

            in_reserve = not self.budget.can_spend(0.05, role="SEARCH")
            role = "CERTIFY" if in_reserve else "SEARCH"
            tier = "REASONING" if self.meta.current_mode in {MetaControllerMode.REPAIR, MetaControllerMode.CERTIFY} else "FAST"
            if not self.budget.charge(0.05, role=role, tier=tier, cycle=cycle):
                break

            proposal = policy_fn(cycle, node, brief)
            sig = proposal.get("signature", f"sig_{cycle}")
            ok_r0, _ = self.ledger.prefilter_rung0(sig)
            if not ok_r0:
                delta_p = self.meta.compute_delta_progress(0, False, False)
                stall = self.meta.detect_stall(delta_p, same_node_repair=(node["node_id"] == last_node_id))
                mode = self.meta.next_mode(stall, True, in_reserve, has_feasible)
                self.tree.backpropagate(node["node_id"], reward=0.0, rung=0)
                dec = ControlStepDecision(
                    cycle=cycle,
                    mode=mode,
                    stall_tier=stall,
                    selected_node_id=node["node_id"],
                    probe_action=ProbeActionType.STOICH_CONSERVATION_PROBE,
                    target_rung=FidelityRung.RUNG_0_PREFILTER,
                    delta_progress=delta_p,
                    llm_tier=tier,
                    metadata={"rung0_rejected": True, "prefix_cache_key": brief.prefix_cache_key},
                )
                self.history.append(dec)
                self.db.save_checkpoint(cycle, mode.value, delta_p, dec.model_dump(mode="json"))
                last_node_id = node["node_id"]
                continue

            verdict = oracle_fn(proposal)
            rung = int(verdict.get("rung", 1))
            cert: RefutationCertificate | None = verdict.get("certificate")
            feasible_now = bool(verdict.get("feasible", False))

            new_cert = False
            if cert is not None:
                self.ledger.record(f"cert_{cycle}", cert, signature=sig)
                active_rss = transduce_certificate_to_rss(cert)
                new_cert = True
                self.tree.backpropagate(node["node_id"], reward=0.1, status=verdict.get("node_status", "OPEN"), rung=rung)
            elif feasible_now:
                has_feasible = True
                active_rss = None
                self.tree.backpropagate(node["node_id"], reward=1.0, status="CERTIFIED", rung=rung)
                self.tree.update_map_elites(
                    node["node_id"],
                    fitness=float(verdict.get("fitness", 1.0)),
                    descriptor=verdict.get("descriptor", [0.5, 0.5]),
                )
            else:
                self.tree.backpropagate(node["node_id"], reward=0.0, rung=rung)

            delta_p = self.meta.compute_delta_progress(rung, new_cert, feasible_now)
            stall = self.meta.detect_stall(delta_p, same_node_repair=(node["node_id"] == last_node_id))
            open_nodes = any(n["status"] == "OPEN" for n in self.db.list_hypothesis_nodes())
            mode = self.meta.next_mode(stall, open_nodes, in_reserve, has_feasible)

            dec = ControlStepDecision(
                cycle=cycle,
                mode=mode,
                stall_tier=stall,
                selected_node_id=node["node_id"],
                probe_action=ProbeActionType(proposal.get("probe_action", ProbeActionType.FBA_SUPPLY_ENVELOPE_PROBE.value)),
                target_rung=FidelityRung(min(max(rung, 0), 5)),
                delta_progress=delta_p,
                llm_tier=tier,
                metadata={"prefix_cache_key": brief.prefix_cache_key, "tokens_total": brief.total_tokens},
            )
            self.history.append(dec)
            self.db.save_checkpoint(cycle, mode.value, delta_p, dec.model_dump(mode="json"))
            last_node_id = node["node_id"]

            if mode == MetaControllerMode.TERMINATE:
                break

        return self.history
