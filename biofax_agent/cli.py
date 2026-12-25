"""Biofax-Agent CLI: run, resume, status, simulate, spec, export-sim, audit."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import click

from biofax_agent.control.preflight_scope import (
    pack_species_terms,
    run_preflight_scope,
    run_species_preflight,
)
from biofax_agent.data_packs.registry import get_default_loader
from biofax_agent.docs_writer.metabolic_spec import write_metabolic_spec
from biofax_agent.schemas.errors import PreflightRefusalError
from biofax_agent.schemas.exit_codes import BiofaxExitCode
from biofax_agent.service.audit import audit_workspace
from biofax_agent.service.hybrid_service import (
    HYBRID_INPUT_FILE,
    contract_from_spec,
    load_contract_input,
    save_contract_input,
)
from biofax_agent.service.run_manager import LiveConfig, archive_previous_run
from biofax_agent.service.validation import validate_directive
from biofax_agent.sim.native_runtime import set_cargo_target_dir
from biofax_agent.storage.state_db import StateDB


@click.group()
def main() -> None:
    """Biofax-Agent deterministic metabolic verification & simulation CLI."""


def _live_config(provider: str | None, pricing: Path | None, packs: Path | None) -> LiveConfig:
    return LiveConfig(provider=provider, pricing_path=pricing, packs_dir=packs)


@main.command()
@click.option("--workspace", type=click.Path(path_type=Path), required=True)
@click.option("--chassis-profile", default="ecoli_iML1515", show_default=True)
@click.option("--directive", default="Verify anaerobic glucose to ethanol pathway", show_default=True)
@click.option("--feedstock", default="D-Glucose", show_default=True, help="Feedstock name / ChEBI / BiGG symbol from the sealed metabolite pack.")
@click.option("--product", default="Ethanol", show_default=True, help="Target product name / ChEBI / BiGG symbol.")
@click.option("--uptake", type=float, default=10.0, show_default=True, help="Max feedstock uptake (mmol/gDW/h).")
@click.option("--mu-min", type=float, default=0.2, show_default=True)
@click.option("--prod-min", type=float, default=1.0, show_default=True)
@click.option("--aeration", default="anaerobic_batch", show_default=True)
@click.option("--max-cycles", type=int, default=4, show_default=True)
@click.option("--budget", type=float, default=0.75, show_default=True, help="Hard USD cap enforced by BudgetGovernor.")
@click.option("--provider", default="deepseek", show_default=True)
@click.option("--pricing", type=click.Path(path_type=Path), default=None)
@click.option("--packs", type=click.Path(path_type=Path), default=None)
@click.option("--cargo-target-dir", type=click.Path(path_type=Path), default=None, help="Cargo target directory holding {release,debug}/biofax_sim_cli (default: $BIOFAX_CARGO_TARGET_DIR, $CARGO_TARGET_DIR, ./target).")
@click.option("--accept-inferred-assumptions", is_flag=True, default=False,
              help="Explicitly approve the LLM-inferred assumptions (e.g. per-reaction dG0') this run introduces. Without it the run pauses "
                   "at a checkpoint and prints the assumptions digest; continue with `biofax resume --approve-assumptions DIGEST`. "
                   "In a hybrid run this also signs off the engineering priors.")
@click.option("--hybrid-domain", default=None,
              help="Opt in to the optional hybrid coupled-modeling mode for one of: ELECTROCHEMICAL_CELL, BIOREACTOR_TRANSPORT, "
                   "PHOTOREACTOR_OPTICS, MICROFLUIDIC_SENSOR, CONTINUOUS_FLOW_REACTOR. Off by default.")
@click.option("--hybrid-mode", "hybrid_coupling_mode", default=None,
              type=click.Choice(["DOWNSTREAM_SIZING", "BIDIRECTIONAL_FEEDBACK"]),
              help="Coupling mode of the hybrid domain (must match the domain's equation structure). Requires --hybrid-domain.")
@click.option("--hybrid-spec", type=click.Path(path_type=Path, exists=True, dir_okay=False), default=None,
              help="JSON file with hybrid overrides ({name: number}, e.g. a hardware limit) or a complete hybrid coupling contract. "
                   "Requires --hybrid-domain unless it is a complete contract.")
def run(
    workspace: Path,
    chassis_profile: str,
    directive: str,
    feedstock: str,
    product: str,
    uptake: float,
    mu_min: float,
    prod_min: float,
    aeration: str,
    max_cycles: int,
    budget: float,
    provider: str,
    pricing: Path | None,
    packs: Path | None,
    cargo_target_dir: Path | None,
    accept_inferred_assumptions: bool,
    hybrid_domain: str | None,
    hybrid_coupling_mode: str | None,
    hybrid_spec: Path | None,
) -> None:
    """Run the real live CEGIS pipeline (LLM proposals + deterministic verification) in WORKSPACE.

    Fails closed (exit 1, nothing written) when the provider key, pricing, packs or native runtime are unavailable.
    Exit code is derived from the verdict (0 certified, 2 certified infeasible, 3 refused, 6 tamper, 1 otherwise).
    """
    from biofax_agent.control.live_pipeline import (
        LiveVerificationPipeline,
        PipelineError,
        RunControl,
        RunInterrupted,
        RunLock,
    )
    from biofax_agent.control.llm_two_stage import ProviderError
    from biofax_agent.service.run_manager import write_artifacts

    set_cargo_target_dir(cargo_target_dir)
    hybrid_contract: dict | None = None
    if hybrid_domain or hybrid_spec or hybrid_coupling_mode:
        try:
            hybrid_contract = _hybrid_contract_from_cli(hybrid_domain, hybrid_coupling_mode, hybrid_spec)
        except PreflightRefusalError as exc:
            click.echo(f"PREFLIGHT REFUSED: {exc}", err=True)
            sys.exit(int(BiofaxExitCode.PREFLIGHT_REFUSED))
        except ValueError as exc:
            click.echo(f"INVALID INPUT: {exc}", err=True)
            sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    live = _live_config(provider, pricing, packs)
    try:
        _, directive = validate_directive(None, directive)
    except ValueError as exc:
        click.echo(f"INVALID INPUT: {exc}", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    try:
        try:
            early_loader = live.loader()
            terms = pack_species_terms(early_loader.species_index())
        except Exception:  # noqa: BLE001 - pack problems are reported by readiness() below
            early_loader, terms = None, None
        run_preflight_scope(chassis_profile=chassis_profile, directive=directive, known_terms=terms, hybrid_contract=hybrid_contract)
        if early_loader is not None:  # R-14: deterministic pack-only refusals need no API key, so they come before the readiness gate
            run_species_preflight(early_loader, chassis_profile, feedstock, product, uptake, mu_min, prod_min)
    except PreflightRefusalError as exc:
        click.echo(f"PREFLIGHT REFUSED: {exc}", err=True)
        sys.exit(int(BiofaxExitCode.PREFLIGHT_REFUSED))
    ready = live.readiness()
    if not ready["ready"]:
        for r in ready["reasons"]:
            click.echo(f"BLOCKED {r['code']}: {r['message']}\n  hint: {r['hint']}", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    loader = live.loader()
    feed, prod = loader.resolve_species(feedstock), loader.resolve_species(product)
    if feed is None or prod is None:
        click.echo(f"PREFLIGHT REFUSED: cannot resolve {'feedstock' if feed is None else 'product'} in the sealed metabolite pack", err=True)
        sys.exit(int(BiofaxExitCode.PREFLIGHT_REFUSED))
    try:  # R-14: growth-model readiness and the carbon ceiling refuse (exit 3) BEFORE any workspace directory exists
        run_species_preflight(loader, chassis_profile, feedstock, product, uptake, mu_min, prod_min, require_resolved=True)
    except PreflightRefusalError as exc:
        click.echo(f"PREFLIGHT REFUSED: {exc}", err=True)
        sys.exit(int(BiofaxExitCode.PREFLIGHT_REFUSED))
    workspace.mkdir(parents=True, exist_ok=True)
    archive_previous_run(workspace)
    lock = RunLock(
        project_id=workspace.name, chassis_profile=chassis_profile, directive=directive, feedstock=feed, product=prod,
        uptake_max=uptake, mu_min=mu_min, prod_min=prod_min, aeration=aeration, max_cycles=max_cycles,
        budget_cap_usd=budget, attempt=int(time.time()), hybrid_contract=hybrid_contract,
    )
    run_id = f"run_{lock.seal()[:12]}"
    if hybrid_contract is not None:  # the contract itself lives beside the workspace so `biofax resume` can rebuild the lock
        from biofax_agent.schemas.hybrid import HybridCouplingContract

        save_contract_input(workspace, HybridCouplingContract.model_validate(hybrid_contract))

    emit = _cli_emit

    stop = _install_stop_handler()
    try:
        with StateDB(workspace / "state.db") as db:
            pipe = LiveVerificationPipeline(db=db, provider_factory=live.make_factory(), loader=loader, emit=emit)
            outcome = pipe.run(lock, RunControl(cancel=stop.is_set, approve_all=accept_inferred_assumptions))
    except RunInterrupted as ri:
        _report_interrupted(ri, workspace)
    except PreflightRefusalError as exc:
        click.echo(f"PREFLIGHT REFUSED: {exc}", err=True)
        sys.exit(int(BiofaxExitCode.PREFLIGHT_REFUSED))
    except (PipelineError, ProviderError) as exc:
        click.echo(f"RUN FAILED {exc.code}: {exc.message}\n  hint: {exc.hint}", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    art = write_artifacts(workspace, run_id, outcome, loader)
    click.echo(
        f"{outcome.verdict} run_id={run_id} cycles={outcome.cycles} spent=${outcome.spent_usd:.6f}/{outcome.cap_usd:.2f} "
        f"dossier_seal={art['dossier_seal']}"
    )
    sys.exit(outcome.exit_code)


def _cli_emit(kind: str, data: dict) -> None:
    if kind == "step_log":
        sub = f" ({data['substage']})" if data.get("substage") else ""
        click.echo(f"[{data['stage']:<10}] {data['status']:<9} {data['message']}{sub}")


def _hybrid_contract_from_cli(domain: str | None, coupling_mode: str | None, spec_path: Path | None) -> dict:
    """Build the sealed hybrid contract dict from the CLI flags (zero spend). Raises PreflightRefusalError / ValueError."""
    spec: dict = {"hybrid_mode": True}
    if spec_path is not None:
        try:
            raw = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"--hybrid-spec is not readable JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError("--hybrid-spec must contain a JSON object")
        if "equations" in raw or "port_bridges" in raw:
            spec["hybrid_contract"] = raw
        else:
            spec["hybrid_overrides"] = raw.get("overrides", raw.get("hybrid_overrides", raw))
            domain = domain or raw.get("domain") or raw.get("hybrid_domain")
            coupling_mode = coupling_mode or raw.get("coupling_mode") or raw.get("hybrid_coupling_mode")
            if isinstance(spec["hybrid_overrides"], dict):
                spec["hybrid_overrides"] = {k: v for k, v in spec["hybrid_overrides"].items() if k not in ("domain", "hybrid_domain", "coupling_mode", "hybrid_coupling_mode", "overrides", "hybrid_overrides")}
    if domain:
        spec["hybrid_domain"] = domain
    if coupling_mode:
        spec["hybrid_coupling_mode"] = coupling_mode
    if "hybrid_contract" not in spec and not domain:
        raise ValueError("hybrid options need --hybrid-domain (or a complete contract in --hybrid-spec)")
    contract = contract_from_spec(spec)
    assert contract is not None
    return contract.model_dump(mode="json")


def _require_workspace_db(workspace: Path) -> None:
    """Never create a workspace (state.db) as a side effect of read-only commands."""
    if not (workspace / "state.db").is_file():
        click.echo(f"NO WORKSPACE: '{workspace}' has no state.db (nothing to read; run `biofax run` first)", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))


def _install_stop_handler() -> threading.Event:
    """First Ctrl-C requests a cooperative stop at the next checkpoint boundary (the run stays resumable); a second one aborts."""
    import signal

    stop = threading.Event()

    def handler(signum: int, frame: object) -> None:
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()
        click.echo("\nStop requested: finishing the current step, then pausing at a checkpoint (Ctrl-C again to abort).", err=True)

    try:
        signal.signal(signal.SIGINT, handler)
    except ValueError:  # not in the main thread (tests): the event can still be set programmatically
        pass
    return stop


def _report_interrupted(ri: object, workspace: Path) -> None:
    kind = getattr(ri, "kind", "stopped")
    payload = getattr(ri, "payload", {})
    if kind == "awaiting_assumptions":
        click.echo("PAUSED: AWAITING ASSUMPTIONS - this run introduced LLM-inferred assumptions that need your explicit approval:", err=True)
        for a in payload.get("assumptions", []):
            grp = f" ({a['group']})" if a.get("group") else ""
            click.echo(f"  - {a['key']} = {a['value_jcs']}  [{a['source_tier']}]{grp}", err=True)
        click.echo(
            f"assumptions_digest={payload['digest']}\n"
            f"Approve and finish with: biofax resume --workspace {workspace} --approve-assumptions {payload['digest']}",
            err=True,
        )
    else:
        click.echo(f"PAUSED at a checkpoint (cycle {payload.get('cycle', 0) + 1}). Continue with: biofax resume --workspace {workspace}", err=True)
    sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))


@main.command()
@click.option("--workspace", type=click.Path(path_type=Path), required=True)
@click.option("--approve-assumptions", "approve_digest", default=None, help="The assumptions_digest printed by a run that is awaiting approval.")
@click.option("--accept-inferred-assumptions", is_flag=True, default=False, help="Approve whatever LLM-inferred assumptions the resumed run introduces.")
@click.option("--provider", default="deepseek", show_default=True)
@click.option("--pricing", type=click.Path(path_type=Path), default=None)
@click.option("--packs", type=click.Path(path_type=Path), default=None)
@click.option("--cargo-target-dir", type=click.Path(path_type=Path), default=None)
def resume(
    workspace: Path,
    approve_digest: str | None,
    accept_inferred_assumptions: bool,
    provider: str,
    pricing: Path | None,
    packs: Path | None,
    cargo_target_dir: Path | None,
) -> None:
    """Resume a paused / interrupted run from its latest checkpoint (re-uses every settled candidate; nothing is re-bought)."""
    from biofax_agent.control.live_pipeline import (
        LiveVerificationPipeline,
        PipelineError,
        RunControl,
        RunInterrupted,
        RunLock,
    )
    from biofax_agent.control.llm_two_stage import ProviderError
    from biofax_agent.service.run_manager import write_artifacts

    _require_workspace_db(workspace)
    with StateDB(workspace / "state.db") as db:
        cp = db.latest_checkpoint()
        lock_rec = db.get_metadata("init_lock")
    if cp is None or lock_rec is None or cp["mode"] == "CERTIFY" or "resume_state" not in cp["payload"]:
        click.echo("NOTHING TO RESUME: no resumable checkpoint (the run finished, or never reached a checkpoint)", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    awaiting = cp["payload"].get("awaiting")
    if awaiting and not (approve_digest or accept_inferred_assumptions):
        _report_interrupted(RunInterrupted("awaiting_assumptions", awaiting), workspace)
    if awaiting and approve_digest and approve_digest != awaiting.get("digest"):
        click.echo("ASSUMPTIONS DIGEST MISMATCH: the digest does not match the ledger this run is waiting on", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    set_cargo_target_dir(cargo_target_dir)
    live = _live_config(provider, pricing, packs)
    ready = live.readiness()
    if not ready["ready"]:
        for r in ready["reasons"]:
            click.echo(f"BLOCKED {r['code']}: {r['message']}\n  hint: {r['hint']}", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    lock_dict = dict(lock_rec[0])
    hybrid_stub = lock_dict.pop("hybrid", None)
    hybrid_input = load_contract_input(workspace) if hybrid_stub is not None else None
    if hybrid_stub is not None and (hybrid_input is None or hybrid_input.get("contract_seal") != hybrid_stub.get("contract_seal")):
        click.echo(f"HYBRID CONTRACT MISMATCH: {HYBRID_INPUT_FILE} is missing or no longer matches this run's INIT_LOCK", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    lock = RunLock(**lock_dict, hybrid_contract=hybrid_input)
    run_id = f"run_{lock.seal()[:12]}_r{int(time.time())}"
    loader = live.loader()
    emit = _cli_emit

    stop = _install_stop_handler()
    ctl = RunControl(
        cancel=stop.is_set, resume=True, approve_all=accept_inferred_assumptions,
        approved_digests=frozenset({approve_digest}) if approve_digest else frozenset(),
    )
    try:
        with StateDB(workspace / "state.db") as db:
            outcome = LiveVerificationPipeline(db=db, provider_factory=live.make_factory(), loader=loader, emit=emit).run(lock, ctl)
    except RunInterrupted as ri:
        _report_interrupted(ri, workspace)
    except PreflightRefusalError as exc:
        click.echo(f"PREFLIGHT REFUSED: {exc}", err=True)
        sys.exit(int(BiofaxExitCode.PREFLIGHT_REFUSED))
    except (PipelineError, ProviderError) as exc:
        click.echo(f"RUN FAILED {exc.code}: {exc.message}\n  hint: {exc.hint}", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    art = write_artifacts(workspace, run_id, outcome, loader)
    click.echo(
        f"{outcome.verdict} run_id={run_id} cycles={outcome.cycles} spent=${outcome.spent_usd:.6f}/{outcome.cap_usd:.2f} "
        f"dossier_seal={art['dossier_seal']}"
    )
    sys.exit(outcome.exit_code)


@main.command()
@click.option("--workspace", type=click.Path(path_type=Path), required=True)
def status(workspace: Path) -> None:
    """Print current workspace checkpoint and billing status."""
    _require_workspace_db(workspace)
    with StateDB(workspace / "state.db") as db:
        cp = db.latest_checkpoint()
        ok_chain, msg = db.verify_billing_chain()
        click.echo(json.dumps({"checkpoint": cp, "billing_chain_ok": ok_chain, "detail": msg}))


@main.command()
@click.option("--chassis-profile", default="ecoli_iML1515", show_default=True)
def simulate(chassis_profile: str) -> None:
    """Run an offline baseline simulation check for a chassis profile."""
    from biofax_agent.schemas.bioir import ALLOWLISTED_CHASSIS_PROFILES

    if chassis_profile not in ALLOWLISTED_CHASSIS_PROFILES:
        click.echo(f"UNKNOWN CHASSIS PROFILE '{chassis_profile}'. Allowed: {', '.join(ALLOWLISTED_CHASSIS_PROFILES)}", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    try:
        gem = get_default_loader().load_chassis_gem(chassis_profile)
    except (KeyError, FileNotFoundError, ValueError) as exc:
        click.echo(f"CHASSIS PACK UNAVAILABLE for '{chassis_profile}': {exc}", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    click.echo(json.dumps({"chassis_profile": chassis_profile, "baseline": gem["native_baseline_flux"]}))


@main.command()
@click.option("--workspace", type=click.Path(path_type=Path), required=True)
def spec(workspace: Path) -> None:
    """Re-render the unsealed METABOLIC_SPEC.md (and HYBRID_TECH_SPEC.md for hybrid runs) from the workspace's real run results."""
    from biofax_agent.service.run_manager import spec_findings

    rp = workspace / "run_results.json"
    if not rp.exists():
        click.echo("No completed run in this workspace; the spec is derived from real run findings only.", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    res = json.loads(rp.read_text(encoding="utf-8"))
    out = write_metabolic_spec(
        workspace=workspace,
        run_id=res["run_id"],
        chassis_profile=res["lock"]["chassis_profile"],
        exploratory_notes=res.get("exploratory_notes") or ["No verified candidate: refine the directive or raise the budget and retry."],
        findings=spec_findings(res),
    )
    click.echo(f"Wrote unsealed {out}")
    if res.get("hybrid"):  # hybrid runs only: also the unsealed HYBRID_TECH_SPEC.md (never an audit input)
        from biofax_agent.docs_writer.hybrid_docs import write_hybrid_tech_spec

        hp = write_hybrid_tech_spec(workspace, res["run_id"], res["hybrid"], (res["hybrid"].get("operating_point") or {}).get("v_prod"), res["lock"].get("mu_min"))
        click.echo(f"Wrote unsealed {hp}")


@main.command("export-sim")
@click.option("--workspace", type=click.Path(path_type=Path), required=True)
@click.option("--lang", "lang", type=click.Choice(["python", "rust", "cpp20"]), default="python", show_default=True)
@click.option("--packs", type=click.Path(path_type=Path), default=None)
@click.option("--out-dir", type=click.Path(path_type=Path), default=None, help="Where to write the files (default: <workspace>/model).")
@click.option("--timeout", "timeout_s", type=float, default=None, help="Wall-clock budget for a rust / cpp20 build (seconds).")
def export_sim(workspace: Path, lang: str, packs: Path | None, out_dir: Path | None, timeout_s: float | None) -> None:
    """Write the SBML L3 model and the sealed, parity-checked standalone simulator zip for the workspace's certified model.

    Same artifact as `biofax sim-archive compile` and the Web UI download (python | rust | cpp20); the audit gate applies first.
    """
    from biofax_agent.schemas.bioir import BioIR
    from biofax_agent.schemas.errors import (
        ArchiveAdmissionError,
        ExportLeakDetectedError,
        SimArchetypeUnsupportedError,
        SimBuildTimeoutError,
    )
    from biofax_agent.service.audit import BIOIR_FILE
    from biofax_agent.service.sim_archive_service import (
        compile_polyglot_target,
        seal_tier1_archive,
        verify_sim_archive_manifest,
    )
    from biofax_agent.sim.exporters.sbml_l3 import export_sbml_l3

    bp = workspace / BIOIR_FILE
    if not bp.exists():
        click.echo("No certified model in this workspace; run the pipeline to CERTIFIED_FEASIBLE first.", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    packs_dir = LiveConfig.resolve_packs_dir(packs)
    dest = out_dir or (workspace / "model")
    try:
        if not (workspace / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").is_file():
            seal_tier1_archive(workspace, workspace.name, packs_dir)
        st = compile_polyglot_target(workspace, workspace.name, packs_dir, lang, timeout_s=timeout_s)
        if st.status != "READY":
            click.echo(f"{st.status}: {st.detail}", err=True)
            sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
        manifest, _ = verify_sim_archive_manifest(workspace, packs_dir)
    except (ArchiveAdmissionError, SimArchetypeUnsupportedError, SimBuildTimeoutError, ExportLeakDetectedError) as exc:
        _sim_exit(exc)
    bioir = BioIR.model_validate(json.loads(bp.read_text(encoding="utf-8")))
    dest.mkdir(parents=True, exist_ok=True)
    export_sbml_l3(bioir, dest / "pathway.sbml.xml")
    zip_name = manifest.targets[lang].zip_name or f"sim_{lang}.zip"
    (dest / zip_name).write_bytes((workspace / "sim_archive" / zip_name).read_bytes())
    click.echo(f"Wrote {dest / 'pathway.sbml.xml'} and {dest / zip_name} (sealed, parity-checked {lang} simulator)")


@main.command()
@click.option("--workspace", "--project", "workspace", type=click.Path(path_type=Path), required=True,
              help="Workspace directory, or an unzipped bundle.zip directory (--project is an alias).")
@click.option("--packs", type=click.Path(path_type=Path), default=None, help="Data-pack directory to cross-check (default: bundled).")
def audit(workspace: Path, packs: Path | None) -> None:
    """Independently verify billing chain, INIT_LOCK, PATHWAY_DOSSIER.md (0x16), manifest, run_results, BioIR seal and data packs.

    Fully offline; also verifies an unzipped bundle. Exits 0 if clean and 6 on any cryptographic mismatch or any sealed member
    removed from an existing run. A workspace that does not exist, or holds nothing sealed yet, is exit 1 ("nothing to audit").
    """
    if not workspace.is_dir():
        click.echo(f"NOTHING TO AUDIT: workspace directory '{workspace}' does not exist", err=True)
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    res = audit_workspace(workspace, packs_dir=LiveConfig.resolve_packs_dir(packs))
    if not res["ok"]:
        tamper = res.get("kind") != "missing"
        click.echo(f"{'AUDIT TAMPER DETECTED' if tamper else 'NOTHING TO AUDIT'}: {res['detail']}", err=True)
        sys.exit(int(BiofaxExitCode.AUDIT_TAMPER_DETECTED if tamper else BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    click.echo(f"AUDIT OK: verdict={res.get('verdict')} dossier_seal={res['dossier_seal']} checks=" + ",".join(k for k, v in res.items() if k.endswith("_ok") and v))
    sys.exit(int(BiofaxExitCode.CERTIFIED_OK))


@main.command()
@click.option("--projects-dir", type=click.Path(path_type=Path), default=Path("./biofax_projects"), show_default=True)
@click.option("--provider", default="deepseek", show_default=True)
@click.option("--pricing", type=click.Path(path_type=Path), default=None)
@click.option("--packs", type=click.Path(path_type=Path), default=None)
@click.option("--cargo-target-dir", type=click.Path(path_type=Path), default=None, help="Cargo target directory holding {release,debug}/biofax_sim_cli (default: $BIOFAX_CARGO_TARGET_DIR, $CARGO_TARGET_DIR, ./target).")
@click.option("--max-run-usd", type=float, default=None, help="Server-side hard ceiling for any single run's budget.")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=int, default=8000, show_default=True)
@click.option("--auto-compile-sim", type=click.Choice(["none", "python", "all"]), default="python", show_default=True,
              help="Targets compiled + parity-checked automatically after a certified run (Tier-2 of the verified simulator archive).")
def serve(
    projects_dir: Path,
    provider: str,
    pricing: Path | None,
    packs: Path | None,
    cargo_target_dir: Path | None,
    max_run_usd: float | None,
    host: str,
    port: int,
    auto_compile_sim: str,
) -> None:
    """Launch the local Biofax-Agent FastAPI + zero-bundler web workspace wired to the live provider."""
    import uvicorn

    from biofax_agent.web.app import create_app

    set_cargo_target_dir(cargo_target_dir)
    live = _live_config(provider, pricing, packs)
    ready = live.readiness()
    click.echo(f"live provider={provider} ready={ready['ready']} native_runtime={ready['native_runtime']['available']}")
    for r in ready["reasons"]:
        click.echo(f"WARNING {r['code']}: {r['message']} ({r['hint']}) -- Run will fail closed until fixed.", err=True)
    if ready["native_runtime"]["available"]:
        click.echo(f"native runtime: {ready['native_runtime']['version']}")
    app = create_app(projects_dir=projects_dir, max_run_usd=max_run_usd, live=live, auto_compile_sim=auto_compile_sim)
    uvicorn.run(app, host=host, port=port, log_level="info")


@main.group("sim-archive")
def sim_archive() -> None:
    """Verified multi-function simulator archive (`biofax.sim_archive.v1`): seal, run, compile, gc."""


def _sim_exit(exc: Exception) -> None:
    code = getattr(exc, "code", type(exc).__name__)
    click.echo(f"{code}: {getattr(exc, 'detail', None) or exc}", err=True)
    sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))


@sim_archive.command("seal")
@click.option("--project", "workspace", type=click.Path(path_type=Path, exists=True, file_okay=False), required=True)
@click.option("--packs", type=click.Path(path_type=Path), default=None)
@click.option("--force", is_flag=True, default=False, help="Re-seal even if a (possibly stale or tampered) manifest exists; admission is still re-audited.")
def sim_archive_seal(workspace: Path, packs: Path | None, force: bool) -> None:
    """Tier-1: audit the workspace and seal sim_archive/ (model spec + SIM_ARCHIVE_MANIFEST.json). Exit 1 if not admissible."""
    from biofax_agent.schemas.errors import ArchiveAdmissionError
    from biofax_agent.service.sim_archive_service import seal_tier1_archive

    try:
        m = seal_tier1_archive(workspace, workspace.name, LiveConfig.resolve_packs_dir(packs), force=force)
    except ArchiveAdmissionError as exc:
        _sim_exit(exc)
    click.echo(json.dumps({"sealed": True, "manifest_seal": m.manifest_seal, "functions": m.enabled_functions(),
                           "targets": {k: v.status for k, v in m.targets.items()}, "tier1_seconds": m.tier1_seconds}))


@sim_archive.command("verify")
@click.option("--project", "--workspace", "workspace", type=click.Path(path_type=Path, exists=True, file_okay=False), required=True)
@click.option("--packs", type=click.Path(path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable verdict on stdout.")
def sim_archive_verify(workspace: Path, packs: Path | None, as_json: bool) -> None:
    """Verify the whole sim_archive/ (audit + BLAKE3 0x30-0x34) with the exact verifier `biofax audit` uses. Read-only.

    Exit 0 verified; 6 tamper/stale/audit failure; 1 nothing to verify (not certified / no archive).
    """
    from biofax_agent.schemas.errors import ArchiveAdmissionError
    from biofax_agent.service.sim_archive_service import verify_sim_archive_manifest

    try:
        manifest, _spec = verify_sim_archive_manifest(workspace, LiveConfig.resolve_packs_dir(packs))
    except ArchiveAdmissionError as exc:
        tamper = exc.code in ("AUDIT_FAILED", "ARCHIVE_TAMPERED", "ARCHIVE_STALE")
        if as_json:
            click.echo(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail, "tamper": tamper}))
        else:
            click.echo(f"{exc.code}: {exc.detail}", err=True)
        sys.exit(int(BiofaxExitCode.AUDIT_TAMPER_DETECTED if tamper else BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))
    out = {"ok": True, "manifest_seal": manifest.manifest_seal, "model_spec_seal": manifest.model_spec_seal, "verdict": manifest.verdict,
           "targets": {k: v.status for k, v in manifest.targets.items()}}
    click.echo(json.dumps(out) if as_json else "SIM ARCHIVE OK: " + " ".join(f"{k}={v}" for k, v in out["targets"].items()) + f" manifest={manifest.manifest_seal[:16]}")
    sys.exit(int(BiofaxExitCode.CERTIFIED_OK))


@sim_archive.command("run")
@click.option("--project", "workspace", type=click.Path(path_type=Path, exists=True, file_okay=False), required=True)
@click.option("--function", "function", default="probe", show_default=True, help="info|probe|sweep_1d|sweep_2d|sensitivity|bound_scan|trajectory|pareto_query")
@click.option("--args", "args_json", default="{}", show_default=True, help="JSON object of function arguments.")
@click.option("--packs", type=click.Path(path_type=Path), default=None)
def sim_archive_run(workspace: Path, function: str, args_json: str, packs: Path | None) -> None:
    """Run one simulator function against the sealed archive. Out-of-domain queries print domain_status=OUT_OF_CERTIFIED_DOMAIN."""
    from biofax_agent.schemas.errors import ArchiveAdmissionError
    from biofax_agent.service.sim_archive_service import run_archived_simulator, seal_tier1_archive

    try:
        args = json.loads(args_json)
        if not isinstance(args, dict):
            raise ValueError("--args must be a JSON object")
        packs_dir = LiveConfig.resolve_packs_dir(packs)
        if not (workspace / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").is_file():
            seal_tier1_archive(workspace, workspace.name, packs_dir)
        resp = run_archived_simulator(workspace, packs_dir, function, args)
    except (ArchiveAdmissionError, ValueError) as exc:
        _sim_exit(exc)
    click.echo(json.dumps(resp, indent=2))
    if resp.get("domain_status") == "OUT_OF_CERTIFIED_DOMAIN":
        click.echo("NOTE: OUT_OF_CERTIFIED_DOMAIN -- " + "; ".join(resp.get("domain_check", {}).get("violations", [])), err=True)


@sim_archive.command("compile")
@click.option("--project", "workspace", type=click.Path(path_type=Path, exists=True, file_okay=False), required=True)
@click.option("--target", "lang", type=click.Choice(["python", "rust", "cpp20"]), default="python", show_default=True)
@click.option("--packs", type=click.Path(path_type=Path), default=None)
@click.option("--cargo-target-dir", type=click.Path(path_type=Path), default=None)
@click.option("--timeout", "timeout_s", type=float, default=None, help="Wall-clock budget in seconds (process group is SIGKILLed on expiry).")
@click.option("--force-rebuild", is_flag=True, default=False, help="Rebuild even when a READY target with the same model/toolchain/emitter key exists.")
def sim_archive_compile(workspace: Path, lang: str, packs: Path | None, cargo_target_dir: Path | None, timeout_s: float | None, force_rebuild: bool) -> None:
    """Tier-2: emit + compile + 32-point parity-check one standalone target and seal sim_archive/sim_<target>.zip."""
    from biofax_agent.schemas.errors import (
        ArchiveAdmissionError,
        ExportLeakDetectedError,
        SimArchetypeUnsupportedError,
        SimBuildTimeoutError,
    )
    from biofax_agent.service.sim_archive_service import compile_polyglot_target, seal_tier1_archive

    set_cargo_target_dir(cargo_target_dir)
    if cargo_target_dir is not None:
        import os

        os.environ["BIOFAX_CARGO_TARGET_DIR"] = str(cargo_target_dir)
    packs_dir = LiveConfig.resolve_packs_dir(packs)
    try:
        if not (workspace / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").is_file():
            seal_tier1_archive(workspace, workspace.name, packs_dir)
        st = compile_polyglot_target(workspace, workspace.name, packs_dir, lang, timeout_s=timeout_s, force_rebuild=force_rebuild)
    except (ArchiveAdmissionError, SimArchetypeUnsupportedError, SimBuildTimeoutError, ExportLeakDetectedError) as exc:
        _sim_exit(exc)
    p = st.parity
    click.echo(json.dumps({"target": lang, "status": st.status, "detail": st.detail, "build_seconds": st.build_seconds, "toolchain": st.toolchain,
                           "zip": st.zip_name, "zip_seal": st.zip_seal,
                           "parity": None if p is None else {"status_match": f"{p.status_match}/{p.status_total}", "max_abs_err": p.max_abs_err, "passed": p.passed}}))
    if st.status != "READY":
        sys.exit(int(BiofaxExitCode.RUNTIME_OR_BUDGET_ERROR))


@sim_archive.command("gc")
@click.option("--max-cache-mb", type=float, default=512.0, show_default=True, help="Prune stale build stages/caches until the cache fits.")
def sim_archive_gc(max_cache_mb: float) -> None:
    """Prune stale simulator build caches under flock. Never touches project workspaces or sealed sim_archive/*.zip files."""
    from biofax_agent.sim.archive_builder import gc_build_cache

    click.echo(json.dumps(gc_build_cache(max_cache_mb)))


if __name__ == "__main__":
    main()
