"""Live run orchestration for the web workspace: readiness checks, background execution, honest artifacts.

A run executes the real `LiveVerificationPipeline` on a worker thread while SSE v2.0 events stream to
the browser. Failures end in an explicit `run_failed` terminal event; nothing is ever fabricated.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from biofax_agent.control.deepseek_provider import (
    DeepSeekLiveProvider,
    load_deepseek_pricing,
    load_deepseek_roles,
)
from biofax_agent.control.live_pipeline import (
    LiveVerificationPipeline,
    PipelineError,
    RunControl,
    RunInterrupted,
    RunLock,
    RunOutcome,
)
from biofax_agent.control.llm_two_stage import LLMProvider, ProviderError
from biofax_agent.data_packs.loader import DataPackLoader
from biofax_agent.data_packs.registry import BUNDLED_PACKS_DIR
from biofax_agent.docs_writer.hybrid_docs import (
    HYBRID_DOSSIER_RECEIPT,
    hybrid_dossier_seal,
    hybrid_dossier_sections,
    results_view,
    write_hybrid_tech_spec,
)
from biofax_agent.docs_writer.metabolic_spec import write_metabolic_spec
from biofax_agent.docs_writer.pathway_dossier import inline_code, write_pathway_dossier
from biofax_agent.docs_writer.progress_log import append_progress_log
from biofax_agent.governance.budget_governor import BudgetGovernor, worst_case_spend_note
from biofax_agent.schemas.errors import PreflightRefusalError
from biofax_agent.service.audit import RESULTS_FILE, seal_billing_state, seal_results_bytes
from biofax_agent.service.sse_v2 import SSEEventBroker
from biofax_agent.sim.native_runtime import native_status
from biofax_agent.storage.manifest import RunManifest
from biofax_agent.storage.state_db import StateDB

log = logging.getLogger("biofax.run")
SUPPORTED_PROVIDERS = ("deepseek",)
RUN_ARTIFACTS = (
    "state.db", "state.db-wal", "state.db-shm", "PATHWAY_DOSSIER.md", "METABOLIC_SPEC.md",
    "PROGRESS_LOG.md", "run_manifest.json", "run_results.json", "model", "sim_archive", "HYBRID_TECH_SPEC.md",
)


@dataclass
class LiveConfig:
    """Provider / pricing / pack wiring for live runs (what `biofax serve` was started with)."""

    provider: str | None = None
    pricing_path: Path | None = None
    packs_dir: Path | None = None
    provider_factory: Callable[[BudgetGovernor], LLMProvider] | None = None  # injection seam for offline tests
    _loader: DataPackLoader | None = None

    @staticmethod
    def resolve_packs_dir(packs: Path | None) -> Path:
        if packs is None:
            return BUNDLED_PACKS_DIR
        packs = Path(packs)
        if (packs / "DATA_PACKS.lock").exists():
            return packs
        if (packs / "bundled" / "DATA_PACKS.lock").exists():
            return packs / "bundled"
        return packs

    def loader(self) -> DataPackLoader:
        if self._loader is None:
            self._loader = DataPackLoader(self.resolve_packs_dir(self.packs_dir))
        return self._loader

    def make_factory(self) -> Callable[[BudgetGovernor], LLMProvider]:
        if self.provider_factory is not None:
            return self.provider_factory
        if self.provider not in SUPPORTED_PROVIDERS:
            raise ProviderError(
                "PROVIDER_NOT_CONFIGURED" if not self.provider else "PROVIDER_UNSUPPORTED",
                f"No supported live provider is configured (got {self.provider!r}).",
                "Start the server with `biofax serve --provider deepseek` (pricing ships with the package; override with --pricing or BIOFAX_PRICING_FILE).",
            )
        pricing = self.pricing_path
        return lambda gov: DeepSeekLiveProvider(budget=gov, pricing_path=pricing)  # type: ignore[return-value]

    def readiness(self) -> dict[str, Any]:
        """Non-raising readiness report (every blocking reason, with an actionable hint)."""
        reasons: list[dict[str, str]] = []
        if self.provider_factory is None:
            if not self.provider:
                reasons.append({"code": "PROVIDER_NOT_CONFIGURED", "message": "No live provider configured.",
                                "hint": "Start with `biofax serve --provider deepseek` (pricing ships with the package)."})
            elif self.provider not in SUPPORTED_PROVIDERS:
                reasons.append({"code": "PROVIDER_UNSUPPORTED", "message": f"Provider '{self.provider}' is not supported.",
                                "hint": f"Supported: {', '.join(SUPPORTED_PROVIDERS)}."})
            else:
                try:
                    load_deepseek_pricing(self.pricing_path)
                    load_deepseek_roles(self.pricing_path)
                except (OSError, ValueError, KeyError, ProviderError) as exc:
                    reasons.append({"code": "PRICING_INVALID", "message": f"pricing.json unusable: {exc}",
                                    "hint": "Pass a valid --pricing file (or set BIOFAX_PRICING_FILE); the default is the pricing.json shipped inside the package."})
                if not os.environ.get("DEEPSEEK_API_KEY"):
                    reasons.append({"code": "PROVIDER_API_KEY_MISSING", "message": "DEEPSEEK_API_KEY is not set.",
                                    "hint": "Export DEEPSEEK_API_KEY and restart; no placeholder output is ever substituted."})
        try:
            self.loader()
        except Exception as exc:  # SealingError, OSError, ValueError: explicit, never swallowed silently
            reasons.append({"code": "DATA_PACKS_INVALID", "message": f"Data packs failed BLAKE3 verification: {exc}",
                            "hint": "Pass --packs pointing at a directory containing a valid DATA_PACKS.lock."})
        nat = native_status()
        if not nat["available"]:
            reasons.append({"code": "NATIVE_RUNTIME_UNAVAILABLE", "message": nat["detail"], "hint": nat["hint"]})
        return {
            "ready": not reasons,
            "provider": self.provider or ("injected" if self.provider_factory else None),
            "native_runtime": nat,
            "reasons": reasons,
        }


CERT_SCOPE_PATHWAY_ONLY = "PATHWAY_ONLY_CHASSIS_UNCHECKED"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def archive_previous_run(pdir: Path) -> None:
    """Move the previous run's artifacts aside so each run has a fresh, internally consistent workspace."""
    existing = [n for n in RUN_ARTIFACTS if (pdir / n).exists()]
    if not existing:
        return
    prev = "previous"
    try:
        prev = json.loads((pdir / "run_manifest.json").read_text(encoding="utf-8")).get("run_id", "previous")
    except (OSError, ValueError):
        pass
    dest = pdir / "archive" / f"{prev}_{int(time.time())}"
    dest.mkdir(parents=True, exist_ok=True)
    for n in existing:
        shutil.move(str(pdir / n), str(dest / n))


