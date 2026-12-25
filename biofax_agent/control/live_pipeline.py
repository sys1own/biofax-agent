"""Live end-to-end CEGIS verification pipeline (Layer 4).

Understand -> Diagnose -> [Propose -> Verify -> Integrate -> Simulate -> Evaluate]xN

* Propose: metered two-stage LLM call (Reasoning prose -> Fast JSON). The LLM only proposes internal
  reactions over the sealed species vocabulary.
* Verify: frozen-core exact rational conservation (Pass 3), range checks, exact TIC/EGC loop tests.
* Integrate: deterministic GEM wiring into a sealed SystemModelIR.
* Simulate: HiGHS flux LP, exact-Q residual, exact Farkas rays, MDF with pinned cofactors, Rust runtime
  32-point differential parity.
* Evaluate: all eight frozen epistemic gates; only then CERTIFIED_FEASIBLE.

No stage ever substitutes a placeholder: provider, budget, native-runtime or verification failures
surface as `PipelineError` (explicit, actionable) or as an honest non-certified verdict.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from biofax_agent.composition.gem_wiring import wire_pathway_to_chassis
from biofax_agent.composition.hybrid_wiring import contract_from_dict
from biofax_agent.consistency.hybrid_gate import HybridGateOutcome, run_hybrid_consistency_gates
from biofax_agent.consistency.level2_ranges import check_level2_ranges
from biofax_agent.consistency.level3_network import check_energy_and_thermo_cycles
from biofax_agent.control.context_builder import EpochContextCompiler
from biofax_agent.control.global_bound import CERTIFIED as GLOBAL_CERTIFIED
from biofax_agent.control.global_bound import INORGANIC_EXCHANGE, attempt_global_bound
from biofax_agent.control.llm_two_stage import (
    COFACTOR_SPECIES,
    STAGE_B_INSTRUCTION,
    LLMProvider,
    ParsedProposal,
    ProviderCancelled,
    ProviderError,
    build_block_a,
    build_stage_a_user,
    parse_network_proposal,
)
from biofax_agent.control.meta_controller import AdaptiveMetaController
from biofax_agent.control.preflight_scope import pack_species_terms, run_hybrid_preflight, run_preflight_scope
from biofax_agent.data_packs.loader import DataPackLoader
from biofax_agent.governance.budget_governor import BudgetGovernor
from biofax_agent.governance.feedback_transducer import transduce_certificate_to_rss
from biofax_agent.governance.hypothesis_tree import HypothesisTree
from biofax_agent.governance.refutation_ledger import RefutationLedger
from biofax_agent.hypo_verify.fsm.total_fsm import VERDICT_EXIT_CODE, AbsorbingVerdict
from biofax_agent.hypo_verify.gates.epistemic_gates import (
    compute_canonical_discovery_signature,
    evaluate_all_epistemic_gates,
)
from biofax_agent.hypo_verify.ir.bioir_compiler import BioIRCompiler
from biofax_agent.schemas.bioir import (
    BioAssumptionRecord,
    BioIR,
    BioModelBodyDraft,
    FrozenBioSymbolTable,
    MetaboliteSpecies,
    RationalCoeff,
    ReactionEntry,
)
from biofax_agent.schemas.certificates import (
    MdfBottleneckShadowCertificate,
    RefutationCertificate,
)
from biofax_agent.schemas.control_contracts import RepairSufficientState
from biofax_agent.schemas.hybrid import HybridCouplingContract, InfeasibilityOrigin
from biofax_agent.schemas.problem_map import SystemModelIR
from biofax_agent.sim.native_runtime import (
    NativeRuntimeUnavailable,
    native_status,
    solve_lp_batch_native,
)
from biofax_agent.sim.network_lp import (
    BIG_M,
    build_flux_model,
    exact_residual,
    find_exact_farkas_certificate,
    max_growth_rate,
    mdf_analysis,
    operating_point_model,
    single_species_repairs,
    solve_lp,
    to_native_problem,
)
from biofax_agent.sim.parity_32pt import run_32pt_parity_check
from biofax_agent.storage.sealing import SealTag, seal_jcs
from biofax_agent.storage.state_db import StateDB

STAGES = ("Understand", "Diagnose", "Propose", "Verify", "Integrate", "Simulate", "Evaluate")
EXCHANGE_PREFIX = "EX_"
ATPM_ID = "ATPM_DEMAND"
PROD_EPS = 1e-6

EmitFn = Callable[[str, dict[str, Any]], None]


class _ReplayedProposal:
    """Stand-in for an already-settled Stage-B candidate recovered from a checkpoint (zero new cost or tokens)."""

    usages: tuple[Any, ...] = ()
    prompt_tokens = cached_tokens = completion_tokens = 0
    total_cost_usd = 0.0  # the replay itself is free; the cycle's real settled cost is carried separately (see `cycle_cost`)

    def __init__(self, candidate: dict[str, Any]) -> None:
        self.stage_b_json = candidate


class PipelineError(RuntimeError):
    """Explicit fail-closed run error with a stable machine code and an actionable hint."""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.hint = hint


@dataclass
class RunControl:
    """Cooperative run controls: stop token, checkpoint resume, and the user's explicit assumption approvals."""

    cancel: Callable[[], bool] = lambda: False  # noqa: E731
    resume: bool = False
    approved_digests: frozenset[str] = frozenset()  # digests of LLM_INFERRED assumption ledgers the user approved
    approve_all: bool = False  # explicit CLI opt-in (--accept-inferred-assumptions); recorded in the outcome
    inherited: dict[str, Any] | None = None  # parent project's refutations / refuted signatures (Iterate revisions)


class RunInterrupted(Exception):
    """A run that stopped cleanly at a checkpoint (user stop, or waiting for assumption approval). Never an error."""

    def __init__(self, kind: str, payload: dict[str, Any]) -> None:
        super().__init__(kind)
        self.kind = kind  # "stopped" | "awaiting_assumptions"
        self.payload = payload


def inferred_assumptions_digest(ledger: list[dict[str, Any]]) -> str:
    return seal_jcs(SealTag.RUN_MANIFEST, {"kind": "llm_inferred_assumptions", "ledger": ledger})


@dataclass(frozen=True)
class RunLock:
    """User-locked requirements sealed as INIT_LOCK (any silent weakening is caught by Phi_lock)."""

    project_id: str
    chassis_profile: str
    directive: str
    feedstock: str
    product: str
    uptake_max: float
    mu_min: float
    prod_min: float
    aeration: str
    max_cycles: int
    budget_cap_usd: float
    attempt: int
    require_gain: bool = False
    hybrid_contract: dict[str, Any] | None = None  # sealed HybridCouplingContract (hybrid mode only; default off)

    def as_dict(self) -> dict[str, Any]:
        d = self._base_dict()
        if self.hybrid_contract is not None:  # keys appear ONLY in hybrid mode: default-off locks stay byte-identical
            d["hybrid"] = {
                "domain": str(self.hybrid_contract.get("domain")),
                "coupling_mode": str(self.hybrid_contract.get("coupling_mode")),
                "contract_seal": str(self.hybrid_contract.get("contract_seal")),
            }
        return d

    def _base_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "chassis_profile": self.chassis_profile,
            "directive": self.directive,
            "feedstock": self.feedstock,
            "product": self.product,
            "uptake_max": self.uptake_max,
            "mu_min": self.mu_min,
            "prod_min": self.prod_min,
            "aeration": self.aeration,
            "max_cycles": self.max_cycles,
            "budget_cap_usd": self.budget_cap_usd,
            "attempt": self.attempt,
            "require_gain": self.require_gain,
        }

    def seal(self) -> str:
        return seal_jcs(SealTag.INIT_LOCK, self.as_dict())


@dataclass
class RunOutcome:
    verdict: str
    exit_code: int
    cycles: int
    spent_usd: float
    cap_usd: float
    lock: dict[str, Any]
    init_lock_seal: str
    data_packs_seal: str
    pathway_name: str = ""
    rationale: str = ""
    bioir: BioIR | None = None
    system_ir: SystemModelIR | None = None
    system_ir_seal: str | None = None
    verified_facts: list[str] = field(default_factory=list)
    conditional_facts: list[str] = field(default_factory=list)
    assumptions: list[dict[str, Any]] = field(default_factory=list)
    receipts: dict[str, str] = field(default_factory=dict)
    flux: dict[str, float] = field(default_factory=dict)
    product_flux: float = 0.0
    mdf: dict[str, Any] = field(default_factory=dict)
    parity: dict[str, Any] = field(default_factory=dict)
    pareto: list[dict[str, float]] = field(default_factory=list)
    gates: list[dict[str, Any]] = field(default_factory=list)
    refutations: list[dict[str, Any]] = field(default_factory=list)
    cycle_log: list[dict[str, Any]] = field(default_factory=list)
    tokens: dict[str, int] = field(default_factory=dict)
    exploratory_notes: list[str] = field(default_factory=list)
    stop_reason: str = ""
    assumption_approval: dict[str, Any] = field(default_factory=dict)
    global_bound: dict[str, Any] = field(default_factory=dict)
    hybrid: dict[str, Any] | None = None  # populated only for hybrid runs (default off: stays None)


@dataclass
class _Assembled:
    table: FrozenBioSymbolTable
    feed_ex: str
    prod_ex: str
    atpm: str
    ngam: float
    gam: float
    ratio_pins: dict[tuple[str, str], tuple[float, float]]


class _HybridTerminal(Exception):
    """The metabolic candidate certified but the coupled process system ended the run: certified infeasibility or fail-closed."""

    def __init__(self, verdict: str, payload: dict[str, Any], reason: str) -> None:
        super().__init__(reason)
        self.verdict = verdict
        self.payload = payload
        self.reason = reason


