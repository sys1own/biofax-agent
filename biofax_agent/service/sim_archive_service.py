"""Layer 6 service for `biofax.sim_archive.v1`: admission, Tier-1 sealing, execution, Tier-2 polyglot compilation.

Epistemic rules enforced here (fail closed, typed errors -> HTTP 422/409/504):
  * only a CERTIFIED run whose workspace passes the offline BLAKE3 `audit_workspace()` is ever archived;
  * every execution / compile / download re-verifies the audit, the manifest seal, the model-spec seal and every zip seal;
  * a present-but-invalid manifest is never silently re-sealed (tamper evidence is not self-healing).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.schemas.errors import (
    ArchiveAdmissionError,
    SimArchetypeUnsupportedError,
    SimBuildTimeoutError,
)
from biofax_agent.schemas.sim_archive import (
    CERTIFIED_SIM_VERDICTS,
    MANIFEST_FILENAME,
    TARGET_LANGS,
    SimArchiveManifest,
    SimTargetBuildState,
)
from biofax_agent.service.archive_integrity import (
    MODEL_SPEC_FILE,
    archive_dir,
    archive_has_content,
    canonical_manifest_bytes,
    ledger_digest,
    read_json,
    verify_archive_dir,
)
from biofax_agent.service.audit import BIOIR_FILE, RESULTS_FILE, audit_workspace
from biofax_agent.service.hybrid_service import OUT_OF_DOMAIN, hybrid_info, run_hybrid_probe
from biofax_agent.sim import archive_builder as ab
from biofax_agent.sim.archive_runtime import (
    ArchiveRuntime,
    SimError,
    build_certified_domain_box,
    build_model_spec,
    derive_supported_functions,
    growth_model_of,
    growth_note_for,
    model_spec_bytes,
    parity_requests,
    scope_caveat_for,
    scope_qualifier_for,
)
from biofax_agent.sim.native_runtime import native_status
from biofax_agent.sim.polyglot_emitters import check_archetype_support, emitter_version, support_matrix_for
from biofax_agent.storage.sealing import SealTag, seal_bytes
from biofax_agent.storage.state_db import StateDB

log = logging.getLogger("biofax.sim_archive")
ACTIVE_JOB = ("QUEUED", "COMPILING", "PARITY_CHECKING")
EmitFn = Callable[[str, dict[str, Any], bool], None]


# ------------------------------------------------------------------------------------------- file helpers
def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


_manifest_bytes = canonical_manifest_bytes


def _workspace_literals(pdir: Path, packs_dir: Path | None) -> list[str]:
    """Host-specific literals no emitted bundle may contain: the workspace (resolved and as given), its parent, the packs dir and $HOME."""
    out: list[str] = []
    for p in (pdir, pdir.resolve(), pdir.resolve().parent, packs_dir, Path.home()):
        if p is None:
            continue
        t = str(p)
        if len(t) > 4 and t not in out:
            out.append(t)
    return out


_read_json = read_json
_ledger_digest = ledger_digest


# --------------------------------------------------------------------------------------------- admission
def verify_archive_eligibility(pdir: Path, packs_dir: Path | None) -> tuple[BioIR, dict[str, Any], dict[str, Any]]:
    """Admission gate. Returns (BioIR, run_results, run_manifest) only for a certified, fully audited workspace."""
    man_p = pdir / "run_manifest.json"
    if not man_p.is_file():
        raise ArchiveAdmissionError("NOT_CERTIFIED", "no completed verification run exists for this project; a simulator can only be archived from a certified run")
    try:
        man = _read_json(man_p)
    except ValueError as exc:
        raise ArchiveAdmissionError("AUDIT_FAILED", "run_manifest.json is not valid JSON (tamper)") from exc
    verdict = str(man.get("verdict"))
    if verdict not in CERTIFIED_SIM_VERDICTS:
        raise ArchiveAdmissionError(
            "NOT_CERTIFIED",
            f"verdict {verdict} is not a certified feasible verdict; only CERTIFIED_FEASIBLE runs with a sealed BioIR are archived as simulators",
        )
    audit = audit_workspace(pdir, packs_dir=packs_dir, check_archive=False)  # the archive itself is verified by verify_archive_dir
    if not audit["ok"]:
        raise ArchiveAdmissionError("AUDIT_FAILED", str(audit["detail"]))
    bp, rp = pdir / BIOIR_FILE, pdir / RESULTS_FILE
    if not bp.is_file() or not rp.is_file() or not man.get("bioir_seal"):
        raise ArchiveAdmissionError("ARCHIVE_INCOMPLETE", "sealed model/bioir.json or run_results.json is missing")
    try:
        bioir = BioIR.model_validate(_read_json(bp))
        results = _read_json(rp)
    except ValueError as exc:
        raise ArchiveAdmissionError("AUDIT_FAILED", f"sealed model unreadable: {exc}") from exc
    return bioir, results, man


def _initial_targets(archetypes: list[str], n_rxn: int) -> dict[str, SimTargetBuildState]:
    out: dict[str, SimTargetBuildState] = {}
    for lang, reason in support_matrix_for(archetypes, n_rxn).items():
        out[lang] = SimTargetBuildState(
            target_lang=lang, status="NOT_BUILT" if reason is None else "UNSUPPORTED_ARCHETYPE", detail=reason or "",
        )
    return out


def seal_tier1_archive(pdir: Path, project_id: str, packs_dir: Path | None, *, force: bool = False) -> SimArchiveManifest:
    """Tier-1 archive: sealed model spec + manifest bound to the BioIR / INIT_LOCK / dossier / data packs (no compilation)."""
    t0 = time.perf_counter()
    bioir, results, man = verify_archive_eligibility(pdir, packs_dir)
    arch = archive_dir(pdir)
    mp = arch / MANIFEST_FILENAME
    with ab.file_lock(arch / ".lock"):
        if not mp.is_file() and not force and archive_has_content(arch):
            raise ArchiveAdmissionError(
                "ARCHIVE_TAMPERED",
                f"{MANIFEST_FILENAME} is missing but sim_archive/ holds sealed artifacts; refusing to re-seal over them "
                "(files preserved; investigate, then use `biofax sim-archive seal --force` to re-seal explicitly)",
            )
        if mp.is_file() and not force:
            try:
                cur = SimArchiveManifest.model_validate(_read_json(mp))
            except ValueError as exc:
                raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MANIFEST_FILENAME} is unreadable: {exc}") from exc
            if cur.compute_seal() != cur.manifest_seal:
                raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MANIFEST_FILENAME} seal mismatch; refusing to overwrite (use --force after investigating)")
            if cur.run_manifest_seal == man["manifest_seal"]:
                return cur
        spec = build_model_spec(bioir, results, man["init_lock_seal"])
        spec_bytes = model_spec_bytes(spec)
        archetypes = list(spec["archetypes"])
        growth = growth_model_of(spec)
        scope = str(results.get("certification_scope", ""))
        manifest = SimArchiveManifest(
            project_id=project_id, run_id=str(man["run_id"]), verdict=str(man["verdict"]),
            certification_scope=scope, scope_qualifier=scope_qualifier_for(str(man["chassis_profile"]), scope, growth), growth_model=growth,  # type: ignore[arg-type]
            chassis_profile=str(man["chassis_profile"]),
            bioir_seal=str(man["bioir_seal"]), system_ir_seal=(man.get("receipt_seals") or {}).get("system_ir (0x02)"),
            init_lock_seal=str(man["init_lock_seal"]), dossier_seal=str(man["dossier_seal"]),
            data_packs_lock_seal=str(man["data_packs_lock_seal"]), run_manifest_seal=str(man["manifest_seal"]),
            assumptions_ledger_digest=_ledger_digest(bioir), model_spec_seal=seal_bytes(SealTag.SIM_ARCHIVE_ARTIFACT, spec_bytes),
            active_archetypes=archetypes, domain_box=build_certified_domain_box(results["lock"], str(man["init_lock_seal"]), growth),
            functions=derive_supported_functions(archetypes), artifacts={MODEL_SPEC_FILE: seal_bytes(SealTag.SIM_ARCHIVE_ARTIFACT, spec_bytes)},
            targets=_initial_targets(archetypes, len(spec["rxn_ids"])), created_at=time.time(),
            tier1_seconds=round(time.perf_counter() - t0, 4),
        ).sealed()
        for stale in arch.glob("sim_*.zip") if arch.is_dir() else []:
            stale.unlink(missing_ok=True)
        _atomic_write(arch / MODEL_SPEC_FILE, spec_bytes)
        _atomic_write(mp, _manifest_bytes(manifest))
    return manifest


def verify_sim_archive_manifest(pdir: Path, packs_dir: Path | None) -> tuple[SimArchiveManifest, dict[str, Any]]:
    """Full fail-closed verification (audit + manifest + spec + zips). Returns (manifest, parsed model spec)."""
    bioir, _results, man = verify_archive_eligibility(pdir, packs_dir)
    return verify_archive_dir(pdir, man, bioir)


def _write_manifest_update(pdir: Path, mutate: Callable[[SimArchiveManifest], SimArchiveManifest]) -> SimArchiveManifest:
    arch = archive_dir(pdir)
    with ab.file_lock(arch / ".lock"):
        cur = SimArchiveManifest.model_validate(_read_json(arch / MANIFEST_FILENAME))
        if cur.compute_seal() != cur.manifest_seal:
            raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MANIFEST_FILENAME} seal mismatch")
        new = mutate(cur).sealed()
        _atomic_write(arch / MANIFEST_FILENAME, _manifest_bytes(new))
    return new


# ----------------------------------------------------------------------------------------------- execution
_runtime_cache: dict[str, ArchiveRuntime] = {}
_runtime_lock = threading.Lock()


def _runtime_for(spec_seal: str, spec: dict[str, Any]) -> ArchiveRuntime:
    with _runtime_lock:
        rt = _runtime_cache.get(spec_seal)
        if rt is None:
            if len(_runtime_cache) > 16:
                _runtime_cache.clear()
            rt = _runtime_cache[spec_seal] = ArchiveRuntime(spec)
        return rt


def scope_fields(manifest: SimArchiveManifest) -> dict[str, Any]:
    """Honest scope of every simulator answer: how mu_min is modelled and what the LP-only evaluation omits (SIM-09 / SIM-11)."""
    return {
        "growth_model": manifest.growth_model, "mu_min_binding": manifest.growth_model != "none",
        "growth_note": growth_note_for(manifest.growth_model), "scope_caveat": scope_caveat_for(manifest.active_archetypes),
        "certification_scope": manifest.certification_scope, "scope_qualifier": manifest.scope_qualifier,
    }


def _run_archived_core(pdir: Path, packs_dir: Path | None, function: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    manifest, spec = verify_sim_archive_manifest(pdir, packs_dir)
    fn_ok = {f.name: f for f in manifest.functions}
    if function in fn_ok and not fn_ok[function].enabled:
        raise ArchiveAdmissionError("SIM_FUNCTION_DISABLED", fn_ok[function].reason or f"function {function} is disabled for this model")
    try:
        resp = _runtime_for(manifest.model_spec_seal, spec).run(function, args)
    except SimError as exc:
        if exc.code in ("SIM_FUNCTION_DISABLED",):
            raise ArchiveAdmissionError(exc.code, exc.message) from exc
        raise ValueError(f"{exc.code}: {exc.message}") from exc
    resp["manifest_seal"] = manifest.manifest_seal
    resp["model_seal"] = manifest.model_spec_seal
    resp["certified_domain"] = manifest.domain_box.model_dump(mode="json")
    resp.update(scope_fields(manifest))
    return resp


def run_archived_simulator(pdir: Path, packs_dir: Path | None, function: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """The single entry point of every surface (HTTP, CLI, slash commands): hybrid projects additionally couple the zero-token
    process-system probe (with optional hardware setpoints) to the metabolic probe; default-off projects are untouched."""
    hyb = _hybrid_blocks(pdir)
    if hyb is None:
        return _run_archived_core(pdir, packs_dir, function, args)
    a = dict(args) if isinstance(args, dict) else {}
    hardware = a.pop("hardware", None)
    if hardware is not None and not isinstance(hardware, dict):
        raise ValueError("BAD_ARGUMENT: 'hardware' must be an object of {name: number}")
    out = _run_archived_core(pdir, packs_dir, function, a)
    if function == "probe" and out.get("ok") and isinstance(out.get("result"), dict):
        res = out["result"]
        v, mu = res.get("v_prod_max"), res.get("mu_min", 0.0)
        if v is None:
            res["hybrid"] = {"solve_status": "SKIPPED", "reason": f"metabolic model is {res.get('fba_status')} at this operating point", "llm_tokens_used": 0}
        else:
            hp = run_hybrid_probe(hyb[0], float(v), float(mu), hardware)
            res["hybrid"] = hp
            if hp["domain_status"] == OUT_OF_DOMAIN:
                dc = out.get("domain_check") or {}
                dc["in_certified_domain"], dc["status_tag"] = False, OUT_OF_DOMAIN
                dc["violations"] = [*dc.get("violations", []), *hp["violations"]]
                out["domain_check"], out["domain_status"] = dc, OUT_OF_DOMAIN
    return out


def _hybrid_blocks(pdir: Path) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(hybrid IR json, run_results hybrid block) for a certified hybrid project; None for every default-off project."""
    ir_p, res_p = pdir / "model" / "hybrid_ir.json", pdir / "run_results.json"
    if not (ir_p.is_file() and res_p.is_file()):
        return None
    try:
        hyb = json.loads(res_p.read_text(encoding="utf-8")).get("hybrid")
        if not hyb or hyb.get("status") != "PASS":
            return None
        return json.loads(ir_p.read_text(encoding="utf-8")), hyb
    except (OSError, ValueError):
        return None