# --------------------------------------------------------------------------- artifact rendering
def _ledger_lines(outcome: RunOutcome) -> list[str]:
    return [f"`{a['key']}` = `{a['value_jcs']}` — source tier **{a['source_tier']}**" for a in outcome.assumptions]


def _flux_table(outcome: RunOutcome) -> list[str]:
    rows = ["| Reaction | Flux (mmol/gDW/h) |", "|---|---:|"]
    rows += [f"| `{k}` | {v:.6g} |" for k, v in sorted(outcome.flux.items())]
    return rows


def render_dossier(run_id: str, outcome: RunOutcome, pdir: Path, loader: DataPackLoader) -> tuple[Path, str]:
    lock = outcome.lock
    facts = list(outcome.verified_facts)
    if facts:
        facts[0] += " $$E \\cdot S_{\\text{int}} = 0$$"
    sections: list[tuple[str, list[str]]] = [
        ("Directive & Locked Requirements (INIT_LOCK)", [
            f"Directive: {inline_code(lock['directive'])}",
            f"Feedstock `{lock['feedstock']}` (uptake ≤ {lock['uptake_max']} mmol/gDW/h) → product `{lock['product']}`; "
            f"mu_min = {lock['mu_min']} h⁻¹ (ATP-demand growth proxy); minimum product flux {lock['prod_min']}.",
        ]),
    ]
    if outcome.conditional_facts:
        sections.append(("Conditional Results (assumption-dependent, NOT machine-certified)", list(outcome.conditional_facts)))
    if outcome.verdict == "CERTIFIED_FEASIBLE":
        sections.append(("Verified Network", [
            f"Pathway: **{outcome.pathway_name}** — {outcome.rationale}",
            f"{len(outcome.flux)} reactions carry flux at the optimum.",
            *_flux_table(outcome),
        ]))
        sections.append(("Epistemic Gates", [f"`{g['gate']}`: {g.get('status') or ('PASS' if g['passed'] else 'FAIL')} — {g['detail']}" for g in outcome.gates]))
        sections.append(("Assumptions Ledger", _ledger_lines(outcome)))
    if outcome.hybrid is not None:  # hybrid mode only: sealed hybrid sections live inside the 0x16 body
        sections.extend(hybrid_dossier_sections(outcome.hybrid))
    if outcome.global_bound.get("certificate"):
        gbd = outcome.global_bound
        cert = gbd["certificate"]
        terms = ", ".join(f"`{k}`: {v[0]}/{v[1]}" for k, v in sorted(cert["dual_ray"].items()))
        sections.append(("Global Infeasibility Proof (exact rational Farkas certificate)", [
            gbd["detail"],
            f"Farkas ray y >= 0 with y^T A >= 0 and y^T b = {cert['rhs_dot_product'][0]}/{cert['rhs_dot_product'][1]} < 0, "
            f"verified exactly over the rationals by the frozen verifier; certificate seal `{gbd['certificate_seal']}` (0x20).",
            f"Support ({len(cert['support_constraints'])} constraints): {terms}",
            "No LLM was consulted and no money was spent: the proof is candidate-independent (every reaction in the sealed superset "
            "is relaxed to reversible and unbounded).",
        ]))
    sections.append(("CEGIS History", [
        f"Cycle {c['cycle']}: **{c['status']}** at {c['stage']}" + (f" — {c['reasons'][0]}" if c["reasons"] else "") + f" (${c['cost_usd']:.5f})"
        for c in outcome.cycle_log
    ] or [outcome.stop_reason or "No cycle completed."]))
    if outcome.refutations:
        sections.append(("Refutation Ledger (NEGATIVE_CONSTRAINT_ONLY)", [
            f"Cycle {r['cycle']}: `{r['cert_type']}` sealed `{r['seal']}`" for r in outcome.refutations
        ]))
    sections.append(("Billing (BudgetGovernor, hash-chained)", [
        f"Settled spend ${outcome.spent_usd:.6f} of hard cap ${outcome.cap_usd:.2f}; tokens prompt={outcome.tokens.get('prompt', 0)}, "
        f"cached={outcome.tokens.get('cached', 0)}, completion={outcome.tokens.get('completion', 0)}.",
    ]))
    if outcome.verdict == "CERTIFIED_FEASIBLE":
        sections.append(("Certification Scope", [
            f"Scope: `{CERT_SCOPE_PATHWAY_ONLY}` — the proposed pathway block was verified (exact conservation, flux feasibility, MDF, "
            "32-point parity); the chassis is represented only by its sealed energy / cofactor / baseline pack, NOT by a genome-scale "
            "reaction table, so presence of these reactions in the host genome is unchecked.",
        ]))
    sections.append(("Scope Statement", [
        "Verification covers the LLM-proposed core network plus deterministic boundary reactions; the bundled prototype pack carries no "
        "genome-scale reaction table, so reaction presence in the host genome is not cross-checked. Growth is an ATP-demand proxy.",
    ]))
    return write_pathway_dossier(
        workspace=pdir,
        run_id=run_id,
        chassis_profile=lock["chassis_profile"],
        init_lock_seal=outcome.init_lock_seal,
        data_packs_seal=outcome.data_packs_seal,
        verdict=outcome.verdict,
        certified_facts=facts,
        receipts=outcome.receipts or None,
        sections=sections,
    )