_ORIGIN_BADGE = {
    InfeasibilityOrigin.MODEL_INFEASIBLE.value: "MODEL",
    InfeasibilityOrigin.PROCESS_INFEASIBLE.value: "PROCESS",
    InfeasibilityOrigin.COUPLED_INTERFACE_INFEASIBLE.value: "INTERFACE",
}
_METABOLIC_SUBSTAGE_STAGES = ("Verify", "Integrate", "Simulate")


def _jnum(v: float) -> str:
    return repr(float(v))


def hybrid_prior_records(contract: HybridCouplingContract) -> list[dict[str, Any]]:
    """Empirical engineering priors needing explicit sign-off (group ENGINEERING_PRIOR); never auto-approved."""
    return [
        {
            "key": f"hybrid_prior[{p.name}]", "value_jcs": _jnum(p.default_value), "source_tier": "HYBRID_EMPIRICAL_PRIOR",
            "group": "ENGINEERING_PRIOR", "unit": p.unit, "lo": p.lo, "hi": p.hi, "description": p.description,
        }
        for p in contract.empirical_priors
    ]


class _CycleFailure(Exception):
    def __init__(
        self,
        stage: str,
        reasons: list[str],
        rss: RepairSufficientState,
        cert: RefutationCertificate | None = None,
        rung: int = 0,
        diagnosis: list[str] | None = None,
        repairable: bool = False,
    ):
        super().__init__("; ".join(reasons))
        self.repairable = repairable  # refuted for a missing declaration, not for its chemistry: the same network may be re-submitted
        self.stage = stage
        self.reasons = reasons
        self.diagnosis = diagnosis or []
        self.rss = rss
        self.cert = cert
        self.rung = rung


def summarize_network(raw: dict[str, Any], max_reactions: int = 40) -> str:
    """Compact, deterministic one-line-per-reaction rendering of a proposed network (fed back to the proposer)."""
    lines = []
    for r in list(raw.get("reactions", []))[:max_reactions]:
        st = r.get("stoichiometry", {}) if isinstance(r, dict) else {}
        try:
            lhs = [f"{abs(float(Fraction(str(c)))):g} {k}" for k, c in st.items() if Fraction(str(c)) < 0]
            rhs = [f"{abs(float(Fraction(str(c)))):g} {k}" for k, c in st.items() if Fraction(str(c)) > 0]
        except (ValueError, ZeroDivisionError):
            continue
        arrow = "<=>" if r.get("reversible", True) else "->"
        lines.append(f"  {r.get('id', '?')}: {' + '.join(lhs)} {arrow} {' + '.join(rhs)}")
    byp = ", ".join(str(b) for b in raw.get("byproducts", [])) or "none"
    return "\n".join(lines) + f"\n  byproducts allowed: {byp}"


def diagnose_infeasible(model: Any, lock: RunLock, prod_ex: str, atpm_id: str, required_atp: float) -> list[str]:
    """Deterministic relaxation analysis of an empty flux polytope: what the network CAN do vs what was locked."""
    out: list[str] = []
    relaxed = model.with_bounds({atpm_id: (0.0, BIG_M)})
    cap = solve_lp(relaxed, {atpm_id: 1.0}, maximize=True)
    if cap["status"] == "OPTIMAL":
        best = float(cap["objective"])
        out.append(
            f"At feedstock uptake <= {lock.uptake_max:g} and product flux >= {lock.prod_min:g}, this network can sustain at most "
            f"{best:.4g} mmol ATP/gDW/h of ATP demand (net ATP yield ~ {best / max(lock.uptake_max, 1e-9):.3g} ATP per feedstock molecule), "
            f"but the locked growth + maintenance demand requires {required_atp:.4g} mmol ATP/gDW/h "
            f"(shortfall {max(0.0, required_atp - best):.4g})."
        )
    else:
        best_prod = solve_lp(relaxed.with_bounds({prod_ex: (0.0, BIG_M)}), {prod_ex: 1.0}, maximize=True)
        pv = abs(float(best_prod["objective"])) if best_prod["status"] == "OPTIMAL" else 0.0
        out.append(
            f"Even with zero ATP demand the network cannot reach the required product flux {lock.prod_min:g}; "
            f"its maximum product flux at uptake <= {lock.uptake_max:g} is {pv:.4g} mmol/gDW/h."
        )
        gaps = single_species_repairs(relaxed, protected=frozenset({lock.product, lock.feedstock}))
        if gaps:
            shown = "; ".join(f"{g['species']} ({g['kind']} {g['amount']:.3g})" for g in gaps)
            out.append(
                "Steady-state balance diagnosis at the locked requirements (elastic filter): feasibility would be restored if "
                f"exactly ONE of these species could additionally be disposed of / exported ('surplus') or supplied ('deficit'): {shown}. "
                "A surplus species is produced with no reaction or boundary that consumes it; a deficit species is consumed "
                "with no route that makes it. Add or replace reactions so the offending species balance (cofactor and "
                "CoA-type pools cannot be created or destroyed, only interconverted)."
            )
    return out


def render_history(entries: list[dict[str, Any]], keep: int = 3) -> str:
    """Counterexample history shown to the proposer so a repair can target the exact failure (newest last)."""
    if not entries:
        return "No earlier candidates in this run."
    out = []
    for e in entries[-keep:]:
        out.append(f"--- Cycle {e['cycle']} candidate (REFUTED at {e['stage']}) ---\nNetwork proposed:\n{e['network']}")
        out.append("Why it failed: " + " | ".join(e["reasons"][:3]))
        if e.get("repairable"):
            out.append(
                "REPAIR: the chemistry above was NOT refuted - only a declaration was missing. Re-submit the same network "
                "(you may keep every reaction) with a numeric dg0_prime_kj_mol for EVERY reaction, including the ones listed."
            )
        for d in e["diagnosis"]:
            out.append("Diagnosis: " + d)
    if any(not e.get("repairable") for e in entries[-keep:]):
        out.append(
            "A network structurally identical to any chemically refuted candidate above is rejected without evaluation: "
            "change the chemistry (add/replace reactions), do not re-submit it."
        )
    return "\n".join(out)


def _rss(invariant: str, support: list[str], gaps: dict[str, float], moves: list[str]) -> RepairSufficientState:
    return RepairSufficientState(
        verdict_channel="VERIFIED_FALSIFICATION",
        violated_invariant_channel=invariant,
        witness_support_channel=support[:24],
        quantitative_gap_channel=gaps,
        allowed_repair_moves_channel=moves,
    )


def _merge_rss(items: list[RepairSufficientState]) -> RepairSufficientState:
    gaps: dict[str, float] = {}
    for i, it in enumerate(items):
        for k, v in it.quantitative_gap_channel.items():
            gaps[f"{it.witness_support_channel[0] if it.witness_support_channel else i}:{k}"] = v
    support = [w for it in items for w in it.witness_support_channel]
    moves = sorted({m for it in items for m in it.allowed_repair_moves_channel})
    return _rss(items[0].violated_invariant_channel, support, gaps, moves)