# ------------------------------------------------------------------------------------------- compilation
def compile_cache_key(model_spec_seal: str, lang: str) -> str:
    """model_spec_seal | toolchain version | emitter version: a READY target carrying the same key needs no rebuild."""
    tc = toolchains().get(lang) or {}
    return f"{model_spec_seal}|{tc.get('toolchain') or lang}|{emitter_version()}"


def compile_polyglot_target(
    pdir: Path, project_id: str, packs_dir: Path | None, lang: str, *, emit: EmitFn | None = None, job_id: str | None = None,
    timeout_s: float | None = None, force_rebuild: bool = False,
) -> SimTargetBuildState:
    """Tier-2: emit -> compile -> 32-point parity gate -> clean zip -> leak scan -> seal, recorded in the manifest and the job table."""
    if lang not in TARGET_LANGS:
        raise ValueError(f"Unknown simulator language '{lang}'")
    say: EmitFn = emit or (lambda _t, _d, _term: None)
    manifest, spec = verify_sim_archive_manifest(pdir, packs_dir)
    check_archetype_support(spec["archetypes"], lang, len(spec["rxn_ids"]))  # SimArchetypeUnsupportedError -> 422
    cur = manifest.targets.get(lang)
    if not force_rebuild and cur is not None and cur.status == "READY" and cur.cache_key == compile_cache_key(manifest.model_spec_seal, lang):
        return cur  # cache hit (same sealed model + toolchain + emitter version); the verified zip is untouched
    job = job_id or f"simjob_{project_id}_{lang}_{int(time.time() * 1000)}"
    reqs, _ = parity_requests(spec)
    expected = ArchiveRuntime(spec).batch(reqs)
    digest = manifest.model_spec_seal

    def record(status: str, **payload: Any) -> None:
        with StateDB(pdir / "state.db") as db:
            db.upsert_sim_compile_job(job, project_id, manifest.run_id, lang, digest, status, payload)

    def progress(stage: str, pct: float, detail: str) -> None:
        record("PARITY_CHECKING" if stage in ("parity", "zip") else "COMPILING", stage=stage, pct=pct)
        say("sim_compile_progress", {"job_id": job, "project_id": project_id, "target": lang, "stage": stage, "pct": pct, "detail": detail}, False)

    record("COMPILING", stage="queued", pct=0.0)
    say("sim_compile_started", {"job_id": job, "project_id": project_id, "target": lang, "model_spec_seal": digest}, False)
    arch = archive_dir(pdir)
    try:
        out = ab.build_target(lang, spec, reqs, expected, dest_zip=arch / f"sim_{lang}.zip", progress=progress,
                              forbidden_paths=_workspace_literals(pdir, packs_dir), timeout_s=timeout_s, force_rebuild=force_rebuild)
    except SimBuildTimeoutError as exc:
        record("TIMEOUT", error_code=exc.code, detail=exc.detail)
        say("sim_compile_failed", {"job_id": job, "project_id": project_id, "target": lang, "code": exc.code, "message": exc.detail}, True)
        raise
    except SimArchetypeUnsupportedError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", "SIM_BUILD_FAILED")
        record("FAILED", error_code=code, detail=str(exc)[:500])
        say("sim_compile_failed", {"job_id": job, "project_id": project_id, "target": lang, "code": code, "message": str(exc)[:500]}, True)
        raise
    if out.status == "UNSUPPORTED_TOOLCHAIN":
        record("UNSUPPORTED_TOOLCHAIN", detail=out.detail)
        state = SimTargetBuildState(target_lang=lang, status="UNSUPPORTED_TOOLCHAIN", detail=out.detail, updated_at=time.time())
        say("sim_compile_failed", {"job_id": job, "project_id": project_id, "target": lang, "code": "UNSUPPORTED_TOOLCHAIN", "message": out.detail}, True)
        return state
    if out.status != "READY":
        record("FAILED", error_code="PARITY_FAILED", detail=out.detail)
        state = SimTargetBuildState(target_lang=lang, status="FAILED", detail=out.detail, parity=out.parity, build_seconds=out.build_seconds,
                                    toolchain=out.toolchain, content_digest=out.content_digest, updated_at=time.time())
        _write_manifest_update(pdir, lambda m: m.model_copy(update={"targets": {**m.targets, lang: state}}))
        say("sim_compile_failed", {"job_id": job, "project_id": project_id, "target": lang, "code": "PARITY_FAILED", "message": out.detail}, True)
        return state
    state = SimTargetBuildState(
        target_lang=lang, status="READY", zip_name=out.zip_name, zip_seal=out.zip_seal, zip_bytes=len(out.zip_bytes or b""),
        content_digest=out.content_digest, build_seconds=round(out.build_seconds, 3), toolchain=out.toolchain, parity=out.parity,
        updated_at=time.time(), cache_key=compile_cache_key(manifest.model_spec_seal, lang),
    )
    _write_manifest_update(pdir, lambda m: m.model_copy(update={"targets": {**m.targets, lang: state}}))
    record("READY", zip_seal=out.zip_seal, build_seconds=state.build_seconds)
    say("sim_compile_completed", {"job_id": job, "project_id": project_id, "target": lang, "build_seconds": state.build_seconds,
                                   "parity": state.parity.model_dump(mode="json") if state.parity else None, "zip_bytes": state.zip_bytes,
                                   "zip_seal": state.zip_seal, "toolchain": state.toolchain}, True)
    return state