def spec_findings(results: dict[str, Any]) -> list[str]:
    out = [
        f"Verdict **{results['verdict']}** after {results['cycles']} CEGIS cycle(s); settled spend ${results['spent_usd']:.6f}.",
    ]
    if results.get("product_flux"):
        out.append(f"Maximum verified product flux: {results['product_flux']:.6g} mmol/gDW/h.")
    if results.get("mdf", {}).get("mdf_kj_mol") is not None:
        out.append(f"MDF at pinned cofactor ratios: {results['mdf']['mdf_kj_mol']:.4g} kJ/mol (conditional on LLM-inferred ΔG°′).")
        sens = results["mdf"].get("support_sensitivity") or {}
        if sens:
            out.append(
                f"MDF activity cut-off |flux| > {results['mdf'].get('min_flux'):g} (declared, sealed); support sensitivity: {sens.get('status')}"
                + (f" ({sens.get('n_band_reactions')} reaction(s) in the band, extended MDF {sens.get('mdf_extended_kj_mol'):.4g} kJ/mol)" if sens.get("n_band_reactions") and sens.get("mdf_extended_kj_mol") is not None else "")
                + "."
            )
    if results.get("pareto"):
        pts = results["pareto"]
        out.append(f"Production–growth frontier: {pts[0]['v_prod']:.4g} mmol/gDW/h at mu=0 down to {pts[-1]['v_prod']:.4g} at mu={pts[-1]['mu']:.3g} h⁻¹.")
    for c in results.get("cycle_log", []):
        if c["status"] == "REFUTED":
            out.append(f"Cycle {c['cycle']} candidate refuted at {c['stage']}: {c['reasons'][0] if c['reasons'] else ''}")
    return out