class LiveVerificationPipeline:
    def __init__(
        self,
        *,
        db: StateDB,
        provider_factory: Callable[[BudgetGovernor], LLMProvider],
        loader: DataPackLoader,
        emit: EmitFn,
    ) -> None:
        self.db = db
        self.provider_factory = provider_factory
        self.loader = loader
        self.emit = emit

    # ------------------------------------------------------------------------------ event helpers
    _hybrid_run = False

    def _step(self, stage: str, status: str, message: str, cycle: int, substage: str | None = None) -> None:
        payload: dict[str, Any] = {
            "timestamp": time.strftime("%H:%M:%S", time.gmtime()),
            "cycle": cycle,
            "stage": stage,
            "status": status,
            "message": message,
        }
        if self._hybrid_run:  # hybrid runs only: sub-stage metadata for the UI; default-off events are unchanged
            sub = substage or ("MODEL VERIFY" if stage in _METABOLIC_SUBSTAGE_STAGES else None)
            if sub:
                payload["substage"] = sub
        self.emit("step_log", payload)

    def _telemetry(
        self, gov: BudgetGovernor, cycle: int, lock: RunLock, meta: AdaptiveMetaController, delta_p: float,
        stage: str | None = None, substage: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "cycle": cycle,
            "max_cycles": lock.max_cycles,
            "spent_usd": round(gov.spent_usd, 6),
            "reserved_usd": round(gov.held_usd, 6),
            "cap_usd": lock.budget_cap_usd,
            "mode": meta.current_mode.value,
            "delta_p": round(delta_p, 4),
        }
        if stage:
            payload["stage"] = stage
        if substage and self._hybrid_run:  # default-off (non-hybrid) event streams carry no sub-stage metadata (test_h8 invariant)
            payload["substage"] = substage
        self.emit("telemetry", payload)

    def _live_budget(self, gov: BudgetGovernor, cycle: int, lock: RunLock, meta: AdaptiveMetaController, stage: str) -> None:
        """BudgetGovernor change hook: spend and reservations reach the HUD the instant a hold / settle / release happens."""
        self._telemetry(gov, cycle, lock, meta, 0.0, stage=stage)
        self.emit(
            "budget_update",
            {"cycle": cycle, "spent_usd": round(gov.spent_usd, 6), "reserved_usd": round(gov.held_usd, 6), "cap_usd": lock.budget_cap_usd},
        )

    # --------------------------------------------------------------------------------- main entry
    def run(self, lock: RunLock, control: RunControl | None = None) -> RunOutcome:
        control = control or RunControl()
        init_seal = lock.seal()
        self._hybrid_run = lock.hybrid_contract is not None
        hybrid_contract: HybridCouplingContract | None = None
        if lock.hybrid_contract is not None:
            run_hybrid_preflight(lock.hybrid_contract)  # zero spend: domain allow-list + exact Q^7 closure
            hybrid_contract = contract_from_dict(lock.hybrid_contract)
            if hybrid_contract.contract_seal != lock.hybrid_contract.get("contract_seal"):
                raise PipelineError("HYBRID_CONTRACT_SEAL_MISMATCH", "The hybrid contract does not match its recorded seal.",
                                    "Re-create the hybrid contract; a sealed contract is never edited in place.")
        packs_seal = self.loader.lock.aggregate_blake3
        gem = self.loader.load_chassis_gem(lock.chassis_profile)
        species_index = self.loader.species_index()

        # ---- Stage 1: Understand (no spend) ---------------------------------------------------
        self._step("Understand", "active", f"Preflight scope + INIT_LOCK for {lock.chassis_profile}", 0)
        feed_rec, prod_rec = species_index[lock.feedstock], species_index[lock.product]
        run_preflight_scope(  # raises PreflightRefusalError (REFUSED_UNSUITABLE / REFUSED_IMPOSSIBLE)
            chassis_profile=lock.chassis_profile,
            directive=lock.directive,
            feedstock_carbons=int(feed_rec["formula"].get("C", 0)),
            target_carbons=int(prod_rec["formula"].get("C", 0)),
            max_feedstock_uptake=lock.uptake_max,
            target_product_flux=lock.prod_min,
            known_terms=pack_species_terms(species_index),
            hybrid_contract=lock.hybrid_contract,
        )
        status = native_status()
        if not status["available"]:
            raise PipelineError(
                "NATIVE_RUNTIME_UNAVAILABLE",
                f"Rust deterministic runtime required for 32-point parity is unavailable: {status['detail']}",
                status["hint"],
            )
        env = gem["compartment_env"]["c"]
        ngam = float(env.get("ngam_atp", 0.0))
        gam = gem.get("gam_atp_mmol_gdw")
        if lock.mu_min > 0 and gam is None:
            raise PipelineError(
                "GROWTH_MODEL_UNAVAILABLE",
                f"Sealed pack for {lock.chassis_profile} carries no growth-associated ATP demand; mu_min={lock.mu_min} cannot be enforced.",
                "Use chassis ecoli_iML1515 or set mu_min to 0.",
            )
        gam = float(gam or 0.0)
        self.db.set_metadata("init_lock", lock.as_dict(), tag=SealTag.INIT_LOCK)
        self._step(
            "Understand",
            "completed",
            f"INIT_LOCK sealed ({init_seal[:12]}); {lock.feedstock} -> {lock.product}; native Rust runtime {status['version']}; "
            f"budget cap ${lock.budget_cap_usd:.2f}",
            0,
        )

        # ---- Stage 2a: Diagnose / global bound (zero tokens, before any provider or budget object exists) ----
        self._step("Diagnose", "active", "Candidate-independent global-bound proof over the sealed reaction superset", 0)
        gb = attempt_global_bound(
            chassis=lock.chassis_profile, gem=gem, species_index=species_index, feedstock=lock.feedstock, product=lock.product,
            uptake_max=lock.uptake_max, prod_min=lock.prod_min, mu_min=lock.mu_min,
        )
        if gb.status == GLOBAL_CERTIFIED and gb.certificate is not None and not control.resume:
            self._step("Diagnose", "proof", f"DEFINITIVE_INFEASIBILITY_CERTIFIED: {gb.detail}", 0)
            return RunOutcome(
                verdict=AbsorbingVerdict.DEFINITIVE_INFEASIBILITY_CERTIFIED.value,
                exit_code=int(VERDICT_EXIT_CODE[AbsorbingVerdict.DEFINITIVE_INFEASIBILITY_CERTIFIED]),
                cycles=0, spent_usd=0.0, cap_usd=lock.budget_cap_usd, lock=lock.as_dict(), init_lock_seal=init_seal,
                data_packs_seal=packs_seal,
                refutations=[{"cycle": 0, "cert_type": gb.certificate.cert_type, "seal": gb.certificate.seal(), "detail": gb.detail}],
                global_bound={"status": gb.status, "detail": gb.detail, "certificate": gb.certificate.model_dump(mode="json"),
                              "certificate_seal": gb.certificate.seal(), "required_atp": gb.required_atp, "n_reactions": gb.n_reactions},
                stop_reason="Global relaxed-LP infeasibility proved before any LLM call",
            )
        self._step("Diagnose", "completed" if gb.status != GLOBAL_CERTIFIED else "warning", f"Global bound: {gb.status} - {gb.detail}", 0)
        gov = BudgetGovernor(self.db, cap_usd=lock.budget_cap_usd)
        meta = AdaptiveMetaController()
        cur_cycle = [1]
        live_stage = ["Propose"]
        gov.set_on_change(lambda g: self._live_budget(g, cur_cycle[0], lock, meta, live_stage[0]))
        try:
            provider = self.provider_factory(gov)
        except ProviderError as exc:
            raise PipelineError(exc.code, exc.message, exc.hint) from exc
        if hasattr(provider, "bind_run_hooks"):  # live providers stream: throttled heartbeats + mid-call cooperative cancel
            provider.bind_run_hooks(  # type: ignore[attr-defined]
                progress=lambda msg: self._step("Propose", "progress", msg, cur_cycle[0]), cancel=control.cancel
            )

        # ---- Stage 2: Diagnose (zero-token pack lookups) --------------------------------------
        self._step("Diagnose", "active", "Sealed supply-envelope, baseline and carbon-ceiling lookup", 0)
        envelope = self.loader.lookup_supply_envelope(lock.chassis_profile, lock.product)
        baseline = gem.get("native_baseline_flux", {})
        c_feed = int(feed_rec["formula"].get("C", 0))
        c_prod = max(1, int(prod_rec["formula"].get("C", 0)))
        carbon_ceiling = lock.uptake_max * c_feed / c_prod
        envelope_ceiling = envelope["max_mol_per_mol_glc"] * lock.uptake_max if envelope and lock.feedstock == "glc__D_c" else None
        native_product = baseline.get("ethanol_native_anaerobic") if lock.product == "etoh_c" else None
        self._step(
            "Diagnose",
            "completed",
            f"DATA_PACKS.lock verified (0x24, {packs_seal[:12]}); carbon ceiling {carbon_ceiling:.3g} mmol/gDW/h"
            + (f"; sealed envelope {envelope_ceiling:.3g}" if envelope_ceiling is not None else "; no sealed envelope for product")
            + (f"; native baseline {native_product}" if native_product is not None else ""),
            0,
        )

        block_a = build_block_a(lock.chassis_profile, species_index, lock.as_dict())
        compiler = EpochContextCompiler(block_a, refresh_interval_k=4)
        ledger = RefutationLedger(self.db)
        tree = HypothesisTree(self.db, k_elites=32)
        outcome = RunOutcome(
            verdict=AbsorbingVerdict.INCONCLUSIVE_UNVERIFIED.value,
            exit_code=int(VERDICT_EXIT_CODE[AbsorbingVerdict.INCONCLUSIVE_UNVERIFIED]),
            cycles=0,
            spent_usd=0.0,
            cap_usd=lock.budget_cap_usd,
            lock=lock.as_dict(),
            init_lock_seal=init_seal,
            data_packs_seal=packs_seal,
        )
        seen_sigs: list[str] = []
        history: list[dict[str, Any]] = []
        required_atp = ngam + gam * lock.mu_min
        world = (
            f"Locked requirements (INIT_LOCK): feedstock uptake <= {lock.uptake_max:g} mmol/gDW/h, minimum product flux "
            f"{lock.prod_min:g}, mu_min {lock.mu_min:g} 1/h. Sealed energy model for {lock.chassis_profile}: ATP demand "
            f"(maintenance NGAM {ngam:g} + growth {gam:g} x mu_min) must be >= {required_atp:.4g} mmol ATP/gDW/h, so the route "
            f"must net >= {required_atp / max(lock.uptake_max, 1e-9):.3g} ATP per feedstock molecule consumed at full uptake "
            f"(or the uptake must be fully used). Redox: the NADH/NAD+ pool is pinned, so NADH made must be re-oxidised inside the network."
        )
        active_rss: RepairSufficientState | None = None
        prev_node: str | None = None
        tokens = {"prompt": 0, "cached": 0, "completion": 0}
        start_cycle = 0
        pending: dict[str, Any] | None = None
        if control.inherited and not control.resume:
            n_inh = ledger.inherit(control.inherited.get("refutations", []), str(control.inherited.get("parent_project_id", "parent")))
            seen_sigs = list(control.inherited.get("seen_signatures", []))
            ledger.ban_signatures(seen_sigs)
            self._step("Diagnose", "completed", f"Inherited {n_inh} sealed refutation(s) and {len(seen_sigs)} refuted signature(s) from the parent revision", 0)
        if control.resume:
            cp = self.db.latest_checkpoint()
            st = (cp or {}).get("payload", {}).get("resume_state")
            if cp is None or st is None or cp.get("mode") == "CERTIFY":
                raise PipelineError(
                    "NOTHING_TO_RESUME", "The workspace has no resumable checkpoint (no run, or it already certified).",
                    "Start a new run instead.",
                )
            history, seen_sigs = list(st["history"]), list(st["seen_sigs"])
            active_rss = RepairSufficientState(**st["active_rss"]) if st.get("active_rss") else None
            outcome.cycle_log, outcome.refutations = list(st["cycle_log"]), list(st["refutations"])
            tokens = dict(st["tokens"])
            start_cycle, pending = int(st["next_cycle"]), st.get("pending")
            ledger.ban_signatures(seen_sigs)
            outcome.cycles = start_cycle
            self._step("Diagnose", "completed", f"Resumed from checkpoint: continuing at CEGIS cycle {start_cycle + 1}/{lock.max_cycles}", 0)
            if start_cycle >= lock.max_cycles and pending is None:
                raise PipelineError("NOTHING_TO_RESUME", "All CEGIS cycles of the lock were already used.", "Start a new run instead.")

        # R-02: a cycle's cost is the settled spend booked while it ran (a governor delta), carried across a pause. The spend settled
        # before an AWAITING_ASSUMPTIONS / stop checkpoint is persisted as `carry_usd`, so the certifying cycle of a resumed run records
        # its true cost instead of the $0 of the replayed candidate.
        cycle_base = [gov.spent_usd]
        cycle_carry = [float(st.get("carry_usd", 0.0) or 0.0) if control.resume else 0.0]

        def cycle_cost() -> float:
            return round(max(0.0, gov.spent_usd - cycle_base[0]) + cycle_carry[0], 6)

        def snapshot(next_cycle: int, pend: dict[str, Any] | None = None, sigs: list[str] | None = None, carry: float = 0.0) -> dict[str, Any]:
            return {
                "next_cycle": next_cycle, "pending": pend, "history": history, "seen_sigs": list(seen_sigs if sigs is None else sigs),
                "active_rss": active_rss.model_dump(mode="json") if active_rss is not None else None,
                "cycle_log": outcome.cycle_log, "refutations": outcome.refutations, "tokens": tokens,
                "carry_usd": round(carry, 8),
            }

        # a resumed run starts the HUD at its restored spend, on the cycle of the parked candidate (never one behind it)
        self._telemetry(gov, start_cycle + (1 if pending is not None else 0), lock, meta, 0.0, stage="Diagnose")
        for cycle in range(start_cycle, lock.max_cycles):
            outcome.cycles = cycle + 1
            if cycle > start_cycle:
                cycle_carry[0] = 0.0
            cycle_base[0] = gov.spent_usd
            if control.cancel():
                self.db.save_checkpoint(cycle, "STOPPED", 0.0, {"resume_state": snapshot(cycle, pending, carry=cycle_carry[0])})
                raise RunInterrupted("stopped", {"cycle": cycle, "reason": "stop requested between cycles"})
            cur_cycle[0] = cycle + 1  # 1-indexed: the HUD never sits at "Cycle 0" while a Propose is in flight
            live_stage[0] = "Propose"
            self.emit("cycle_started", {"cycle": cycle + 1, "max_cycles": lock.max_cycles, "stage": "Propose", **({"substage": "stage_a"} if self._hybrid_run else {})})
            self._telemetry(gov, cycle + 1, lock, meta, 0.0, stage="Propose", substage="stage_a")
            brief = compiler.compile(cycle, world, active_rss)
            user = build_stage_a_user(
                brief.block_b_epoch_world_model, brief.block_c_active_rss, cycle, lock.max_cycles, render_history(history)
            )

            # ---- Stage 3: Propose (live LLM, metered) -----------------------------------------
            self._step("Propose", "active", f"Reasoning -> JSON projection (cycle {cycle + 1}/{lock.max_cycles})", cycle + 1)
            try:
                if pending is not None:  # a candidate that was already paid for before the pause: re-evaluate, never re-buy
                    res = _ReplayedProposal(pending["candidate"])
                    pending = None
                    self._step("Propose", "completed", "Replayed the already-settled candidate from the checkpoint (no new LLM call)", cycle + 1)
                else:
                    cur_cycle[0] = cycle + 1
                    res = provider.two_stage_json(
                        system=brief.block_a_immutable,
                        user=user,
                        stage_b_instruction=STAGE_B_INSTRUCTION,
                        cycle=cycle,
                    )
            except ProviderCancelled as exc:  # stop requested mid-stream: nothing usable was produced, spend is settled
                self.db.save_checkpoint(cycle, "STOPPED", 0.0, {"resume_state": snapshot(cycle, None, carry=cycle_cost())})
                raise RunInterrupted("stopped", {"cycle": cycle, "reason": f"stop requested during Propose: {exc}"}) from exc
            except ProviderError as exc:
                if exc.code == "BUDGET_EXHAUSTED" and gov.spent_usd > 0:
                    outcome.stop_reason = f"budget exhausted after {cycle} cycle(s): {exc.message}"
                    self._step("Propose", "warning", outcome.stop_reason, cycle + 1)
                    outcome.cycles = cycle
                    break
                raise PipelineError(exc.code, exc.message, exc.hint) from exc
            tokens["prompt"] += res.prompt_tokens
            tokens["cached"] += res.cached_tokens
            tokens["completion"] += res.completion_tokens
            if res.usages:
                self._step(
                    "Propose",
                    "completed",
                    f"{', '.join(sorted({u.model for u in res.usages}))}: {res.prompt_tokens + res.completion_tokens} tokens "
                    f"({res.cached_tokens} cached), ${res.total_cost_usd:.5f}; settled total ${gov.spent_usd:.5f}",
                    cycle + 1,
                )
            self._telemetry(gov, cycle + 1, lock, meta, 0.0)
            if control.cancel():  # the paid candidate is parked in the checkpoint so a resume evaluates it for free
                self.db.save_checkpoint(cycle, "STOPPED", 0.0, {"resume_state": snapshot(cycle, {"candidate": res.stage_b_json}, carry=cycle_cost())})
                raise RunInterrupted("stopped", {"cycle": cycle, "reason": "stop requested after Propose"})

            node_id = f"cand_{cycle}"
            sig_placeholder = seal_jcs(SealTag.CYCLE_BRIEF, res.stage_b_json)[:16]
            tree.add_node(node_id, prev_node, "OR", "EXACT_RATIONAL_CONSERVATION", payload={"cycle": cycle, "proposal_digest": sig_placeholder})
            prev_node = node_id

            try:
                self._evaluate_candidate(
                    cycle, lock, res.stage_b_json, species_index, gem, gam, ngam, init_seal, packs_seal,
                    envelope_ceiling, native_product, ledger, seen_sigs, meta, outcome, gov, control, hybrid_contract,
                )
            except _HybridTerminal as ht:
                self._finish_hybrid_terminal(ht, outcome, cycle, cycle_cost())
                self.db.save_checkpoint(cycle, "TERMINAL", 0.0, {"verdict": outcome.verdict, "hybrid_status": ht.payload.get("status")})
                self._telemetry(gov, cycle + 1, lock, meta, 0.0)
                break
            except RunInterrupted as ri:
                if ri.kind == "awaiting_assumptions":  # park the settled candidate; its signature is re-registered on replay
                    self.db.save_checkpoint(
                        cycle, "AWAITING_ASSUMPTIONS", 0.0,
                        {"resume_state": snapshot(cycle, {"candidate": res.stage_b_json}, seen_sigs[:-1], carry=cycle_cost()), "awaiting": ri.payload},
                    )
                raise
            except _CycleFailure as fail:
                cert_note = ""
                if fail.cert is not None:
                    ledger.record(f"cert_c{cycle + 1}", fail.cert, signature=seen_sigs[-1] if seen_sigs else None)
                    ref = {"cycle": cycle + 1, "cert_type": fail.cert.cert_type, "seal": fail.cert.seal(), "detail": getattr(fail.cert, "detail", "")}
                    if self._hybrid_run:
                        ref["origin"] = "MODEL"
                    outcome.refutations.append(ref)
                    cert_note = f" [{fail.cert.cert_type} {fail.cert.seal()[:12]}]"
                    active_rss = transduce_certificate_to_rss(fail.cert) if not fail.rss.witness_support_channel else fail.rss
                else:
                    active_rss = fail.rss
                delta_p = meta.compute_delta_progress(fail.rung, fail.cert is not None, False)
                tree.backpropagate(node_id, reward=0.1 if fail.cert else 0.0, status="REFUTED", rung=fail.rung)
                mode = meta.next_mode(
                    meta.detect_stall(delta_p, same_node_repair=False), True, not gov.can_spend(0.02), False
                )
                history.append(
                    {
                        "cycle": cycle + 1,
                        "stage": fail.stage,
                        "reasons": [str(r)[:600] for r in fail.reasons[:4]],
                        "diagnosis": fail.diagnosis,
                        "network": summarize_network(res.stage_b_json),
                        **({"repairable": True} if fail.repairable else {}),
                    }
                )
                if fail.repairable and seen_sigs:  # a missing declaration must not ban the chemistry that was never refuted
                    seen_sigs.pop()
                outcome.cycle_log.append(
                    {"cycle": cycle + 1, "status": "REFUTED", "stage": fail.stage, "reasons": fail.reasons[:6], "cost_usd": cycle_cost()}
                )
                self.db.save_checkpoint(
                    cycle, mode.value, delta_p,
                    {"stage": fail.stage, "reasons": fail.reasons[:6], "resume_state": snapshot(cycle + 1)},
                )
                self._step(fail.stage, "warning", f"Cycle {cycle + 1} refuted at {fail.stage}: {fail.reasons[0]}{cert_note}", cycle + 1)
                self._telemetry(gov, cycle + 1, lock, meta, delta_p)
                continue

            # certified candidate
            tree.backpropagate(node_id, reward=1.0, status="CERTIFIED", rung=5)
            delta_p = meta.compute_delta_progress(5, False, True)
            mode = meta.next_mode(meta.detect_stall(delta_p, False), False, False, True)
            self.db.save_checkpoint(cycle, "CERTIFY", delta_p, {"verdict": outcome.verdict, "bioir_seal": outcome.bioir.bioir_seal if outcome.bioir else None})
            outcome.cycle_log.append({"cycle": cycle + 1, "status": "CERTIFIED", "stage": "Evaluate", "reasons": [], "cost_usd": cycle_cost()})
            self._telemetry(gov, cycle + 1, lock, meta, delta_p)
            break
        else:
            outcome.stop_reason = f"{lock.max_cycles} CEGIS cycles exhausted without a verified candidate"

        outcome.spent_usd = round(gov.spent_usd, 8)
        outcome.tokens = tokens
        if outcome.verdict not in (AbsorbingVerdict.CERTIFIED_FEASIBLE.value, AbsorbingVerdict.DEFINITIVE_INFEASIBILITY_CERTIFIED.value):
            outcome.exit_code = int(VERDICT_EXIT_CODE[AbsorbingVerdict.INCONCLUSIVE_UNVERIFIED])
            outcome.exploratory_notes = [
                f"Candidate refuted at cycle {c['cycle']} ({c['stage']}): {c['reasons'][0] if c['reasons'] else ''}"
                for c in outcome.cycle_log
                if c["status"] == "REFUTED"
            ]
            self._step("Evaluate", "warning", f"Verdict {outcome.verdict}: {outcome.stop_reason or 'no candidate passed all gates'}", outcome.cycles or 1)
        return outcome

    # ------------------------------------------------------------------------- candidate evaluation
    def _assemble(
        self,
        lock: RunLock,
        proposal: ParsedProposal,
        species_index: dict[str, dict[str, Any]],
        gem: dict[str, Any],
        ngam: float,
        gam: float,
        packs_seal: str,
    ) -> _Assembled:
        needed: list[str] = []

        def add(sym: str) -> None:
            if sym not in needed:
                needed.append(sym)

        for r in proposal.reactions:
            for sym in r.stoichiometry:
                add(sym)
        for sym in (lock.feedstock, lock.product, *proposal.byproducts, "atp_c", "adp_c", "h2o_c", "pi_c", "h_c"):
            add(sym)
        species = []
        for sym in needed:
            rec = species_index[sym]
            species.append(
                MetaboliteSpecies(
                    symbol=sym,
                    compartment="c",
                    mnx_id=rec.get("mnx_id"),
                    chebi_id=rec.get("chebi_id"),
                    inchikey=rec.get("inchikey"),
                    formula=dict(rec["formula"]),
                    charge=int(rec["charge"]),
                    is_cofactor_pinned=sym in COFACTOR_SPECIES,
                    pmf_proton_role=rec.get("pmf_proton_role", "none"),
                )
            )

        def ex(sym: str, lo: float, hi: float) -> ReactionEntry:
            return ReactionEntry(
                rxn_id=f"{EXCHANGE_PREFIX}{sym}",
                stoichiometry={sym: RationalCoeff.from_int(-1)},
                reversible=True,
                flux_bounds_mmol_gdw_h=(lo, hi),
                is_exchange=True,
            )

        rxns: list[ReactionEntry] = list(proposal.reactions)
        feed_ex = f"{EXCHANGE_PREFIX}{lock.feedstock}"
        prod_ex = f"{EXCHANGE_PREFIX}{lock.product}"
        rxns.append(ex(lock.feedstock, -lock.uptake_max, 0.0))
        rxns.append(ex(lock.product, lock.prod_min, BIG_M))
        for sym in proposal.byproducts:
            if sym not in (lock.feedstock, lock.product):
                rxns.append(ex(sym, 0.0, BIG_M))
        for sym in INORGANIC_EXCHANGE:
            if sym in needed and sym not in (lock.feedstock, lock.product) and sym not in proposal.byproducts:
                rxns.append(ex(sym, -BIG_M, BIG_M))
        atp_hyd = self.loader.lookup_thermo_neighborhood("ATP_HYDROLYSIS")
        rxns.append(
            ReactionEntry(
                rxn_id=ATPM_ID,
                dg0_prime_kj_mol=float(atp_hyd["dg0_prime_kj_mol"]) if atp_hyd else None,
                dg_source=atp_hyd["source"] if atp_hyd else None,
                stoichiometry={
                    "atp_c": RationalCoeff.from_int(-1),
                    "h2o_c": RationalCoeff.from_int(-1),
                    "adp_c": RationalCoeff.from_int(1),
                    "pi_c": RationalCoeff.from_int(1),
                    "h_c": RationalCoeff.from_int(1),
                },
                reversible=False,
                flux_bounds_mmol_gdw_h=(ngam + gam * lock.mu_min, BIG_M),
            )
        )
        pins: dict[tuple[str, str], tuple[float, float]] = {}
        for key, (lo, hi) in gem.get("pinned_cofactor_ratios", {}).items():
            num, den = key.split("/")
            pins[(num, den)] = (float(lo), float(hi))
        assumptions = [
            BioAssumptionRecord(key="feedstock_uptake_max_mmol_gdw_h", value_jcs=json.dumps(lock.uptake_max), source_tier="USER_LOCKED"),
            BioAssumptionRecord(key="mu_min_per_h", value_jcs=json.dumps(lock.mu_min), source_tier="USER_LOCKED"),
            BioAssumptionRecord(key="ngam_atp_mmol_gdw_h", value_jcs=json.dumps(ngam), source_tier="SEALED_PACK_EXP", pack_blake3=packs_seal),
            BioAssumptionRecord(key="gam_atp_mmol_gdw", value_jcs=json.dumps(gam), source_tier="SEALED_PACK_EXP", pack_blake3=packs_seal),
            BioAssumptionRecord(
                key="pinned_cofactor_ratios", value_jcs=json.dumps({f"{n}/{d}": list(v) for (n, d), v in pins.items()}, sort_keys=True),
                source_tier="SEALED_PACK_EXP", pack_blake3=packs_seal,
            ),
        ]
        for r in proposal.reactions:
            if r.dg0_prime_kj_mol is not None:
                assumptions.append(
                    BioAssumptionRecord(key=f"dg0_prime_kj_mol[{r.rxn_id}]", value_jcs=json.dumps(r.dg0_prime_kj_mol), source_tier="LLM_INFERRED")
                )
        table = FrozenBioSymbolTable(
            chassis_profile=lock.chassis_profile,  # type: ignore[arg-type]
            compartment_env={"c": dict(gem["compartment_env"]["c"])},
            species=species,
            reactions=rxns,
            cofactor_ratio_bounds=[(n, d, lo, hi) for (n, d), (lo, hi) in pins.items()],
            proteome_budget_g_gdw=float(gem["compartment_env"]["c"].get("proteome_g_gdw", 0.5)),
            assumptions_ledger=assumptions,
        )
        return _Assembled(table, feed_ex, prod_ex, ATPM_ID, ngam, gam, pins)

    def _evaluate_candidate(
        self,
        cycle: int,
        lock: RunLock,
        raw: dict[str, Any],
        species_index: dict[str, dict[str, Any]],
        gem: dict[str, Any],
        gam: float,
        ngam: float,
        init_seal: str,
        packs_seal: str,
        envelope_ceiling: float | None,
        native_product: float | None,
        ledger: RefutationLedger,
        seen_sigs: list[str],
        meta: AdaptiveMetaController,
        outcome: RunOutcome,
        gov: BudgetGovernor,
        control: RunControl,
        hybrid_contract: HybridCouplingContract | None = None,
    ) -> None:
        c = cycle + 1
        # ---------------------------------------------------------------- Verify (exact, offline)
        self._step("Verify", "active", "Schema + sealed-vocabulary validation, exact Q conservation E·S=0", c)
        proposal, issues = parse_network_proposal(raw, species_index)
        if proposal is None:
            raise _CycleFailure(
                "Verify",
                [f"{i.code}: {i.detail}" for i in issues],
                _rss("PROPOSAL_SCHEMA", [i.code + ":" + i.detail for i in issues], {"issues": float(len(issues))},
                     ["use_only_sealed_species", "propose_internal_reactions_only", "fix_json_fields"]),
                rung=0,
            )
        sig = compute_canonical_discovery_signature(
            [{"stoichiometry": {s: float(cf.to_fraction()) for s, cf in r.stoichiometry.items()}} for r in proposal.reactions]
        )
        ok_r0, why = ledger.prefilter_rung0(sig)
        if not ok_r0 or sig in seen_sigs:
            raise _CycleFailure(
                "Verify", [f"DUPLICATE_CANDIDATE: {why}"],
                _rss("PHI_NOVEL_DUPLICATE", [sig[:16]], {}, ["propose_structurally_different_route"]), rung=0,
            )
        seen_sigs.append(sig)

        asm = self._assemble(lock, proposal, species_index, gem, ngam, gam, packs_seal)
        table = asm.table
        body = BioModelBodyDraft(
            target_archetypes=["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX"],
            observables={"product_flux": asm.prod_ex, "feedstock_uptake": asm.feed_ex},
            obligations=[
                {"kind": "INIT_LOCK", "key": k, "value": str(v)}
                for k, v in sorted(lock.as_dict().items())
                if k in {"uptake_max", "mu_min", "prod_min", "feedstock", "product"}
            ],
        )
        bioir, pass3 = BioIRCompiler().compile_and_seal(table, body)
        if bioir is None:
            certs = list(pass3.witnesses)
            reasons = list(pass3.errors)
            rss = _merge_rss([transduce_certificate_to_rss(w) for w in certs[:4]]) if certs else _rss(
                "PASS3_BIO_VALIDATION", reasons[:6], {}, ["use_only_sealed_species", "fix_reaction_balance"]
            )
            raise _CycleFailure("Verify", reasons, rss, cert=certs[0] if certs else None, rung=0)
        lvl2 = check_level2_ranges(table)
        if not lvl2.ok:
            raise _CycleFailure("Verify", lvl2.violations, _rss("LEVEL2_RANGES", lvl2.violations, {}, ["fix_bounds"]), rung=1)

        # exact TIC / EGC test on a copy carrying dissipation sinks (never part of the certified model)
        diss = [
            ReactionEntry(rxn_id="DISS_ATP", stoichiometry=dict(next(r for r in table.reactions if r.rxn_id == ATPM_ID).stoichiometry),
                          reversible=False, flux_bounds_mmol_gdw_h=(0.0, 0.0)),
        ]
        if "nadh_c" in {s.symbol for s in table.species} and "nad_c" in {s.symbol for s in table.species}:
            diss.append(
                ReactionEntry(rxn_id="DISS_NADH",
                              stoichiometry={"nadh_c": RationalCoeff.from_int(-1), "nad_c": RationalCoeff.from_int(1), "h_c": RationalCoeff.from_int(1)},
                              reversible=False, flux_bounds_mmol_gdw_h=(0.0, 0.0))
            )
        # the maintenance sink is replaced by explicit zero-bounded dissipation sinks for loop tests
        quiet = [
            r.model_copy(update={"flux_bounds_mmol_gdw_h": (0.0, 0.0)}) if r.rxn_id == ATPM_ID else r for r in table.reactions
        ]
        cyc_table = table.model_copy(update={"reactions": [*quiet, *diss]})
        loops = check_energy_and_thermo_cycles(cyc_table, dissipation_rxns=tuple(d.rxn_id for d in diss))
        if not loops.ok and loops.certificate is not None:
            raise _CycleFailure(
                "Verify", [loops.detail],
                transduce_certificate_to_rss(loops.certificate), cert=loops.certificate, rung=2,
            )
        n_int = sum(1 for r in table.reactions if not r.is_exchange)
        self._step(
            "Verify", "proof",
            f"Exact Q conservation E·S=0 verified for {n_int} reactions (BioIR seal {bioir.bioir_seal[:12]}); TIC/EGC-free; ranges OK", c,
        )
        outcome.bioir = bioir

        # ------------------------------------------------------------------------------ Integrate
        self._step("Integrate", "active", "Wiring pathway into chassis (SystemModelIR + Tarjan SCC tear points)", c)
        sys_ir = wire_pathway_to_chassis(table)
        sys_seal = seal_jcs(SealTag.SYSTEM_IR, sys_ir)
        self._step(
            "Integrate", "completed",
            f"{len(sys_ir.modules)} modules, {len(sys_ir.wiring_edges)} wiring edges, {len(sys_ir.scc_tear_points)} SCC tear points; SystemModelIR {sys_seal[:12]}", c,
        )

        # ------------------------------------------------------------------------------ Simulate
        self._step("Simulate", "active", "HiGHS flux LP, exact-Q residual, MDF, Rust 32-point parity", c)
        model = build_flux_model(table)
        lp = solve_lp(model, {asm.prod_ex: 1.0}, maximize=True)
        if lp["status"] != "OPTIMAL":
            cert = find_exact_farkas_certificate(model)
            support = cert.support_constraints if cert else []
            reason = (
                f"Flux polytope is empty under the locked constraints (LP {lp['status']}); "
                + (f"exact Farkas ray over {len(support)} constraints verified" if cert else "no exact Farkas ray could be verified")
            )
            rss = (
                transduce_certificate_to_rss(cert) if cert else _rss("LP_INFEASIBLE", [], {}, ["add_route_feedstock_to_product"])
            )
            if cert:
                rss = _rss(
                    "FLUX_POLYTOPE_EMPTY", support,
                    {"farkas_rhs_dot": cert.rhs_dot_product[0] / cert.rhs_dot_product[1]},
                    ["increase_atp_yield_or_add_atp_producing_step", "add_missing_route_from_feedstock_to_product",
                     "regenerate_cofactors_within_network", "check_charge_and_proton_balance_of_route"],
                )
            diag = diagnose_infeasible(model, lock, asm.prod_ex, asm.atpm, asm.ngam + asm.gam * lock.mu_min)
            raise _CycleFailure("Simulate", [reason], rss, cert=cert, rung=2, diagnosis=diag)
        flux = lp["flux"]
        v_prod = float(lp["objective"])
        resid = exact_residual(model, flux)
        if v_prod <= PROD_EPS:
            raise _CycleFailure(
                "Simulate", [f"Product flux is {v_prod:.3g}: the network cannot produce {lock.product} from {lock.feedstock}"],
                _rss("VACUOUS_PRODUCTION", [asm.prod_ex], {"v_prod_max": v_prod},
                     ["connect_feedstock_to_product", "include_every_intermediate_reaction"]), rung=2,
            )
        if envelope_ceiling is not None and v_prod > envelope_ceiling * (1 + 1e-6) + 1e-9:
            raise _CycleFailure(
                "Simulate",
                [f"Product flux {v_prod:.4g} exceeds the sealed supply-envelope ceiling {envelope_ceiling:.4g}"],
                _rss("SUPPLY_ENVELOPE_EXCEEDED", [asm.prod_ex], {"v_prod": v_prod, "envelope": envelope_ceiling},
                     ["recheck_energy_and_redox_accounting"]), rung=2,
            )

        # Thermodynamics (MDF at pinned cofactor ratios) over the flux-carrying reactions
        mdf = mdf_analysis(table, flux, ratio_pins=asm.ratio_pins)
        if mdf["status"] == "UNAVAILABLE":
            miss = mdf.get("missing_dg0", [])
            raise _CycleFailure(
                "Simulate", [f"Thermodynamics unavailable: {mdf['reason']} {miss}"],
                _rss("MISSING_DG0", list(miss), {"n_missing": float(len(miss))}, ["supply_dg0_prime_for_every_listed_reaction"]), rung=2,
                repairable=True,
            )
        if mdf["status"] != "OPTIMAL" or mdf["mdf_kj_mol"] is None or mdf["mdf_kj_mol"] <= 1e-6:
            cert = MdfBottleneckShadowCertificate(
                mdf_kj_mol=float(mdf["mdf_kj_mol"] if mdf.get("mdf_kj_mol") is not None else -1.0),
                bottleneck_reactions=list(mdf.get("bottleneck_reactions", [])),
                shadow_prices=dict(mdf.get("shadow_prices", {})),
                pinned_cofactors=list(mdf.get("pinned_ratios", [])),
                detail=(
                    str(mdf.get("reason"))  # G8: MDF_SUPPORT_DISCONTINUITY names the band reactions and both MDF values
                    if mdf.get("status") == "MDF_SUPPORT_DISCONTINUITY"
                    else f"MDF {mdf.get('mdf_kj_mol')} kJ/mol <= 0 at pinned cofactor ratios and concentration bounds"
                ),
            )
            raise _CycleFailure(
                "Simulate", [cert.detail],
                transduce_certificate_to_rss(cert), cert=cert, rung=3,
            )

        # Differential parity: Python HiGHS oracle vs compiled Rust runtime across 32 deterministic points
        # sweep only the feasible domain: from the minimum uptake that still satisfies every lock up to the ceiling
        min_up = solve_lp(model, {asm.feed_ex: 1.0}, maximize=True)  # v_feed <= 0, so max v_feed = least uptake
        u_floor = -float(min_up["objective"]) if min_up["status"] == "OPTIMAL" else lock.uptake_max
        lo_u = min(lock.uptake_max, u_floor * 1.001 + 1e-6)

        def _lp_for(u: float) -> dict[str, Any]:
            return to_native_problem(model.with_bounds({asm.feed_ex: (-u, 0.0)}), {asm.prod_ex: 1.0}, True)

        def oracle_fn(u: float) -> float:
            r = solve_lp(model.with_bounds({asm.feed_ex: (-u, 0.0)}), {asm.prod_ex: 1.0}, True)
            return float(r["objective"]) if r["status"] == "OPTIMAL" else float("nan")

        def runtime_fn(u: float) -> float:
            r = solve_lp_batch_native([_lp_for(u)])["results"][0]
            if r["status"] != "OPTIMAL" or r["objective"] is None:
                raise NativeRuntimeUnavailable(f"Rust runtime returned status {r['status']} at uptake {u:.4g}")
            return float(r["objective"])

        try:
            parity = run_32pt_parity_check("CONIC_LP_FLUX", oracle_fn, runtime_fn, lo=lo_u, hi=lock.uptake_max, tol=1e-5 * max(1.0, v_prod))
        except NativeRuntimeUnavailable as exc:
            raise PipelineError(exc.code, str(exc), exc.hint) from exc
        if not parity.passed or parity.max_abs_err != parity.max_abs_err:
            raise PipelineError(
                "PARITY_MISMATCH",
                f"Python oracle and Rust runtime disagree (max |err| = {parity.max_abs_err:.3g} over 32 points)",
                "This indicates a solver discrepancy; the run is not certified.",
            )

        pareto = self._pareto(model, asm, lock)
        self._step(
            "Simulate", "proof",
            f"max {lock.product} flux {v_prod:.4g} mmol/gDW/h; exact |S·v| residual {resid:.2e}; MDF {mdf['mdf_kj_mol']:.3g} kJ/mol; "
            f"Rust/Python parity 32/32 (max err {parity.max_abs_err:.1e}); Pareto {len(pareto)} pts", c,
        )

        # ------------------------------------------------------------------------------ Evaluate
        self._step("Evaluate", "active", "Evaluating the eight frozen epistemic gates", c)
        het = {r.rxn_id: flux.get(r.rxn_id, 0.0) for r in table.reactions if r.is_heterologous}
        receipt_body = {
            "init_lock": init_seal, "bioir_seal": bioir.bioir_seal, "system_ir_seal": sys_seal,
            "v_prod_max": round(v_prod, 9), "exact_residual": resid, "mdf_kj_mol": round(mdf["mdf_kj_mol"], 9),
            "parity_seal": parity.seal_hex, "flux_digest": seal_jcs(SealTag.SIMULATION_RESULT, {k: round(v, 9) for k, v in sorted(flux.items())}),
        }
        receipt = seal_jcs(SealTag.VERIFICATION_RECEIPT, receipt_body)
        feed_lb = model.lb[model.col(asm.feed_ex)]
        atpm_lb = model.lb[model.col(asm.atpm)]
        report = evaluate_all_epistemic_gates(
            {
                "lock_feed_max": lock.uptake_max, "ver_feed_max": -feed_lb,
                "lock_mu_min": lock.mu_min, "ver_mu_min": (atpm_lb - ngam) / gam if gam > 0 else lock.mu_min,
                "lock_prod_min": lock.prod_min, "ver_prod_min": model.lb[model.col(asm.prod_ex)],
                "cofactors_pinned": bool(asm.ratio_pins) and not any(
                    r.is_exchange and next(iter(r.stoichiometry)) in COFACTOR_SPECIES for r in table.reactions
                ),
                "polytope_nonempty": True, "is_tautology": v_prod <= PROD_EPS,
                "enforcement_ratio": 0.0,
                "pass3_ok": pass3.ok, "exact_residual": resid, "rho_conv": 1.0,
                "heterologous_fluxes": het,
                "proof_mode": "EXACT_Q_CONSERVATION", "certificate_seal": receipt,
                "cds_digest": sig, "seen_cds_digests": seen_sigs[:-1],
                "native_baseline_product_flux": float(native_product or 0.0), "achieved_product_flux": v_prod,
                "require_gain_over_baseline": lock.require_gain and native_product is not None,
            }
        )
        gain_enforced = lock.require_gain and native_product is not None
        outcome.gates = []
        for g in report.results:
            rec = {"gate": g.gate, "passed": g.passed, "detail": g.detail, "status": "PASS" if g.passed else "FAIL"}
            if g.gate == "Phi_nontrivial" and not gain_enforced:
                # the frozen gate is vacuous without require_gain: never present a non-check as a pass
                why = "lock.require_gain is false" if not lock.require_gain else "the sealed pack has no native baseline for this product"
                rec.update(status="NOT_REQUIRED", detail=f"NOT_REQUIRED ({why}); {g.detail}; gain over the host baseline was not demanded or checked")
            outcome.gates.append(rec)
        n_enforced = sum(1 for g in outcome.gates if g["status"] != "NOT_REQUIRED")
        if not report.all_passed:
            failed = [g for g in report.results if not g.passed]
            raise _CycleFailure(
                "Evaluate", [f"{g.gate}: {g.detail}" for g in failed],
                _rss("EPISTEMIC_GATE_FAILURE", [g.gate for g in failed], {}, ["repair_failed_gate_condition"]), rung=4,
            )

        # --------------------------------------------------------------- empirical assumptions gate (I-04)
        inferred = [a.model_dump(mode="json") for a in table.assumptions_ledger if a.source_tier == "LLM_INFERRED"]
        hybrid_payload: dict[str, Any] | None = None
        if hybrid_contract is not None:
            hybrid_payload = self._hybrid_stage(
                cycle, lock, hybrid_contract, bioir.bioir_seal, v_prod, pareto, outcome, has_growth_model=asm.gam > 0
            )
            inferred = [{**a, "group": "METABOLIC_PRIOR"} for a in inferred] + hybrid_prior_records(hybrid_contract)
        if inferred:
            digest = inferred_assumptions_digest(inferred)
            what = "assumption(s)" if hybrid_contract is not None else "LLM-inferred assumption(s)"
            if control.approve_all or digest in control.approved_digests:
                outcome.assumption_approval = {"digest": digest, "by": "cli_flag" if control.approve_all else "user_digest"}
                self._step("Evaluate", "completed", f"{what.replace('(s)', 's').capitalize()} approved (digest {digest[:12]})", c)
            else:
                self._step("Evaluate", "warning", f"Paused: {len(inferred)} {what} need explicit approval (digest {digest[:12]})", c)
                raise RunInterrupted("awaiting_assumptions", {"cycle": cycle, "digest": digest, "assumptions": inferred})

        # ------------------------------------------------------------------------ certified outcome
        outcome.verdict = AbsorbingVerdict.CERTIFIED_FEASIBLE.value
        outcome.exit_code = int(VERDICT_EXIT_CODE[AbsorbingVerdict.CERTIFIED_FEASIBLE])
        outcome.pathway_name, outcome.rationale = proposal.pathway_name, proposal.rationale
        outcome.system_ir, outcome.system_ir_seal = sys_ir, sys_seal
        outcome.flux = {k: v for k, v in flux.items() if abs(v) > 1e-9}
        outcome.product_flux = v_prod
        outcome.mdf = mdf
        outcome.parity = {
            "archetype": parity.archetype, "n_points": parity.n_points, "max_abs_err": parity.max_abs_err,
            "passed": parity.passed, "seal": parity.seal_hex,
        }
        outcome.pareto = pareto
        outcome.receipts = {
            "init_lock (0x07)": init_seal, "bioir (0x01)": bioir.bioir_seal or "", "system_ir (0x02)": sys_seal,
            "verification_receipt (0x03)": receipt, "parity_report (0x05)": parity.seal_hex,
        }
        outcome.assumptions = [a.model_dump(mode="json") for a in table.assumptions_ledger]
        if hybrid_payload is not None:
            outcome.hybrid = hybrid_payload
            outcome.receipts.update(hybrid_payload["receipts"])
        feed_up = -flux.get(asm.feed_ex, 0.0)
        outcome.verified_facts = [
            f"Exact rational conservation E·S=0 (elements + charge) holds for all {n_int} internal reactions (Pass-3, BioIR seal `{bioir.bioir_seal}`).",
            "No thermodynamically infeasible cycle (TIC) and no energy-generating cycle (EGC) with all feedstock exchange closed (exact per-reaction test).",
            f"Under INIT_LOCK (uptake ≤ {lock.uptake_max} mmol/gDW/h, mu_min = {lock.mu_min} h⁻¹ via ATP-demand proxy ≥ {model.lb[model.col(asm.atpm)]:.4g} mmol ATP/gDW/h) "
            f"the maximum {lock.product} flux is **{v_prod:.6g} mmol/gDW/h** at feedstock uptake {feed_up:.6g} (HiGHS LP, exact |S·v| residual {resid:.2e}).",
            f"Python HiGHS oracle and compiled Rust runtime agree on 32 deterministic uptake points (max |Δ| = {parity.max_abs_err:.2e}; parity seal `{parity.seal_hex}`).",
            f"{n_enforced} of {len(outcome.gates)} epistemic gates were enforced and all passed: "
            + ", ".join(g["gate"] for g in outcome.gates if g["status"] != "NOT_REQUIRED") + "."
            + "".join(f" {g['gate']} is NOT_REQUIRED for this lock (no gain over the host baseline was demanded)." for g in outcome.gates if g["status"] == "NOT_REQUIRED"),
        ]
        outcome.conditional_facts = [
            f"Thermodynamic driving force MDF = **{mdf['mdf_kj_mol']:.4g} kJ/mol** over {mdf['n_active_reactions']} flux-carrying reactions at pinned cofactor ratios "
            f"({', '.join(mdf['pinned_ratios']) or 'none present'}). **Conditional**: ΔG°′ values are LLM-inferred, unsealed assumptions (see ledger).",
        ]
        if envelope_ceiling is not None:
            outcome.verified_facts.append(
                f"Product flux {v_prod:.6g} ≤ sealed supply-envelope ceiling {envelope_ceiling:.6g} (DATA_PACKS.lock 0x24)."
            )
        if native_product is not None:
            outcome.conditional_facts.append(
                f"Native baseline {lock.product} flux in the sealed prototype pack is {native_product}; verified maximum {v_prod:.6g} "
                f"({'above' if v_prod > native_product + 1e-6 else 'not above'} baseline)."
            )
        outcome.exploratory_notes = self._exploratory_notes(table, flux, mdf, asm, lock, v_prod)
        self._step("Evaluate", "proof", f"CERTIFIED_FEASIBLE: {n_enforced}/{len(outcome.gates)} gates enforced and passed"
            + "".join(f" ({g['gate']} NOT_REQUIRED)" for g in outcome.gates if g["status"] == "NOT_REQUIRED")
            + f"; verification receipt {receipt[:12]}", c)

    # ------------------------------------------------------------------------------------- hybrid stage
    def _hybrid_stage(
        self,
        cycle: int,
        lock: RunLock,
        contract: HybridCouplingContract,
        bioir_seal: str | None,
        v_prod: float,
        pareto: list[dict[str, float]],
        outcome: RunOutcome,
        has_growth_model: bool = True,
    ) -> dict[str, Any]:
        """Levels 1-4 over the optional process-engineering coupling, at the certified operating point (mu_min, peak flux).

        Returns the hybrid payload on PASS; raises `_HybridTerminal` for certified infeasibility or a fail-closed result.
        """
        c = cycle + 1
        mu = float(lock.mu_min)
        self._step("Integrate", "active", f"Verifying {len(contract.port_bridges)} port bridge(s) in exact Q^7 and wiring {contract.domain.value}", c, "PORT BRIDGE")
        pts = [{"v_prod": v_prod, "mu": mu}]
        extra = [p for p in pareto if p["mu"] >= mu - 1e-12 and p["v_prod"] > 0 and abs(p["mu"] - mu) > 1e-9]
        if extra:
            step = max(1, len(extra) // 3)
            pts += [{"v_prod": p["v_prod"], "mu": p["mu"]} for p in extra[::step][:3]]
        gate: HybridGateOutcome = run_hybrid_consistency_gates(contract, bioir_seal, v_prod, mu, pts, has_growth_model=has_growth_model)
        op_point = {"v_prod": v_prod, "mu": mu}
        by_level = {lv.level: lv for lv in gate.levels}
        sub_for = {1: ("Integrate", "PORT BRIDGE"), 2: ("Integrate", "PORT BRIDGE"), 3: ("Simulate", "COUPLED SIM"), 4: ("Evaluate", "PROCESS CHECK")}
        for lv in gate.levels:
            stg, sub = sub_for[lv.level]
            self._step(stg, "proof" if lv.passed else "warning", f"Hybrid L{lv.level} {lv.name}: {lv.detail}", c, sub)
        if gate.status == "INFEASIBLE" and gate.certificate is not None and gate.ir is not None:
            cert = gate.certificate
            payload = self._hybrid_payload(contract, gate, status="INFEASIBLE")
            payload["operating_point"] = op_point
            payload["certificate"] = cert.model_dump(mode="json")
            payload["certificate_seal"] = cert.seal()
            payload["receipts"] = {**payload["receipts"], "hybrid_certificate (0x44)": cert.seal()}
            raise _HybridTerminal(
                AbsorbingVerdict.DEFINITIVE_INFEASIBILITY_CERTIFIED.value, payload,
                f"{cert.origin.value}: {cert.detail}",
            )
        if gate.status != "PASS" or gate.ir is None:
            payload = self._hybrid_payload(contract, gate, status="INCONCLUSIVE")
            payload["operating_point"] = op_point
            raise _HybridTerminal(
                AbsorbingVerdict.INCONCLUSIVE_UNVERIFIED.value, payload,
                gate.reason or (by_level[max(by_level)].detail if by_level else "hybrid gate inconclusive"),
            )
        payload = self._hybrid_payload(contract, gate, status="PASS")
        payload["operating_point"] = op_point
        self._step(
            "Simulate", "proof",
            f"Coupled process system certified: parity {gate.parity.n_points if gate.parity else 0}/32 (seal {payload['parity_seal'][:12]}); "
            f"{len(gate.pareto.get('points', []))} joint Pareto point(s); hybrid IR {payload['ir_seal'][:12]}", c, "COUPLED SIM",
        )
        return payload

    @staticmethod
    def _hybrid_payload(contract: HybridCouplingContract, gate: HybridGateOutcome, status: str) -> dict[str, Any]:
        ir = gate.ir
        payload: dict[str, Any] = {
            "status": status, "domain": contract.domain.value, "coupling_mode": contract.coupling_mode.value,
            "contract": contract.model_dump(mode="json"), "contract_seal": contract.contract_seal,
            "levels": [lv.as_dict() for lv in gate.levels], "reason": gate.reason,
            **({"reason_code": gate.reason_code} if gate.reason_code else {}),
            **({"chassis_guard": gate.chassis_guard} if gate.chassis_guard else {}),
            "n_bridges": len(contract.port_bridges), "n_equations": len(contract.equations),
            "priors": hybrid_prior_records(contract), "receipts": {"hybrid_contract (0x40)": contract.contract_seal or ""},
        }
        if ir is not None:
            payload.update(
                ir=ir.model_dump(mode="json"), ir_seal=ir.hybrid_ir_seal, n_cyclic_sccs=ir.n_cyclic_sccs,
                tear_variables=list(ir.tear_variables), n_blocks=len(ir.scc_blocks),
            )
            payload["receipts"]["hybrid_system_ir (0x41)"] = ir.hybrid_ir_seal or ""
        if gate.parity is not None:
            payload["parity"] = gate.parity.model_dump(mode="json")
            payload["parity_seal"] = gate.parity.seal_hex
            payload["receipts"]["hybrid_parity (0x42)"] = gate.parity.seal_hex
        if gate.enclosure is not None:
            payload["root_enclosure"] = gate.enclosure.model_dump(mode="json")
            payload["root_enclosure_seal"] = gate.enclosure.seal_hex
            payload["receipts"]["hybrid_root_enclosure (0x49)"] = gate.enclosure.seal_hex
        if gate.nominal is not None:
            payload["nominal"] = {
                "values": {k: float(f"{v:.9g}") for k, v in gate.nominal.values.items()},
                "constraints": gate.nominal_constraints,
                "max_residual": gate.nominal.max_residual,
            }
        if status == "PASS":
            payload["design"] = {
                "hardware": {k: float(f"{v:.9g}") for k, v in gate.design_hardware.items()},
                "values": {k: float(f"{v:.9g}") for k, v in gate.design_values.items()},
                "constraints": gate.design_constraints,
            }
            payload["pareto"] = gate.pareto
            sim = seal_jcs(SealTag.HYBRID_SIM_RESULT, {"design": payload["design"], "pareto": gate.pareto, "nominal": payload.get("nominal")})
            payload["sim_result_seal"] = sim
            payload["receipts"]["hybrid_sim_result (0x45)"] = sim
        return payload

    def _finish_hybrid_terminal(self, ht: _HybridTerminal, outcome: RunOutcome, cycle: int, cost_usd: float) -> None:
        """Record a hybrid terminal verdict. Only a certified-infeasible run keeps its BioIR (provenance; never archive admission)."""
        outcome.verdict = ht.verdict
        outcome.exit_code = int(VERDICT_EXIT_CODE[AbsorbingVerdict(ht.verdict)])
        outcome.hybrid = ht.payload
        outcome.stop_reason = ht.reason
        cert = ht.payload.get("certificate")
        if cert is not None:
            outcome.refutations.append({
                "cycle": cycle + 1, "cert_type": cert["cert_type"], "seal": ht.payload["certificate_seal"], "detail": cert["detail"],
                "origin": _ORIGIN_BADGE.get(cert["origin"], "INTERFACE"), "origin_class": cert["origin"],
            })
            outcome.receipts = dict(ht.payload["receipts"])
        outcome.cycle_log.append({
            "cycle": cycle + 1, "status": "HYBRID_INFEASIBLE" if cert is not None else "HYBRID_INCONCLUSIVE", "stage": "Evaluate",
            "reasons": [ht.reason[:600]], "cost_usd": round(cost_usd, 6),
        })
        if cert is None:  # inconclusive: nothing was certified about the metabolic side that an offline audit would need
            outcome.bioir = None
        # G14: a *certified* infeasible run keeps its verified BioIR so `model/bioir.json` is sealed beside the certificate (offline
        # audit gets the full provenance record). It still never enters archive admission: that is decided by the verdict.
        self._step("Evaluate", "warning" if cert is None else "proof", f"Hybrid verdict {ht.verdict}: {ht.reason}", cycle + 1, "PROCESS CHECK")

    # ------------------------------------------------------------------------------------- helpers
    def _pareto(self, model: Any, asm: _Assembled, lock: RunLock, n: int = 8) -> list[dict[str, float]]:
        if asm.gam <= 0:
            return []
        # identical constraint set to /probe (operating_point_model): the frontier's upper mu IS the probe's feasibility boundary
        mu_max = max_growth_rate(model, asm.feed_ex, lock.uptake_max, asm.atpm, asm.ngam, asm.gam)
        if mu_max is None:
            return []
        pts: list[dict[str, float]] = []
        for k in range(n):
            mu = mu_max * k / (n - 1)
            if k == n - 1:
                mu = mu_max * (1.0 - 1e-9)  # numerically interior: the exact endpoint sits on the infeasibility boundary
            pm = operating_point_model(model, asm.feed_ex, lock.uptake_max, asm.atpm, asm.ngam, asm.gam, mu)
            r = solve_lp(pm, {asm.prod_ex: 1.0}, maximize=True)
            if r["status"] == "OPTIMAL":
                pts.append({"mu": round(mu, 9), "v_prod": round(float(r["objective"]), 6), "atp_demand": round(asm.ngam + asm.gam * mu, 6)})
        return pts

    @staticmethod
    def _exploratory_notes(table: FrozenBioSymbolTable, flux: dict[str, float], mdf: dict[str, Any], asm: _Assembled, lock: RunLock, v_prod: float) -> list[str]:
        notes: list[str] = []
        bn = mdf.get("bottleneck_reactions") or []
        if bn:
            shadows = mdf.get("shadow_prices", {})
            top = sorted(bn, key=lambda r: -shadows.get(r, 0.0))[:3]
            notes.append(f"Thermodynamic bottleneck reaction(s) at the MDF optimum: {', '.join(top)} — candidates for enzyme/cofactor engineering.")
        atp_yield = flux.get(asm.atpm, 0.0)
        notes.append(f"At maximum {lock.product} flux the ATP-maintenance sink carries {atp_yield:.4g} mmol/gDW/h; slack above the locked demand indicates growth headroom.")
        unused = [r.rxn_id for r in table.reactions if not r.is_exchange and abs(flux.get(r.rxn_id, 0.0)) <= 1e-9 and r.rxn_id != asm.atpm]
        if unused:
            notes.append(f"Proposed reactions carrying zero flux at the optimum (candidates for pruning): {', '.join(unused)}.")
        notes.append("Sweep feedstock uptake and mu_min with `/probe` to map the production envelope on the compiled model.")
        return notes