class BoundedSimCompileQueue:
    """One compile at a time (cargo/g++ are memory hungry); duplicate (project, target) requests share a single future."""

    def __init__(self, max_workers: int = 1) -> None:
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="biofax-simbuild")
        self._pending: dict[tuple[str, str], tuple[str, Future[Any]]] = {}
        self._lock = threading.Lock()

    def submit(self, key: tuple[str, str], job_id: str, fn: Callable[[], Any]) -> tuple[str, Future[Any], bool]:
        with self._lock:
            cur = self._pending.get(key)
            if cur is not None and not cur[1].done():
                return cur[0], cur[1], False
            fut = self._pool.submit(fn)
            self._pending[key] = (job_id, fut)
            fut.add_done_callback(lambda _f, k=key: self._drop(k))
            return job_id, fut, True

    def _drop(self, key: tuple[str, str]) -> None:
        with self._lock:
            cur = self._pending.get(key)
            if cur is not None and cur[1].done():
                self._pending.pop(key, None)

    def is_active(self, key: tuple[str, str]) -> bool:
        with self._lock:
            cur = self._pending.get(key)
            return cur is not None and not cur[1].done()

    def active_job(self, key: tuple[str, str]) -> str | None:
        with self._lock:
            cur = self._pending.get(key)
            return cur[0] if cur is not None and not cur[1].done() else None