def write_artifacts(pdir: Path, run_id: str, outcome: RunOutcome, loader: DataPackLoader) -> dict[str, Any]:
    (pdir / "model").mkdir(exist_ok=True)
    bioir_seal = None
    hybrid_infeasible = outcome.hybrid is not None and outcome.hybrid.get("status") == "INFEASIBLE" and outcome.verdict == "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    if outcome.bioir is not None and (outcome.verdict == "CERTIFIED_FEASIBLE" or hybrid_infeasible):
        (pdir / "model" / "bioir.json").write_text(
            json.dumps(outcome.bioir.model_dump(mode="json"), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        bioir_seal = outcome.bioir.bioir_seal
    if outcome.system_ir is not None and outcome.verdict == "CERTIFIED_FEASIBLE":
        (pdir / "model" / "system_ir.json").write_text(
            json.dumps(outcome.system_ir.model_dump(mode="json"), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    if outcome.hybrid is not None:
        hy = outcome.hybrid
        (pdir / "model" / "hybrid_contract.json").write_text(json.dumps(hy["contract"], indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if hy.get("ir"):
            (pdir / "model" / "hybrid_ir.json").write_text(json.dumps(hy["ir"], indent=2, sort_keys=True) + "\n", encoding="utf-8")
        outcome.receipts = {**outcome.receipts, **hy.get("receipts", {}), HYBRID_DOSSIER_RECEIPT: hybrid_dossier_seal(hy)}
    results = {
        "run_id": run_id, "verdict": outcome.verdict, "certification_scope": CERT_SCOPE_PATHWAY_ONLY, "exit_code": outcome.exit_code, "cycles": outcome.cycles,
        "spent_usd": outcome.spent_usd, "cap_usd": outcome.cap_usd, "lock": outcome.lock, "tokens": outcome.tokens,
        "product_flux": outcome.product_flux, "flux": outcome.flux, "mdf": outcome.mdf, "parity": outcome.parity,
        "pareto": outcome.pareto, "gates": outcome.gates, "cycle_log": outcome.cycle_log,
        "refutations": outcome.refutations, "stop_reason": outcome.stop_reason, "exploratory_notes": outcome.exploratory_notes,
        "global_bound": outcome.global_bound,
    }
    if outcome.hybrid is not None:  # key appears ONLY in hybrid mode (default-off results are unchanged)
        results["hybrid"] = results_view(outcome.hybrid)
    _atomic_write_json(pdir / RESULTS_FILE, results)
    results_seal = seal_results_bytes((pdir / RESULTS_FILE).read_bytes())
    for c in outcome.cycle_log:
        append_progress_log(
            pdir, c["cycle"],
            f"{c['status']} at {c['stage']}" + (f": {c['reasons'][0]}" if c["reasons"] else "") + f" (${c['cost_usd']:.5f})",
        )
    append_progress_log(pdir, outcome.cycles, f"Run {run_id}: {outcome.verdict}; settled ${outcome.spent_usd:.6f} of ${outcome.cap_usd:.2f}")
    _, dossier_seal = render_dossier(run_id, outcome, pdir, loader)
    billing_rows, billing_head = seal_billing_state(pdir / "state.db") if (pdir / "state.db").exists() else (None, None)
    hyb = outcome.hybrid or {}
    RunManifest(
        run_id=run_id,
        chassis_profile=outcome.lock["chassis_profile"],
        init_lock_seal=outcome.init_lock_seal,
        data_packs_lock_seal=outcome.data_packs_seal,
        bioir_seal=bioir_seal,
        dossier_seal=dossier_seal,
        receipt_seals=outcome.receipts,
        results_seal=results_seal,
        billing_rows=billing_rows,
        billing_head_hash=billing_head,
        verdict=outcome.verdict,
        **({
            "hybrid_domain": hyb["domain"], "hybrid_coupling_mode": hyb["coupling_mode"], "hybrid_contract_seal": hyb["contract_seal"],
            "hybrid_ir_seal": hyb.get("ir_seal"), "hybrid_parity_seal": hyb.get("parity_seal"),
        } if outcome.hybrid is not None else {}),
    ).write_json(pdir / "run_manifest.json")
    if outcome.hybrid is not None:
        write_hybrid_tech_spec(pdir, run_id, results["hybrid"], (results["hybrid"].get("operating_point") or {}).get("v_prod"), outcome.lock.get("mu_min"))
    write_metabolic_spec(
        pdir, run_id, outcome.lock["chassis_profile"],
        exploratory_notes=outcome.exploratory_notes or ["No verified candidate: refine the directive or raise the budget and retry."],
        findings=spec_findings(results),
    )
    return {"dossier_seal": dossier_seal, "results": results}


# ---------------------------------------------------------------------------------- run manager
class RunState:
    def __init__(self, run_id: str, project_id: str) -> None:
        self.run_id, self.project_id = run_id, project_id
        self.status = "RUNNING"
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.result: dict[str, Any] = {}
        # live HUD snapshot (cycle / spend / reservation / stage): what GET /runs/{id} and a reloaded browser need mid-run
        self.telemetry: dict[str, Any] = {
            "cycle": 0, "max_cycles": 0, "spent_usd": 0.0, "reserved_usd": 0.0, "cap_usd": 0.0, "stage": "Understand",
            "status": "RUNNING", "event_count": 0,
            "started_at": time.time(),  # authoritative start of this run: a reloaded browser seeds its elapsed clock from it (R-06)
        }


def _ledger_spent(pdir: Path) -> float:
    """Settled spend straight from the run's hash-chained ledger (0.0 when there is none): the truth after any crash."""
    db_path = pdir / "state.db"
    if not db_path.exists():
        return 0.0
    try:
        with StateDB(db_path) as db:
            return float(db.billing_total_usd())
    except Exception:  # noqa: BLE001  (a locked / corrupt ledger must not mask the original failure)
        return 0.0


class RunManager:
    def __init__(
        self,
        projects_dir: Path,
        live: LiveConfig,
        broker: SSEEventBroker,
        update_meta: Callable[[str, Callable[[dict[str, Any]], None]], None],
        project_dir: Callable[[str], Path],
        on_certified: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self.live, self.broker = live, broker
        self._on_certified = on_certified
        self._update_meta, self._project_dir = update_meta, project_dir
        self._runs: dict[str, RunState] = {}
        self._active: dict[str, str] = {}
        self._lock = threading.Lock()

    def active_run(self, project_id: str) -> str | None:
        with self._lock:
            return self._active.get(project_id)

    def get(self, run_id: str) -> RunState | None:
        return self._runs.get(run_id)

    def is_running(self, run_id: str) -> bool:
        st = self._runs.get(run_id)
        return st is not None and not st.done.is_set()

    def request_stop(self, run_id: str) -> bool:
        """Cooperatively stop a live run at its next checkpoint boundary. False if the run is not live."""
        st = self._runs.get(run_id)
        if st is None or st.done.is_set():
            return False
        st.cancel.set()
        return True

    def start(
        self, project_id: str, run_id: str, lock: RunLock, *, resume: bool = False, approved: frozenset[str] = frozenset()
    ) -> RunState:
        pdir = self._project_dir(project_id)
        with self._lock:
            if project_id in self._active:
                raise RuntimeError("RUN_IN_PROGRESS")
            if not resume:
                archive_previous_run(pdir)
            state = RunState(run_id, project_id)
            self._runs[run_id] = state
            self._active[project_id] = run_id
        initial_spent, initial_cycle = 0.0, 0
        carried_logs: list[dict[str, Any]] = []
        if resume:  # a resumed run continues the same ledger: the HUD restarts at the restored spend / cycle, never at 0
            initial_spent = _ledger_spent(pdir)
            try:
                with StateDB(pdir / "state.db") as db:
                    cp = db.latest_checkpoint()
                st = ((cp or {}).get("payload") or {}).get("resume_state") or {}
                # a parked (already-paid) candidate belongs to cycle next_cycle + 1: the HUD resumes *on* that cycle, never one behind it
                initial_cycle = int(st.get("next_cycle", 0)) + (1 if st.get("pending") else 0)
            except Exception:  # noqa: BLE001
                initial_cycle = 0
        state.telemetry.update(cycle=initial_cycle, max_cycles=lock.max_cycles, spent_usd=round(initial_spent, 6), cap_usd=lock.budget_cap_usd)
        ev = self.broker.publish(run_id, "run_started", {"run_id": run_id, "project_id": project_id, "mode": "EXPLORE",
                                                         "cap_usd": lock.budget_cap_usd, "max_cycles": lock.max_cycles,
                                                         "cycle": initial_cycle, "spent_usd": round(initial_spent, 6), "reserved_usd": 0.0,
                                                         "resumed": resume, "started_at": state.telemetry["started_at"]})
        if ev is not None:
            state.telemetry["event_count"] = ev.event_id

        def begin(m: dict[str, Any]) -> None:
            if resume:
                carried_logs.extend(m.get("recent_logs") or [])  # a resume keeps the log rows already shown
            m.update(status="RUNNING", last_run_id=run_id, recent_logs=list(carried_logs), error=None, awaiting=None,
                     run_count=lock.attempt, live_telemetry=dict(state.telemetry), **({"spent_usd": round(initial_spent, 6)} if resume else {}))

        self._update_meta(project_id, begin)
        threading.Thread(target=self._execute, args=(state, pdir, lock, resume, approved, carried_logs), name=f"biofax-{run_id}", daemon=True).start()
        return state

    def _sync_meta(self, state: RunState, recent: list[dict[str, Any]]) -> None:
        """Mirror the live snapshot into project_meta.json so a reload / second client sees the real cycle and spend mid-run."""
        snap, rows = dict(state.telemetry), list(recent)
        try:
            self._update_meta(state.project_id, lambda m: m.update(live_telemetry=snap, recent_logs=rows, spent_usd=snap["spent_usd"]))
        except OSError:
            pass

    def _terminal_fields(self, state: RunState, spent: float, stage: str | None = None) -> dict[str, Any]:
        """The full HUD snapshot every terminal event carries (so the UI never has to guess cycle / cap / spend)."""
        t = state.telemetry
        return {"cycle": t["cycle"], "max_cycles": t["max_cycles"], "spent_usd": round(spent, 6), "reserved_usd": 0.0,
                "cap_usd": t["cap_usd"], "stage": stage or t["stage"], "timestamp": time.strftime("%H:%M:%S", time.gmtime())}

    def _execute(
        self, state: RunState, pdir: Path, lock: RunLock, resume: bool = False, approved: frozenset[str] = frozenset(),
        carried_logs: list[dict[str, Any]] | None = None,
    ) -> None:
        run_id = state.run_id
        recent: list[dict[str, Any]] = list(carried_logs or [])

        def emit(event_type: str, data: dict[str, Any]) -> None:
            ev = self.broker.publish(run_id, event_type, data)
            tele = event_type in ("telemetry", "budget_update", "cycle_started")
            if tele:
                for k in ("cycle", "max_cycles", "spent_usd", "reserved_usd", "cap_usd", "stage"):
                    if k in data:
                        state.telemetry[k] = data[k]
            if ev is not None:
                state.telemetry["event_count"] = ev.event_id
            if ev is not None and event_type == "step_log" and data.get("status") != "progress":  # heartbeats are live-only
                recent.append({"event_id": ev.event_id, "run_id": run_id, **data})
                if isinstance(data.get("stage"), str):
                    state.telemetry["stage"] = data["stage"]
                if isinstance(data.get("cycle"), int) and data["cycle"] > int(state.telemetry["cycle"]):
                    state.telemetry["cycle"] = data["cycle"]
                tele = True
            if tele:
                self._sync_meta(state, recent)

        try:
            loader = self.live.loader()
            with StateDB(pdir / "state.db") as db:
                pipeline = LiveVerificationPipeline(db=db, provider_factory=self.live.make_factory(), loader=loader, emit=emit)
                inh = pdir / "inherited_knowledge.json"
                inherited = json.loads(inh.read_text(encoding="utf-8")) if (inh.exists() and not resume) else None
                control = RunControl(cancel=state.cancel.is_set, resume=resume, approved_digests=approved, inherited=inherited)
                try:
                    outcome = pipeline.run(lock, control)
                except RunInterrupted as ri:
                    self._interrupted(state, pdir, recent, ri, db.billing_total_usd())
                    return
                except BaseException:
                    state.result = {"spent_usd": db.billing_total_usd()}  # any failure keeps the real settled spend
                    raise
            art = write_artifacts(pdir, run_id, outcome, loader)
            res = art["results"]
            simulator: dict[str, Any] | None = None
            if self._on_certified is not None and outcome.verdict == "CERTIFIED_FEASIBLE" and outcome.bioir is not None:
                try:  # Tier-1 auto-seal; a failure here never changes the verdict, it only means no simulator was archived
                    simulator = self._on_certified(state.project_id)
                except Exception as exc:  # noqa: BLE001
                    log.error("sim_archive auto-seal failed for %s:\n%s", run_id, traceback.format_exc())
                    simulator = {"ready": False, "error": f"{type(exc).__name__}: {exc}"}

            term = self._terminal_fields(state, outcome.spent_usd, "Evaluate")
            term["cycle"] = max(int(term["cycle"]), int(outcome.cycles))

            def done(meta: dict[str, Any]) -> None:
                meta.update(
                    status=outcome.verdict, last_run_id=run_id, dossier_seal=art["dossier_seal"], recent_logs=recent,
                    spent_usd=outcome.spent_usd, cycles=outcome.cycles, pareto_points=outcome.pareto, error=None,
                    live_telemetry={**state.telemetry, **term, "status": outcome.verdict},
                )
                if simulator is not None:
                    meta["simulator"] = simulator

            self._update_meta(state.project_id, done)
            state.status = outcome.verdict
            state.result = {"verdict": outcome.verdict, "spent_usd": outcome.spent_usd}
            self._release(state)
            self.broker.publish(
                run_id, "run_completed",
                {"run_id": run_id, "verdict": outcome.verdict, "certification_scope": CERT_SCOPE_PATHWAY_ONLY, "exit_code": outcome.exit_code, "dossier_seal": art["dossier_seal"],
                 "spent_usd": outcome.spent_usd, "cap_usd": outcome.cap_usd, "cycles": res["cycles"], "tokens": outcome.tokens,
                 "cycle": term["cycle"], "max_cycles": term["max_cycles"], "reserved_usd": 0.0, "stage": "Evaluate", "timestamp": term["timestamp"],
                 **({"simulator": simulator} if simulator is not None else {}),
                 **({"hybrid": {"status": res["hybrid"]["status"], "domain": res["hybrid"]["domain"],
                                "coupling_mode": res["hybrid"]["coupling_mode"]}} if "hybrid" in res else {})},
                terminal=True,
            )
        except (PipelineError, ProviderError) as exc:
            self._fail(state, pdir, recent, exc.code, exc.message, getattr(exc, "hint", ""))
        except PreflightRefusalError as exc:
            self._fail(state, pdir, recent, exc.code, exc.reason, "Adjust the directive or constraints and retry.")
        except Exception as exc:  # noqa: BLE001 - surfaced as an explicit INTERNAL_ERROR terminal event, with traceback in the log
            log.error("run %s crashed:\n%s", run_id, traceback.format_exc())
            self._fail(state, pdir, recent, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}", "See the server log for the traceback.")
        finally:
            self._release(state)
            state.done.set()

    def _interrupted(self, state: RunState, pdir: Path, recent: list[dict[str, Any]], ri: RunInterrupted, spent: float) -> None:
        """A clean, resumable stop (user stop or assumptions review): checkpoint is already saved; end the stream terminally."""
        run_id = state.run_id
        if ri.kind == "awaiting_assumptions":
            awaiting = {"run_id": run_id, "digest": ri.payload["digest"], "assumptions": ri.payload["assumptions"]}
            state.status = "AWAITING_ASSUMPTIONS"
            self._update_meta(state.project_id, lambda m: m.update(
                status="AWAITING_ASSUMPTIONS", awaiting=awaiting, recent_logs=recent, spent_usd=spent, error=None,
                live_telemetry={**state.telemetry, **self._terminal_fields(state, spent), "status": "AWAITING_ASSUMPTIONS"}))
            self._release(state)
            self.broker.publish(run_id, "awaiting_assumptions", {**awaiting, **self._terminal_fields(state, spent), "cycle": ri.payload.get("cycle", 0) + 1}, terminal=True)
        else:
            state.status = "RUN_PAUSED"
            self._update_meta(state.project_id, lambda m: m.update(
                status="RUN_PAUSED", awaiting=None, recent_logs=recent, spent_usd=spent, error=None,
                live_telemetry={**state.telemetry, **self._terminal_fields(state, spent), "status": "RUN_PAUSED"}))
            try:
                append_progress_log(pdir, ri.payload.get("cycle", 0) + 1, f"Run {run_id} stopped by user at a checkpoint (resumable); settled ${spent:.6f}")
            except OSError:
                pass
            self._release(state)
            self.broker.publish(run_id, "run_paused", {"run_id": run_id, "reason": "stopped", **self._terminal_fields(state, spent),
                                                       "cycle": ri.payload.get("cycle", 0) + 1, "resumable": True}, terminal=True)
        state.result = {"spent_usd": spent, "paused": ri.kind}

    def _release(self, state: RunState) -> None:
        """Free the project's run slot *before* the terminal event so a client may start the next run at once."""
        with self._lock:
            if self._active.get(state.project_id) == state.run_id:
                self._active.pop(state.project_id, None)

    def _fail(self, state: RunState, pdir: Path, recent: list[dict[str, Any]], code: str, message: str, hint: str) -> None:
        spent = max(float(state.result.get("spent_usd", 0.0)), _ledger_spent(pdir))  # the ledger is the truth, whatever raised
        state.status = "RUN_FAILED"
        state.result = {"code": code, "message": message, "hint": hint, "spent_usd": spent}
        term = self._terminal_fields(state, spent)
        disclosure = worst_case_spend_note(pdir / "state.db")  # R-13: say so when the spend includes a crash-recovery worst-case booking
        term.update(disclosure)
        error = {"code": code, "message": message, "hint": hint, **disclosure}
        # status first (a client that reacts to the terminal event must already see RUN_FAILED), then free the slot, then publish
        self._update_meta(state.project_id, lambda m: m.update(
            status="RUN_FAILED", error=error, recent_logs=list(recent), spent_usd=spent, live_telemetry={**state.telemetry, **term, "status": "RUN_FAILED"}))
        self._release(state)
        ev = self.broker.publish(state.run_id, "run_failed", {"run_id": state.run_id, "code": code, "message": message, "hint": hint, **term}, terminal=True)
        # the log row carries the real event id, so the UI's SSE replay of run_failed and this persisted row are one row, not two
        recent.append({"event_id": ev.event_id if ev is not None else None, "run_id": state.run_id, "timestamp": term["timestamp"], "cycle": term["cycle"], "stage": "SYSTEM",
                       "status": "error", "message": f"{code}: {message}"})
        rows = list(recent)
        self._update_meta(state.project_id, lambda m: m.update(recent_logs=rows))
        try:
            append_progress_log(pdir, 0, f"Run {state.run_id} FAILED ({code}): {message}")
        except OSError:
            pass