# ---------------------------------------------------------------------------------------------- facade
_toolchain_memo: tuple[float, dict[str, dict[str, Any]]] | None = None


def toolchains() -> dict[str, dict[str, Any]]:
    global _toolchain_memo
    now = time.time()
    if _toolchain_memo is None or now - _toolchain_memo[0] > 30:
        _toolchain_memo = (now, ab.probe_toolchains())
    return _toolchain_memo[1]


def _public_target(st: SimTargetBuildState | None, lang: str, tc: dict[str, Any], job: dict[str, Any] | None, support_reason: str | None) -> dict[str, Any]:
    d: dict[str, Any] = st.model_dump(mode="json") if st is not None else {"target_lang": lang, "status": "NOT_BUILT"}
    if support_reason is not None:
        d.update(status="UNSUPPORTED_ARCHETYPE", detail=support_reason)
    elif d["status"] in ("NOT_BUILT", "FAILED") and not tc.get("available", False):
        d.update(status="UNSUPPORTED_TOOLCHAIN", detail=str(tc.get("detail", "toolchain unavailable")))
    if job is not None and support_reason is None:
        if job["status"] in ACTIVE_JOB:
            d.update(status="COMPILING", job_id=job["job_id"], stage=job["payload"].get("stage"), pct=job["payload"].get("pct"))
        elif job["status"] in ("INTERRUPTED", "TIMEOUT") and d["status"] != "READY":
            d.update(status=job["status"], detail=str(job["payload"].get("error_code") or job["payload"].get("detail") or ""))
    d["toolchain_available"] = bool(tc.get("available", False))
    d["download_ready"] = d["status"] == "READY"
    return d


class SimArchiveService:
    """Per-server facade owned by `ProjectService`."""

    def __init__(self, project_dir: Callable[[str], Path], packs_dir: Callable[[], Path | None], publish: Callable[..., Any], auto_compile: str = "python") -> None:
        self._project_dir, self._packs_dir, self._publish = project_dir, packs_dir, publish
        self.auto_compile = auto_compile  # none | python | all
        self.queue = BoundedSimCompileQueue(max_workers=1)
        self._rail_cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}

    # -- paths / state --------------------------------------------------------------------------------
    def _pdir(self, project_id: str) -> Path:
        p = self._project_dir(project_id)
        if not (p / "project_meta.json").exists():
            raise FileNotFoundError(f"Project not found: {project_id}")
        return p

    def recover(self, projects_dir: Path) -> list[str]:
        """Server start: jobs a killed process left QUEUED/COMPILING become INTERRUPTED (retryable, honestly reported)."""
        recovered: list[str] = []
        for p in sorted(projects_dir.iterdir()):
            db = p / "state.db"
            if p.is_dir() and db.is_file():
                try:
                    with StateDB(db) as s:
                        recovered += s.recover_interrupted_sim_jobs()
                except Exception:  # noqa: BLE001 - a damaged ledger is reported by `audit`, never blocks server start
                    log.warning("could not recover sim jobs in %s", p.name, exc_info=True)
        return recovered

    def ensure_archive(self, project_id: str) -> tuple[Path, SimArchiveManifest]:
        """Verified manifest; a certified legacy project with no archive yet is auto-sealed (Tier-1) on first use."""
        pdir = self._pdir(project_id)
        if not (archive_dir(pdir) / MANIFEST_FILENAME).is_file():
            # auto-seal ONLY a genuinely absent archive; a populated sim_archive/ without its manifest is tamper evidence
            seal_tier1_archive(pdir, project_id, self._packs_dir())
        manifest, _ = verify_sim_archive_manifest(pdir, self._packs_dir())
        return pdir, manifest

    def _jobs(self, pdir: Path, project_id: str) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        if (pdir / "state.db").is_file():
            try:
                with StateDB(pdir / "state.db") as db:
                    for j in db.list_sim_compile_jobs(project_id):
                        latest[j["target_lang"]] = j
            except Exception:  # noqa: BLE001
                log.warning("could not read sim jobs for %s", project_id, exc_info=True)
        return latest

    # -- public views ---------------------------------------------------------------------------------
    def get_simulator(self, project_id: str) -> dict[str, Any]:
        pdir = self._pdir(project_id)
        try:
            pdir_, manifest = self.ensure_archive(project_id)
        except ArchiveAdmissionError as exc:
            return {"ready": False, "state": "LOCKED", "code": exc.code, "detail": exc.detail, "project_id": project_id}
        spec = json.loads((archive_dir(pdir_) / MODEL_SPEC_FILE).read_text(encoding="utf-8"))
        jobs, tcs = self._jobs(pdir, project_id), toolchains()
        support = support_matrix_for(manifest.active_archetypes, len(spec["rxn_ids"]))
        targets = {lang: _public_target(manifest.targets.get(lang), lang, tcs[lang], jobs.get(lang), support[lang]) for lang in TARGET_LANGS}
        for lang in TARGET_LANGS:
            aj = self.queue.active_job((project_id, lang))
            if aj and support[lang] is None:
                targets[lang].update(status="COMPILING", job_id=aj)
        return {
            "ready": True, "state": "SEALED", "project_id": project_id, "schema": manifest.schema_version, "manifest_seal": manifest.manifest_seal,
            "verdict": manifest.verdict, **scope_fields(manifest), "bioir_seal": manifest.bioir_seal,
            "init_lock_seal": manifest.init_lock_seal, "model_spec_seal": manifest.model_spec_seal, "run_id": manifest.run_id,
            "active_archetypes": manifest.active_archetypes, "domain_box": manifest.domain_box.model_dump(mode="json"),
            "functions": [f.model_dump(mode="json") for f in manifest.functions], "targets": targets,
            "lock": spec["lock"], "reactions": [r for r, ex in zip(spec["rxn_ids"], spec["is_exchange"]) if not ex],
            "tier1_seconds": manifest.tier1_seconds, "native_runtime": native_status(),
            **({"hybrid": {**hybrid_info(h[0]), "status": h[1]["status"], "operating_point": h[1].get("operating_point"),
                          "design_hardware": (h[1].get("design") or {}).get("hardware")}}
               if (h := self._hybrid_of(pdir_)) is not None else {}),
        }

    @staticmethod
    def _hybrid_of(pdir: Path) -> tuple[dict[str, Any], dict[str, Any]] | None:
        return _hybrid_blocks(pdir)

    def run(self, project_id: str, function: str, args: dict[str, Any] | None) -> dict[str, Any]:
        pdir = self._pdir(project_id)
        self.ensure_archive(project_id)
        return run_archived_simulator(pdir, self._packs_dir(), function, args)

    def _rail_signature(self, pdir: Path) -> tuple[Any, ...]:
        """Cache key over every input the rail verdict depends on, incl. the SQLite WAL and the sealed data packs."""
        packs = self._packs_dir()
        files = [pdir / "run_manifest.json", pdir / "run_results.json", pdir / "PATHWAY_DOSSIER.md", pdir / BIOIR_FILE, pdir / "state.db",
                 pdir / "state.db-wal", archive_dir(pdir) / MANIFEST_FILENAME, archive_dir(pdir) / MODEL_SPEC_FILE,
                 *sorted(archive_dir(pdir).glob("sim_*.zip"))]
        if packs is not None:
            files.append(Path(packs) / "DATA_PACKS.lock")
        return tuple((f.name, f.stat().st_mtime_ns, f.stat().st_size) if f.exists() else (f.name, 0, 0) for f in files)

    def summary_for_rail(self, project_id: str, status: str | None = None) -> dict[str, Any]:
        """Cheap, cached, READ-ONLY rail summary (a GET never seals or rewrites anything).

        `ready` is True only for a fully verified archive (never for infeasible/draft/tampered). A certified legacy project
        that has no `sim_archive/` yet reports `reason=ARCHIVE_MISSING`; it is sealed lazily when its Workbench is opened.
        """
        pdir = self._project_dir(project_id)
        if status is not None and status not in CERTIFIED_SIM_VERDICTS:
            return {"ready": False, "manifest_seal": None, "functions_enabled": [], "targets": {}}
        sig = self._rail_signature(pdir)
        hit = self._rail_cache.get(project_id)
        if hit is not None and hit[0] == sig:
            return hit[1]
        try:
            manifest, _ = verify_sim_archive_manifest(pdir, self._packs_dir())
            out = {"ready": True, "tampered": False, "manifest_seal": manifest.manifest_seal, "functions_enabled": manifest.enabled_functions(),
                   "targets": {k: v.status for k, v in manifest.targets.items()}}
        except ArchiveAdmissionError as exc:
            out = {"ready": False, "manifest_seal": None, "functions_enabled": [], "targets": {}, "reason": exc.code,
                   "tampered": exc.code in ("AUDIT_FAILED", "ARCHIVE_TAMPERED", "ARCHIVE_STALE"), "detail": exc.detail}
        self._rail_cache[project_id] = (self._rail_signature(pdir), out)
        return out

    # -- compile / download ---------------------------------------------------------------------------
    def compile(self, project_id: str, lang: str, *, wait: bool = False, timeout_s: float | None = None,
                force_rebuild: bool = False) -> dict[str, Any]:
        if lang not in TARGET_LANGS:
            raise ValueError(f"Unknown simulator language '{lang}'")
        pdir, manifest = self.ensure_archive(project_id)  # admission first: 422 for anything uncertified or tampered
        spec = json.loads((archive_dir(pdir) / MODEL_SPEC_FILE).read_text(encoding="utf-8"))
        check_archetype_support(manifest.active_archetypes, lang, len(spec["rxn_ids"]))
        st = manifest.targets.get(lang)
        if (not force_rebuild and st is not None and st.status == "READY" and st.cache_key == compile_cache_key(manifest.model_spec_seal, lang)
                and not self.queue.is_active((project_id, lang))):
            # cache hit: same sealed model, toolchain and emitter version -> the sealed, parity-checked zip (already re-verified by
            # ensure_archive) is returned in milliseconds; `force_rebuild: true` is the explicit way to rebuild anyway
            return {"job_id": None, "stream_id": None, "status": "READY", "target": lang, "state": st.model_dump(mode="json"), "cache_hit": True}
        job = f"simjob_{project_id}_{lang}_{int(time.time() * 1000)}"
        packs = self._packs_dir()

        def emit(event_type: str, data: dict[str, Any], terminal: bool) -> None:
            self._publish(data.get("job_id", job), event_type, data, terminal=terminal)

        def work() -> SimTargetBuildState:
            return compile_polyglot_target(pdir, project_id, packs, lang, emit=emit, job_id=job, timeout_s=timeout_s, force_rebuild=force_rebuild)

        job_id, fut, fresh = self.queue.submit((project_id, lang), job, work)
        if not fresh:
            if wait:  # join the build that is already running (e.g. the post-run auto-compile) instead of returning early
                state = fut.result()
                return {"job_id": job_id, "stream_id": job_id, "status": state.status, "target": lang, "state": state.model_dump(mode="json"),
                        "cache_hit": False, "deduplicated": True}
            return {"job_id": job_id, "stream_id": job_id, "status": "COMPILING", "target": lang, "deduplicated": True}
        self._publish(job_id, "sim_compile_queued", {"job_id": job_id, "project_id": project_id, "target": lang}, terminal=False)
        if wait:
            state = fut.result()  # re-raises SimBuildTimeoutError / ExportLeakDetectedError etc. for typed HTTP mapping
            return {"job_id": job_id, "stream_id": job_id, "status": state.status, "target": lang, "state": state.model_dump(mode="json"), "cache_hit": False}
        return {"job_id": job_id, "stream_id": job_id, "status": "QUEUED", "target": lang}

    def download(self, project_id: str, lang: str) -> tuple[str, bytes]:
        if lang not in TARGET_LANGS:
            raise ValueError(f"Unknown simulator language '{lang}'")
        pdir, manifest = self.ensure_archive(project_id)
        spec = json.loads((archive_dir(pdir) / MODEL_SPEC_FILE).read_text(encoding="utf-8"))
        check_archetype_support(manifest.active_archetypes, lang, len(spec["rxn_ids"]))
        st = manifest.targets.get(lang)
        if (st is None or st.status != "READY") and lang == "python":
            self.compile(project_id, "python", wait=True)  # the Python target builds in well under a second: serve it on demand
            pdir, manifest = self.ensure_archive(project_id)
            st = manifest.targets.get(lang)
        if st is None or st.status != "READY":
            from biofax_agent.schemas.errors import RunConflictError

            raise RunConflictError(f"SIM_TARGET_NOT_BUILT: the {lang} simulator has not been compiled and parity-checked yet; compile it first")
        zp = archive_dir(pdir) / (st.zip_name or f"sim_{lang}.zip")
        data = zp.read_bytes()
        if seal_bytes(SealTag.SIM_EXPORT_BUNDLE, data) != st.zip_seal:
            raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{zp.name} does not match its sealed digest (BLAKE3 0x34)")
        return f"{project_id}_sim_{lang}.zip", data

    def seal_after_run(self, project_id: str) -> SimArchiveManifest:
        """Auto-seal at run completion (Tier-1) and optionally enqueue the configured Tier-2 compiles."""
        pdir = self._project_dir(project_id)
        manifest = seal_tier1_archive(pdir, project_id, self._packs_dir(), force=True)
        wanted = {"none": (), "python": ("python",), "all": TARGET_LANGS}.get(self.auto_compile, ())
        for lang in wanted:
            if manifest.targets.get(lang) is not None and manifest.targets[lang].status == "NOT_BUILT":
                try:
                    self.compile(project_id, lang, wait=False)
                except Exception:  # noqa: BLE001 - auto-compile is best effort; the in-app simulator is already sealed and live
                    log.warning("auto-compile %s failed to enqueue for %s", lang, project_id, exc_info=True)
        return manifest


def simulator_summary_for_rail(service: SimArchiveService, project_id: str, status: str | None = None) -> dict[str, Any]:
    return service.summary_for_rail(project_id, status)


__all__ = [
    "simulator_summary_for_rail",
    "ArchiveAdmissionError", "BoundedSimCompileQueue", "SimArchiveService", "compile_polyglot_target", "run_archived_simulator",
    "seal_tier1_archive", "verify_archive_eligibility", "verify_sim_archive_manifest",
]
