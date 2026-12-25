"""Headless Layer 6 ProjectService shared by the CLI and the FastAPI web workspace.

Every run is the real `LiveVerificationPipeline` (live LLM CEGIS + deterministic solvers) executed on a
background worker; nothing in this module fabricates results, and every unavailable dependency is surfaced
as an explicit, structured error.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import math
import os
import re
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from biofax_agent.composition.hybrid_wiring import DOMAIN_BLURBS, domain_template
from biofax_agent.control.live_pipeline import RunLock, inferred_assumptions_digest  # noqa: F401
from biofax_agent.control.llm_two_stage import PLAN_SYSTEM, ProviderError
from biofax_agent.control.preflight_scope import (
    check_growth_model,
    pack_species_terms,
    run_preflight_scope,
    run_species_preflight,
)
from biofax_agent.governance.budget_governor import (
    BudgetGovernor,
    reconcile_workspace_holds,
    worst_case_spend_note,
)
from biofax_agent.hypo_verify.ir.capabilities import CERTIFIED_PROOF_MODES, UniversalArchetype
from biofax_agent.schemas.bioir import ALLOWLISTED_CHASSIS_PROFILES, BioIR
from biofax_agent.schemas.errors import (
    AssumptionsMismatchError,
    AuditFailedError,
    ExportUnsupportedError,
    LiveRunBlockedError,
    PreflightRefusalError,
    RunConflictError,
)
from biofax_agent.schemas.hybrid import ALLOWLISTED_HYBRID_DOMAINS, CouplingMode
from biofax_agent.schemas.math_ops import ARB_PRECISION_LADDER, MATH_OP_REGISTRY, NEW_PRIMITIVES
from biofax_agent.schemas.sim_archive import TARGET_LANGS
from biofax_agent.service.archive_integrity import (
    archive_dir,
    archive_has_content,
    bundle_archive_files,
    verify_archive_dir,
)
from biofax_agent.service.audit import (
    BIOIR_FILE,
    LEDGER_SNAPSHOT_FILE,
    RESULTS_FILE,
    audit_workspace,
    ledger_snapshot,
)
from biofax_agent.service.hybrid_service import (
    contract_from_spec,
    contract_preview,
    load_contract_input,
    meta_fields,
    run_hybrid_probe,
    save_contract_input,
)
from biofax_agent.service.probe_service import run_model_probe
from biofax_agent.service.run_manager import CERT_SCOPE_PATHWAY_ONLY, LiveConfig, RunManager
from biofax_agent.service.sim_archive_service import SimArchiveService, toolchains
from biofax_agent.service.sse_v2 import SSEEventBroker
from biofax_agent.service.validation import MAX_DIRECTIVE_CHARS, MAX_NAME_CHARS, validate_directive
from biofax_agent.sim.exporters.sbml_l3 import export_sbml_l3
from biofax_agent.sim.exporters.standalone import export_standalone_python
from biofax_agent.sim.native_runtime import native_status
from biofax_agent.storage.sealing import SealTag, seal_jcs
from biofax_agent.storage.state_db import StateDB

_SECRET_PATTERN = re.compile(
    r"(sk-[A-Za-z0-9]{10,}|AIza[A-Za-z0-9_-]{10,}|DEEPSEEK_API_KEY|/home/[^/\s\"']+|/Users/[^/\s\"']+|/root/[^/\s\"']+"
    r"|/tmp/[^\s\"']+|/content/[^\s\"']+|/var/folders/[^\s\"']+|[A-Za-z]:\\Users\\[^\\\s\"']+)"
)
_UPTAKE_RE = re.compile(r"\(\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*mmol", re.IGNORECASE)
AERATION_REGIMES = ("anaerobic_batch", "aerobic_batch", "microaerobic")
UPTAKE_RANGE = (0.0, 1000.0)  # exclusive lower bound, inclusive upper bound
DEFAULT_PROD_MIN = 1.0
DEFAULT_BUDGET_USD = 0.75
SEALED_BUNDLE_FILES = ("PATHWAY_DOSSIER.md", "run_manifest.json", BIOIR_FILE, RESULTS_FILE)
HYBRID_SEALED_BUNDLE_FILES = ("model/hybrid_contract.json", "model/hybrid_ir.json")  # shipped byte-exact only for hybrid runs
TEXT_BUNDLE_FILES = ("METABOLIC_SPEC.md", "PROGRESS_LOG.md")
HYBRID_TEXT_BUNDLE_FILES = ("HYBRID_TECH_SPEC.md",)
DEFAULT_UPTAKE = 10.0
DEFAULT_MU_MIN = 0.2
PLAN_BUDGET_USD = 0.05
def _species_clarification(field: str, raw: str, idx: dict[str, Any], limit: int = 6) -> dict[str, Any]:
    """Deterministic nearest-sealed-species suggestions (difflib over names + symbols) for an unresolved planner field."""
    import difflib

    labels: dict[str, str] = {}
    for sym, rec in idx.items():
        if rec.get("pmf_proton_role") == "translocated_pmf":
            continue
        for n in [sym, *[str(x) for x in rec.get("names", [])]]:
            labels[n.lower()] = sym
    close = difflib.get_close_matches(raw.lower(), list(labels), n=limit * 3, cutoff=0.4)
    seen: list[str] = []
    for c in close:
        if labels[c] not in seen:
            seen.append(labels[c])
    pool = seen[:limit] or sorted(idx)[:limit]
    options = [{"symbol": sym, "label": str((idx[sym].get("names") or [sym])[0])} for sym in pool]
    return {"field": field, "question": f"'{raw}' is not in the sealed metabolite pack. Which species did you mean for {field.replace('_', ' ')}?", "options": options}


_PROJECT_TAG = re.compile(r"@project:([A-Za-z0-9_]+)")
INTENT_MODES = ("auto", "iterate", "ask", "resume")


def _sanitize_text(text: str) -> str:
    return _SECRET_PATTERN.sub("[REDACTED]", text)


def parse_uptake(feedstock_text: str, default: float = DEFAULT_UPTAKE) -> float:
    """Feedstock uptake ceiling from text such as 'D-Glucose (10.0 mmol/gDW/h)'.

    A stated ceiling outside (0, 1000] mmol/gDW/h is refused (never silently replaced by the default): a negative or zero number
    that used to fail the pattern fell back to 10 without any notice.
    """
    m = _UPTAKE_RE.search(feedstock_text or "")
    if not m:
        return default
    val = float(m.group(1))
    if not (UPTAKE_RANGE[0] < val <= UPTAKE_RANGE[1]):
        raise ValueError(f"feedstock uptake ceiling must be greater than 0 and at most {UPTAKE_RANGE[1]:g} mmol/gDW/h (got {val:g})")
    return val


def _num(payload: dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(payload.get(key, default))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"'{key}' must be a number") from exc
    if not (lo <= val <= hi) or val != val:
        raise ValueError(f"'{key}' must be within [{lo}, {hi}]")
    return val


def _same_number(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-12)


_NUM = r"(\d+(?:\.\d+)?)"
_SEP = r"\s*(?:to|of|at|is|be|=|:|>=|<=|\u2265|\u2264|~|\u2248)?\s*"
_ITERATE_BOUND_PATTERNS: dict[str, re.Pattern[str]] = {
    "mu_min": re.compile(r"(?:\bmu[_\s-]?min\b|\bgrowth[\s-]*(?:rate|floor)(?:\s+floor)?\b|\bspecific growth rate\b|\u03bc[_\s-]?min\b)" + _SEP + _NUM, re.IGNORECASE),
    "uptake_max": re.compile(r"(?:\buptake(?:[_\s-]*(?:max|rate|ceiling|limit|cap))?\b)" + _SEP + _NUM, re.IGNORECASE),
    "prod_min": re.compile(r"(?:\bprod[_\s-]?min\b|\b(?:minimum|min)\s+(?:product\s+)?(?:flux|yield|production)\b|\bproduct(?:ion)?\s+(?:flux|floor|yield)\b)" + _SEP + _NUM, re.IGNORECASE),
}
_ITERATE_BOUND_LABELS = {"mu_min": "growth-rate floor (mu_min, 1/h)", "uptake_max": "feedstock uptake ceiling (mmol/gDW/h)", "prod_min": "minimum product flux (mmol/gDW/h)"}


def iterate_contradictions(directive: str, inherited: dict[str, float]) -> list[dict[str, Any]]:
    """Structured warnings for numbers an Iterate directive states that differ from the bounds the revision silently inherits.

    Pure, deterministic text inspection (no model call): an Iterate revision copies the parent's numeric bounds, so a directive such as
    "raise the growth rate to 0.25" would otherwise be accepted while the child keeps the parent's 0.2. Nothing is changed or blocked.
    """
    out: list[dict[str, Any]] = []
    for field, pat in _ITERATE_BOUND_PATTERNS.items():
        have = inherited.get(field)
        if have is None:
            continue
        for m in pat.finditer(directive or ""):
            want = float(m.group(1))
            if not _same_number(want, have):
                out.append({
                    "code": "ITERATE_INHERITED_BOUND_CONTRADICTION", "field": field, "inherited": have, "directive_value": want,
                    "message": f"The directive states {_ITERATE_BOUND_LABELS[field]} {want:g}, but this revision inherits the parent's {have:g}; "
                               f"the directive text does not change it. Edit the value in the form (or use Plan with Flash) to apply {want:g}.",
                })
                break  # one warning per field
    return out


def _number_in_text(value: float, text: str) -> bool:
    """True when `value` is written literally in `text` (so a planner number can be traced to the user's own words)."""
    for form in {f"{value:g}", repr(float(value)), str(value), f"{value:.6g}"}:
        if re.search(rf"(?<![\d.]){re.escape(form)}(?![\d])", text):
            return True
    return False


def _prefer_user_number(user: float | None, proposed: float, directive: str) -> float:
    """Planner numbers never silently replace a number the user entered: a different value is kept only when the goal text states it."""
    if user is None or _same_number(user, proposed):
        return proposed
    return proposed if _number_in_text(proposed, directive) else float(user)


def _directive_sha(directive: str) -> str:
    return hashlib.sha256(directive.strip().encode("utf-8")).hexdigest()


def _name_part(text: str) -> str:
    return re.sub(r"\(.*$", "", text or "").strip()


class ProjectService:
    """Headless project, planning, run, audit, probe, and export service."""

    def __init__(
        self,
        projects_dir: str | Path,
        max_run_usd: float | None = None,
        live: LiveConfig | None = None,
        auto_compile_sim: str = "python",
    ) -> None:
        self.projects_dir = Path(projects_dir)
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        env_max = float(os.environ.get("BIOFAX_WEB_MAX_RUN_USD", "10.0"))
        self.max_run_usd = max_run_usd if max_run_usd is not None else env_max
        self.live = live or LiveConfig()
        self.sse = SSEEventBroker(persist_dir=self.projects_dir / ".events")
        self._meta_lock = threading.RLock()
        self.sim = SimArchiveService(
            self._project_dir, lambda: self.live.resolve_packs_dir(self.live.packs_dir), self.sse.publish, auto_compile=auto_compile_sim
        )
        self.sim.recover(self.projects_dir)
        self.runs = RunManager(self.projects_dir, self.live, self.sse, self._update_meta, self._project_dir, on_certified=self._seal_simulator)

    # ------------------------------------------------------------------------------ plumbing
    def chassis_capabilities(self) -> dict[str, dict[str, Any]]:
        """Per-chassis capabilities read from the sealed packs (never hard-coded per chassis)."""
        out: dict[str, dict[str, Any]] = {}
        try:
            loader = self.live.loader()
        except Exception:  # noqa: BLE001 - packs problems surface via live.readiness(); capabilities degrade to unknown
            loader = None
        for name in ALLOWLISTED_CHASSIS_PROFILES:
            try:
                gem = loader.load_chassis_gem(name) if loader is not None else None
            except Exception:  # noqa: BLE001
                gem = None
            if gem is None:
                out[name] = {"has_growth_model": None, "default_mu_min": None, "gem_coupled": None}
                continue
            has_growth = gem.get("gam_atp_mmol_gdw") is not None
            out[name] = {
                "has_growth_model": has_growth,
                "default_mu_min": DEFAULT_MU_MIN if has_growth else 0.0,
                "gem_coupled": bool(gem.get("reactions")),  # a genome-scale reaction table is required to check host-GEM presence
                "certification_scope": "HOST_GEM" if gem.get("reactions") else CERT_SCOPE_PATHWAY_ONLY,
            }
        return out

    def require_growth_model(self, chassis: str, mu_min: float) -> None:
        """mu_min > 0 needs a sealed growth-associated ATP demand; refuse synchronously (HTTP 422) instead of 200-then-fail."""
        if mu_min <= 0:
            return
        check_growth_model(chassis, mu_min, self.chassis_capabilities().get(chassis, {}).get("has_growth_model"))

    def _species_preflight(self, chassis: str, feedstock: str, product: str, uptake: float | None, mu_min: float | None,
                           prod_min: float | None, *, require_resolved: bool = False) -> tuple[str | None, str | None]:
        """Shared zero-spend pack preflight (R-05); packs that cannot load are left to `live.readiness()` instead of masking it."""
        try:
            loader = self.live.loader()
            loader.species_index()
        except Exception:  # noqa: BLE001
            if require_resolved:
                raise
            return None, None
        return run_species_preflight(loader, chassis, feedstock, product, uptake, mu_min, prod_min, require_resolved=require_resolved)

    @staticmethod
    def sim_target_exportable(lang: str) -> bool:
        """A standalone simulator target can be produced here iff its toolchain exists (python is always available)."""
        return bool(toolchains().get(lang, {}).get("available"))

    def list_capabilities(self) -> dict[str, Any]:
        return {
            "archetypes": [a.value for a in UniversalArchetype],
            "chassis_profiles": list(ALLOWLISTED_CHASSIS_PROFILES),
            "chassis_capabilities": self.chassis_capabilities(),
            "proof_modes": {k.value: list(v) for k, v in CERTIFIED_PROOF_MODES.items()},
            "max_run_usd": self.max_run_usd,
            "composer": {  # single source of truth for the task composer's defaults and validation ranges (mirrors the server checks)
                "aeration_regimes": list(AERATION_REGIMES),
                "defaults": {"uptake_max": DEFAULT_UPTAKE, "prod_min": DEFAULT_PROD_MIN, "budget_cap_usd": min(DEFAULT_BUDGET_USD, self.max_run_usd)},
                "limits": {
                    "directive_max_chars": MAX_DIRECTIVE_CHARS, "name_max_chars": MAX_NAME_CHARS,
                    "uptake_max": [UPTAKE_RANGE[0], UPTAKE_RANGE[1]], "mu_min": [0.0, 10.0], "prod_min": [0.0, 1000.0],
                },
            },
            "live": self.live.readiness(),
            "exports": {"sbml": True, "bundle": True, **{lang: self.sim_target_exportable(lang) for lang in TARGET_LANGS}},
            "hybrid": {
                "default": False,
                "domains": [self._domain_capability(d) for d in (x.value for x in ALLOWLISTED_HYBRID_DOMAINS)],
                "coupling_modes": [m.value for m in CouplingMode],
            },
            "math_resilience": self._math_resilience(),
            "simulator_archive": {
                "schema": "biofax.sim_archive.v1", "auto_compile": self.sim.auto_compile,
                "targets": {k: bool(v.get("available")) for k, v in toolchains().items()},
            },
        }

    @staticmethod
    def _math_resilience() -> dict[str, Any]:
        arb_ok = importlib.util.find_spec("flint") is not None  # probed, never imported into the server process
        return {
            "arb_worker_available": arb_ok, "arb_precision_ladder": list(ARB_PRECISION_LADDER),
            "registered_ops_count": len(MATH_OP_REGISTRY), "new_primitives": list(NEW_PRIMITIVES),
        }

    @staticmethod
    def _domain_capability(domain: str) -> dict[str, Any]:
        tpl = domain_template(domain)
        blurb = DOMAIN_BLURBS[domain]
        lim = next(c for c in tpl.constraints if c.constraint_id == blurb["limit"])
        return {
            "domain": domain, "summary": blurb["summary"], "vars": blurb["vars"], "limit": blurb["limit"], "limit_default": lim.threshold,
            "limit_unit": lim.unit, "limit_comparator": lim.comparator, "coupling_mode": tpl.coupling_mode.value,
            "objectives": [o.objective_id for o in tpl.objectives],
        }

    def list_packs(self) -> dict[str, Any]:
        try:
            return self.live.loader().lock.model_dump(mode="json")
        except Exception as exc:  # explicit and structured, never a silent default
            raise LiveRunBlockedError("DATA_PACKS_INVALID", f"Data packs unavailable: {exc}", "Pass --packs with a valid DATA_PACKS.lock.") from exc

    def _known_terms(self) -> list[str] | None:
        """Sealed-pack species names (extra positive scope terms); None when the packs are unavailable (tokens only)."""
        try:
            return pack_species_terms(self.live.loader().species_index())
        except Exception:  # noqa: BLE001 - packs problems are reported by readiness(); scope falls back to the token gate
            return None

    def _project_dir(self, project_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", project_id)
        return self.projects_dir / safe

    def _meta_path(self, project_id: str) -> Path:
        return self._project_dir(project_id) / "project_meta.json"

    def _read_meta(self, project_id: str) -> dict[str, Any] | None:
        mp = self._meta_path(project_id)
        if not mp.exists():
            return None
        with self._meta_lock:
            meta = json.loads(mp.read_text(encoding="utf-8"))
        if meta.get("status") == "RUNNING" and self.runs.active_run(meta["project_id"]) is None:
            meta["status"] = "RUN_FAILED"
            meta["error"] = {
                "code": "RUN_INTERRUPTED",
                "message": "The server stopped before this run finished; no result was recorded.",
                "hint": "Start the run again.",
            }
        return meta

    def _update_meta(self, project_id: str, mutate: Any) -> None:
        mp = self._meta_path(project_id)
        with self._meta_lock:
            meta = json.loads(mp.read_text(encoding="utf-8"))
            mutate(meta)
            tmp = mp.with_suffix(".tmp")
            tmp.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, mp)

    def list_projects(self, include_trashed: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.projects_dir.iterdir()):
            if p.is_dir() and (p / "project_meta.json").exists():
                meta = self._read_meta(p.name)
                if meta is not None and (include_trashed or not meta.get("trashed", False)):
                    meta["simulator"] = self.sim.summary_for_rail(p.name, meta.get("status"))
                    self._stamp_integrity(meta)
                    out.append(meta)
        return out

    @staticmethod
    def _stamp_integrity(meta: dict[str, Any], corrupt: str | None = None) -> None:
        """`integrity: "TAMPERED"` (+ `integrity_error`) whenever a sealed artifact failed verification; absent otherwise."""
        sim = meta.get("simulator") or {}
        if corrupt or sim.get("tampered"):
            meta["integrity"] = "TAMPERED"
            meta["integrity_error"] = corrupt or f"{sim.get('reason')}: {sim.get('detail', '')}"

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        meta = self._read_meta(project_id)
        if meta is None:
            return None
        pdir = self._project_dir(project_id)

        def read(name: str) -> str:
            fp = pdir / name
            return fp.read_text(encoding="utf-8") if fp.exists() else ""

        meta["dossier_md"] = read("PATHWAY_DOSSIER.md")
        meta["metabolic_spec_md"] = read("METABOLIC_SPEC.md")
        meta["progress_log_md"] = read("PROGRESS_LOG.md")
        if meta.get("hybrid_mode"):  # hybrid projects only: the unsealed engineering note rides along
            meta["hybrid_tech_spec_md"] = read("HYBRID_TECH_SPEC.md")
        res_p = pdir / "run_results.json"
        corrupt: str | None = None
        if res_p.exists():
            try:
                r = json.loads(res_p.read_text(encoding="utf-8"))
                if not isinstance(r, dict):
                    raise ValueError("top-level JSON value is not an object")
                meta["results"] = {
                    k: r.get(k) for k in ("verdict", "cycles", "spent_usd", "cap_usd", "tokens", "product_flux", "mdf", "parity", "gates")
                }
                if "hybrid" in r:  # keys present ONLY for hybrid runs
                    meta["results"]["hybrid"] = r["hybrid"]
                    meta["results"]["refutations"] = r.get("refutations", [])
                    meta["results"]["cycle_log"] = r.get("cycle_log", [])
            except (ValueError, OSError) as exc:  # corruption is tamper evidence: open the project (HTTP 200) and say so, trust stays closed
                corrupt = f"run_results.json is unreadable ({type(exc).__name__}: {exc})"
                meta["results"] = None
        meta["simulator"] = self.sim.summary_for_rail(project_id, meta.get("status"))
        self._stamp_integrity(meta, corrupt)
        active = self.runs.active_run(project_id)
        if active:
            meta["active_run_id"] = active
            st = self.runs.get(active)
            if st is not None:  # the in-memory snapshot is fresher than the last mirrored project_meta.json write
                meta["live_telemetry"] = dict(st.telemetry)
        return meta

    # ------------------------------------------------------------------------------- projects
    def create_project(
        self,
        name: str,
        chassis_profile: str,
        directive: str,
        spec: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = spec or {}
        name, directive = validate_directive(name, directive)
        name = name or "Untitled Pathway"
        feedstock = str(spec.get("feedstock", "D-Glucose (10.0 mmol/gDW/h)"))
        product = str(spec.get("target_product", "Ethanol (CHEBI:16236)"))
        run_preflight_scope(chassis_profile=chassis_profile, directive=directive, known_terms=self._known_terms())
        mu_min = _num(spec, "mu_min", self.chassis_capabilities().get(chassis_profile, {}).get("default_mu_min") or 0.0, 0.0, 10.0)
        self.require_growth_model(chassis_profile, mu_min)
        contract = contract_from_spec(spec)  # None unless hybrid_mode is explicitly true; refuses out-of-scope / unit-mismatched contracts
        aeration = str(spec.get("aeration_regime", "anaerobic_batch"))
        if aeration not in AERATION_REGIMES:
            raise ValueError(f"aeration_regime must be one of: {', '.join(AERATION_REGIMES)}")
        uptake = parse_uptake(feedstock)  # refuses a stated ceiling that is zero, negative or above the physical range
        prod_min = _num(spec, "prod_min", DEFAULT_PROD_MIN, 0.0, 1000.0)
        self._species_preflight(chassis_profile, feedstock, product, uptake, mu_min, prod_min)  # REFUSED_IMPOSSIBLE (422) before any dir exists
        plan_digest = spec.get("assumptions_digest")
        if plan_digest:
            plan_file = self.projects_dir / ".plans" / f"{plan_digest[:32]}.json" if isinstance(plan_digest, str) else None
            if plan_file is None or not plan_file.exists():
                raise AssumptionsMismatchError("assumptions_digest does not match any ledger issued by /plan on this server")
            plan_rec = json.loads(plan_file.read_text(encoding="utf-8"))
            if plan_rec.get("digest") != plan_digest:
                raise AssumptionsMismatchError("assumptions_digest does not match any ledger issued by /plan on this server")
            planned_seal = plan_rec.get("hybrid_contract_seal")
            if planned_seal != (contract.contract_seal if contract is not None else None):
                raise AssumptionsMismatchError("the hybrid coupling contract differs from the one reviewed in /plan; re-plan and approve it")
            self._require_matches_plan(plan_rec, chassis_profile, directive, feedstock, product, uptake, mu_min, prod_min, aeration)
        pid = f"proj_{int(time.time() * 1000) % 10_000_000}_{uuid.uuid4().hex[:6]}"
        pdir = self._project_dir(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        meta = {
            "plan_digest": plan_digest or None,
            "project_id": pid,
            "name": name,
            "chassis_profile": chassis_profile,
            "directive": directive,
            "aeration_regime": aeration,
            "feedstock": feedstock,
            "target_product": product,
            "mu_min": mu_min,
            "prod_min": prod_min,
            "max_cycles": int(_num(spec, "max_cycles", 4, 1, 12)),
            "status": "DRAFT",
            "trashed": False,
            "created_at": time.time(),
            "run_count": 0,
            "pareto_points": [],
        }
        if contract is not None:
            meta.update(meta_fields(contract))
            save_contract_input(pdir, contract)
        self._meta_path(pid).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return meta

    def _set_trashed(self, project_id: str, value: bool) -> dict[str, Any] | None:
        if not self._meta_path(project_id).exists():
            return None
        self._update_meta(project_id, lambda m: m.update(trashed=value))
        return self._read_meta(project_id)

    def trash_project(self, project_id: str) -> dict[str, Any] | None:
        return self._set_trashed(project_id, True)

    def undo_trash_project(self, project_id: str) -> dict[str, Any] | None:
        return self._set_trashed(project_id, False)

    # ----------------------------------------------------------------------------------- plan
    def _planner_provider(self) -> tuple[Any, StateDB]:
        ready = self.live.readiness()
        blocking = [r for r in ready["reasons"] if r["code"] != "NATIVE_RUNTIME_UNAVAILABLE"]
        if blocking:
            r = blocking[0]
            raise LiveRunBlockedError(r["code"], r["message"], r.get("hint", ""))
        pdir = self.projects_dir / ".planner"
        pdir.mkdir(exist_ok=True)
        db = StateDB(pdir / f"plan_{uuid.uuid4().hex[:8]}.db")
        gov = BudgetGovernor(db, cap_usd=PLAN_BUDGET_USD)
        try:
            return self.live.make_factory()(gov), db
        except ProviderError as exc:
            db.close()
            raise LiveRunBlockedError(exc.code, exc.message, exc.hint) from exc

    def _require_matches_plan(
        self, plan_rec: dict[str, Any], chassis: str, directive: str, feedstock: str, product: str,
        uptake: float, mu_min: float, prod_min: float, aeration: str,
    ) -> None:
        """The reviewed ledger approves exactly the plan that produced it: any submitted parameter that diverges is HTTP 409."""
        planned = plan_rec.get("planned")
        if not isinstance(planned, dict):
            raise AssumptionsMismatchError("this assumptions_digest predates plan binding; re-plan and approve the new ledger")
        loader = self.live.loader()
        diverged: list[str] = []
        if planned.get("chassis_profile") != chassis:
            diverged.append("chassis_profile")
        if planned.get("directive_sha256") != _directive_sha(directive):
            diverged.append("directive")
        if loader.resolve_species(_name_part(feedstock)) != planned.get("feedstock_symbol") and loader.resolve_species(feedstock) != planned.get("feedstock_symbol"):
            diverged.append("feedstock")
        if loader.resolve_species(product) != planned.get("target_symbol") and loader.resolve_species(_name_part(product)) != planned.get("target_symbol"):
            diverged.append("target_product")
        for label, got, want in (("feedstock_uptake_max", uptake, planned.get("uptake_max")), ("mu_min", mu_min, planned.get("mu_min")),
                                 ("prod_min", prod_min, planned.get("prod_min"))):
            if not _same_number(got, want):
                diverged.append(label)
        if aeration != planned.get("aeration_regime"):
            diverged.append("aeration_regime")
        if diverged:
            raise AssumptionsMismatchError(
                f"submitted parameters diverge from the plan whose assumptions were reviewed ({', '.join(diverged)}); "
                "re-plan with Flash (or restore the planned values) and approve again"
            )

    def plan_with_flash(self, req: dict[str, Any]) -> dict[str, Any]:
        """Real Flash planning call: fills the 6-field plan and a sourced assumptions ledger for sign-off."""
        chassis = str(req.get("chassis_profile", "ecoli_iML1515"))
        _, directive = validate_directive(None, req.get("directive", ""))
        run_preflight_scope(
            chassis_profile=chassis,
            directive=directive,
            known_terms=self._known_terms(),
            feedstock_carbons=req.get("feedstock_carbons"),
            target_carbons=req.get("target_carbons"),
            max_feedstock_uptake=req.get("max_feedstock_uptake"),
            target_product_flux=req.get("target_product_flux"),
        )
        contract = contract_from_spec(req)  # hybrid preflight is free: out-of-scope domain / Q^7 mismatch refuses BEFORE the planner call
        budget = min(_num(req, "budget_cap_usd", DEFAULT_BUDGET_USD, 0.01, 1000.0), self.max_run_usd)
        # numbers the user typed are validated BEFORE the metered planner call (a bad value costs nothing and is never "repaired")
        req_uptake = parse_uptake(str(req.get("feedstock", "")), default=None)  # type: ignore[arg-type]
        req_mu = _num(req, "mu_min", DEFAULT_MU_MIN, 0.0, 10.0) if req.get("mu_min") is not None else None
        req_prod = _num(req, "prod_min", DEFAULT_PROD_MIN, 0.0, 1000.0) if req.get("prod_min") is not None else None
        req_aeration = str(req.get("aeration_regime") or "")
        if req_aeration and req_aeration not in AERATION_REGIMES:
            raise ValueError(f"aeration_regime must be one of: {', '.join(AERATION_REGIMES)}")
        # R-05: pack-only refusals on what the user already typed run BEFORE the metered planner call ($0.00, nothing written)
        self._species_preflight(chassis, str(req.get("feedstock", "")), str(req.get("target_product", "")), req_uptake, req_mu, req_prod)
        loader = self.live.loader()
        gem = loader.load_chassis_gem(chassis)
        idx = loader.species_index()
        provider, db = self._planner_provider()
        try:
            vocab = ", ".join(f"{s} ({'/'.join(r.get('names', [])[:1])})" for s, r in sorted(idx.items()))
            user = (
                f"Chassis: {chassis}\nModelling goal: {directive}\n"
                f"User-entered fields: feedstock={req.get('feedstock')!r}, target_product={req.get('target_product')!r}, "
                f"aeration_regime={req.get('aeration_regime')!r}, mu_min={req.get('mu_min')!r}, min_product_flux={req.get('prod_min')!r}\n"
                f"Sealed species vocabulary (use ONLY these symbols): {vocab}\n"
                'Return JSON: {"feedstock": symbol, "target_product": symbol, "aeration_regime": '
                '"anaerobic_batch"|"aerobic_batch"|"microaerobic", "feedstock_uptake_max": number (mmol/gDW/h), '
                '"mu_min": number (1/h), "min_product_flux": number (mmol/gDW/h), "notes": short string'
                + (', "hybrid_overrides": {name: number}}' if contract is not None else "}")
            )
            if contract is not None:
                pv = contract_preview(contract)
                names = "; ".join(
                    f"{h['name']} [{h['unit']}] default {h['default']:g} range {h['lo']:g}..{h['hi']:g}" for h in pv["hardware_vars"]
                ) + "; " + "; ".join(f"{c['constraint_id']} [{c['unit']}] {c['comparator']} {c['threshold']:g}" for c in pv["constraints"])
                user += (
                    f"\nHybrid process-engineering coupling is ON: domain {pv['domain']} ({pv['summary']}), mode {pv['coupling_mode']}. "
                    f"Overridable names: {names}. Put a name in hybrid_overrides ONLY when the modelling goal explicitly states that value "
                    "(a hardware size/limit); use the listed name and SI units, otherwise return {}."
                )
            data, usage = provider.fast_json(system=PLAN_SYSTEM, user=user, cycle=0, role="PLAN", max_tokens=800 if contract is not None else 600)
            spent = db.billing_total_usd()
        except ProviderError as exc:
            raise LiveRunBlockedError(exc.code, exc.message, exc.hint) from exc
        finally:
            db.close()

        feed_sym = loader.resolve_species(str(data.get("feedstock", "")))
        prod_sym = loader.resolve_species(str(data.get("target_product", "")))
        if feed_sym is None or prod_sym is None:
            # fail closed (no digest, nothing to approve or run) but tell the user exactly what to pick from the sealed pack
            clar = []
            for field, sym, raw in (("feedstock", feed_sym, data.get("feedstock")), ("target_product", prod_sym, data.get("target_product"))):
                if sym is None:
                    clar.append(_species_clarification(field, str(raw or ""), idx))
            return {
                "status": "NEEDS_CLARIFICATION",
                "message": "Planner proposed species outside the sealed vocabulary; pick one of the suggested sealed species and plan again.",
                "clarifications": clar,
                "planner_cost_usd": spent,
                "planner_tokens": {"prompt": usage.prompt_tokens, "completion": usage.completion_tokens},
            }
        uptake = _prefer_user_number(req_uptake, _num(data, "feedstock_uptake_max", req_uptake or DEFAULT_UPTAKE, 0.1, 1000.0), directive)
        mu_min = _prefer_user_number(req_mu, _num(data, "mu_min", req_mu if req_mu is not None else DEFAULT_MU_MIN, 0.0, 10.0), directive)
        cap = self.chassis_capabilities().get(chassis, {})
        growth_note = ""
        if mu_min > 0 and cap.get("has_growth_model") is False:
            growth_note = f" mu_min set to 0: {chassis} has no sealed growth-associated ATP model (planner proposed {mu_min:g})."
            mu_min = 0.0
        prod_min = _prefer_user_number(req_prod, _num(data, "min_product_flux", req_prod if req_prod is not None else DEFAULT_PROD_MIN, 0.0, 1000.0), directive)
        proposed_aeration = str(data.get("aeration_regime") or "")
        aeration = proposed_aeration if proposed_aeration in AERATION_REGIMES else (req_aeration or "anaerobic_batch")
        if req_aeration and aeration != req_aeration and not re.search(rf"\b{aeration.split('_')[0]}", directive.lower()):
            aeration = req_aeration  # a regime the goal text never mentions does not override the user's explicit choice
        try:  # the resolved plan must itself be runnable: never hand out a digest for a plan /runs would refuse
            run_species_preflight(loader, chassis, feed_sym, prod_sym, uptake, mu_min, prod_min, require_resolved=True)
        except PreflightRefusalError as exc:
            raise PreflightRefusalError(exc.code, f"{exc.reason} (planned values: uptake {uptake:g}, mu_min {mu_min:g}, prod_min {prod_min:g}; "
                                                  f"the planner call settled ${spent:.4f} and no assumptions digest was issued)") from exc
        env = gem["compartment_env"]["c"]
        pack = gem.get("pinned_cofactor_ratios", {})
        user_feed = loader.resolve_species(_name_part(str(req.get("feedstock", "")))) or loader.resolve_species(str(req.get("feedstock", "")))
        user_prod = loader.resolve_species(_name_part(str(req.get("target_product", "")))) or loader.resolve_species(str(req.get("target_product", "")))
        names = lambda s: (idx[s].get("names") or [s])[0]  # noqa: E731

        def tier(user_matches: bool) -> str:
            return "USER_LOCKED" if user_matches else "LLM_INFERRED"

        prov: dict[str, dict[str, Any]] = {
            "feedstock": {"requested": _name_part(str(req.get("feedstock", ""))) or None, "proposed": names(feed_sym), "origin": "USER" if user_feed == feed_sym else "LLM_SUGGESTED"},
            "feedstock_uptake_max": {"requested": req_uptake, "proposed": uptake, "origin": "USER" if _same_number(req_uptake, uptake) else "LLM_SUGGESTED"},
            "target_product": {"requested": str(req.get("target_product", "")) or None, "proposed": names(prod_sym), "origin": "USER" if user_prod == prod_sym else "LLM_SUGGESTED"},
            "aeration_regime": {"requested": req_aeration or None, "proposed": aeration, "origin": "USER" if req_aeration == aeration else "LLM_SUGGESTED"},
            "mu_min": {"requested": req_mu, "proposed": mu_min, "origin": "USER" if _same_number(req_mu, mu_min) else "LLM_SUGGESTED"},
            "prod_min": {"requested": req_prod, "proposed": prod_min, "origin": "USER" if _same_number(req_prod, prod_min) else "LLM_SUGGESTED"},
        }
        kept = [
            f"{k}: planner proposed {data.get(src)!r} but your value {v!r} was kept (the goal text does not state the planner's number)"
            for k, src, v in (("feedstock_uptake_max", "feedstock_uptake_max", req_uptake), ("mu_min", "mu_min", req_mu), ("prod_min", "min_product_flux", req_prod))
            if v is not None and isinstance(data.get(src), (int, float)) and not isinstance(data.get(src), bool) and not _same_number(v, float(data[src]))
            and _same_number(v, {"feedstock_uptake_max": uptake, "mu_min": mu_min, "prod_min": prod_min}[k])
        ]
        ledger: list[dict[str, str]] = [
            {"key": "feedstock_species", "value": json.dumps(feed_sym), "source_tier": tier(prov["feedstock"]["origin"] == "USER"),
             "rationale": "sealed species the feedstock text resolves to"},
            {"key": "target_product_species", "value": json.dumps(prod_sym), "source_tier": tier(prov["target_product"]["origin"] == "USER"),
             "rationale": "sealed species the product text resolves to"},
            {"key": "aeration_regime", "value": json.dumps(aeration), "source_tier": tier(prov["aeration_regime"]["origin"] == "USER"),
             "rationale": "oxygen availability regime locked into the run"},
            {"key": "feedstock_uptake_max_mmol_gdw_h", "value": json.dumps(uptake), "source_tier": tier(prov["feedstock_uptake_max"]["origin"] == "USER"),
             "rationale": "uptake ceiling in mmol/gDW/h"},
            {"key": "mu_min_per_h", "value": json.dumps(mu_min), "source_tier": tier(prov["mu_min"]["origin"] == "USER"),
             "rationale": "minimum growth rate in 1/h the pathway must sustain"},
            {"key": "min_product_flux_mmol_gdw_h", "value": json.dumps(prod_min), "source_tier": tier(prov["prod_min"]["origin"] == "USER"),
             "rationale": "required product flux in mmol/gDW/h"},
            {"key": "ngam_atp_mmol_gdw_h", "value": json.dumps(env.get("ngam_atp")), "source_tier": "SEALED_PACK_EXP", "rationale": "sealed pack value"},
            {"key": "gam_atp_mmol_gdw", "value": json.dumps(gem.get("gam_atp_mmol_gdw")), "source_tier": "SEALED_PACK_EXP", "rationale": "sealed pack value"},
            {"key": "pinned_cofactor_ratios", "value": json.dumps(pack, sort_keys=True), "source_tier": "SEALED_PACK_EXP", "rationale": "sealed pack values"},
            {"key": "delta_g0_prime_kj_mol", "value": "per-reaction values proposed during the run", "source_tier": "LLM_INFERRED",
             "rationale": "thermodynamic estimates are proposed by the model during the run and pause for approval again"},
        ]
        hybrid_block: dict[str, Any] = {}
        if contract is not None:
            user_ov = dict(req.get("hybrid_overrides") or {})
            contract, applied, notes = self._merge_planner_overrides(req, contract, data.get("hybrid_overrides"))
            pv = contract_preview(contract)
            ledger += [{"key": p["key"], "value": p["value_jcs"], "source_tier": p["source_tier"], "group": p["group"],
                        "rationale": "empirical engineering prior; range-bounded"} for p in pv["engineering_priors"]]
            ledger += [
                {"key": f"hybrid_override[{name}]", "value": json.dumps(val), "source_tier": "USER_LOCKED" if name in user_ov else "LLM_INFERRED",
                 "group": "ENGINEERING_PRIOR", "rationale": "hardware size or limit "
                 + ("you entered" if name in user_ov else "proposed by the planner from your goal text")}
                for name, val in sorted(applied.items())
            ]
            ledger.append({"key": "hybrid_contract_seal", "value": str(contract.contract_seal), "source_tier": "USER_LOCKED", "rationale": "sealed coupling contract"})
            hybrid_block = {"hybrid": pv, "hybrid_overrides": applied, "hybrid_override_notes": notes}
        directive_sha = _directive_sha(directive)
        digest = seal_jcs(SealTag.RUN_MANIFEST, {"kind": "plan_assumptions", "chassis": chassis, "directive_sha256": directive_sha, "ledger": ledger})
        plans = self.projects_dir / ".plans"
        plans.mkdir(exist_ok=True)
        planned = {
            "chassis_profile": chassis, "directive_sha256": directive_sha, "feedstock_symbol": feed_sym, "target_symbol": prod_sym,
            "uptake_max": uptake, "mu_min": mu_min, "prod_min": prod_min, "aeration_regime": aeration,
        }
        plan_rec: dict[str, Any] = {"digest": digest, "chassis": chassis, "ledger": ledger, "planned": planned}
        if contract is not None:
            plan_rec["hybrid_contract_seal"] = contract.contract_seal
        (plans / f"{digest[:32]}.json").write_text(json.dumps(plan_rec, indent=2) + "\n", encoding="utf-8")
        return {
            **hybrid_block,
            "status": "PLAN_READY",
            "plan_started_run": False,  # /plan never launches anything: a run needs an explicit approval of this exact ledger
            "assumptions_digest": digest,
            "requires_assumption_approval": True,
            "fields": {
                "chassis_profile": chassis,
                "aeration_regime": aeration,
                "feedstock": f"{names(feed_sym)} ({uptake:g} mmol/gDW/h)",
                "feedstock_name": names(feed_sym),
                "feedstock_uptake_max": uptake,
                "target_product": f"{names(prod_sym)} ({idx[prod_sym].get('chebi_id', prod_sym)})",
                "feedstock_symbol": feed_sym,
                "target_symbol": prod_sym,
                "physiological_constraints": {"mu_min": mu_min, "min_product_flux": prod_min},
                "budget_cap_usd": budget,
            },
            "field_provenance": prov,
            "assumptions_ledger": ledger,
            "planner_notes": (str(data.get("notes", ""))[:400] + growth_note).strip(),
            "kept_user_values": kept,
            "chassis_capability": cap,
            "planner_cost_usd": spent,
            "planner_tokens": {"prompt": usage.prompt_tokens, "completion": usage.completion_tokens},
        }

    @staticmethod
    def _merge_planner_overrides(
        req: dict[str, Any], contract: Any, proposed: Any
    ) -> tuple[Any, dict[str, Any], list[str]]:
        """Fold the planner's `hybrid_overrides` into the user's: the user's explicit values win, and each proposed override is validated
        on its own (unknown names, non-numbers and out-of-box values are dropped with a note, never trusted or silently clamped)."""
        from biofax_agent.composition.hybrid_wiring import apply_overrides, build_hybrid_contract

        if req.get("hybrid_contract") is not None:  # a user-supplied contract is authoritative: the planner may not edit it
            return contract, {}, ["planner overrides ignored: a custom hybrid_contract was supplied"]
        user_ov = dict(req.get("hybrid_overrides") or {})
        applied: dict[str, Any] = dict(user_ov)
        notes: list[str] = []
        if isinstance(proposed, dict):
            base = domain_template(contract.domain)
            for name, val in proposed.items():
                if name in user_ov:
                    continue
                try:
                    apply_overrides(base, {name: val})
                except ValueError as exc:
                    notes.append(f"planner override '{name}' rejected: {exc}")
                    continue
                applied[str(name)] = val
        elif proposed not in (None, {}):
            notes.append("planner hybrid_overrides was not an object; ignored")
        merged = build_hybrid_contract(contract.domain, contract.coupling_mode, applied or None)
        return merged, applied, notes

    # ------------------------------------------------------------------------------------ run
    def start_run(
        self,
        project_id: str,
        budget_cap_usd: float = 0.75,
        assumptions_approved: bool = True,
        assumptions_digest: str | None = None,
    ) -> dict[str, Any]:
        """Validate, then launch the live pipeline on a worker; returns immediately with the run id."""
        if budget_cap_usd <= 0 or budget_cap_usd != budget_cap_usd:
            raise ValueError("budget_cap_usd must be positive")
        if budget_cap_usd > self.max_run_usd + 1e-9:
            raise ValueError(f"Requested budget ${budget_cap_usd} exceeds server ceiling ${self.max_run_usd}")
        meta = self._read_meta(project_id)
        if meta is None:
            raise FileNotFoundError(f"Project not found: {project_id}")
        # `assumptions_approved` is a legacy, non-authoritative acknowledgement and is NOT a gate: approval is (a) the server-held digest of
        # the /plan ledger the user reviewed (checked below) and (b) the in-run pause that blocks certification until the LLM-inferred
        # priors a candidate actually introduces are approved with their digest.
        planned = meta.get("plan_digest")
        if planned:  # the ledger the user reviewed lives on the server; approval must name exactly that ledger
            if not assumptions_digest:
                raise ValueError("assumptions_digest is required: this project was planned with a reviewed assumptions ledger")
            if assumptions_digest != planned:
                raise AssumptionsMismatchError("assumptions_digest does not match the ledger issued for this project's plan")
        hybrid_input = load_contract_input(self._project_dir(project_id)) if meta.get("hybrid_mode") else None
        run_preflight_scope(chassis_profile=meta["chassis_profile"], directive=meta["directive"], known_terms=self._known_terms(),
                            hybrid_contract=hybrid_input)
        ready = self.live.readiness()
        if not ready["ready"]:
            r = ready["reasons"][0]
            raise LiveRunBlockedError(r["code"], r["message"], r.get("hint", ""))
        loader = self.live.loader()
        feed, prod = run_species_preflight(  # growth readiness, species resolution and the carbon ceiling, all synchronous (HTTP 422)
            loader, meta["chassis_profile"], meta["feedstock"], meta["target_product"], parse_uptake(meta["feedstock"]),
            float(meta.get("mu_min", DEFAULT_MU_MIN)), float(meta.get("prod_min", 1.0)), require_resolved=True,
        )
        idx = loader.species_index()
        run_preflight_scope(  # re-assert the scope gates (known terms from the pack) together with the hybrid contract
            chassis_profile=meta["chassis_profile"],
            directive=meta["directive"],
            feedstock_carbons=int(idx[feed]["formula"].get("C", 0)),  # type: ignore[index]
            target_carbons=int(idx[prod]["formula"].get("C", 0)),  # type: ignore[index]
            max_feedstock_uptake=parse_uptake(meta["feedstock"]),
            target_product_flux=float(meta.get("prod_min", 1.0)),
            known_terms=pack_species_terms(idx),
            hybrid_contract=hybrid_input,
        )
        if self.runs.active_run(project_id) is not None:
            raise RunConflictError(f"A run is already in progress for {project_id}")
        attempt = int(meta.get("run_count", 0)) + 1
        lock = RunLock(
            project_id=project_id,
            chassis_profile=meta["chassis_profile"],
            directive=meta["directive"],
            feedstock=feed,  # type: ignore[arg-type]
            product=prod,  # type: ignore[arg-type]
            uptake_max=parse_uptake(meta["feedstock"]),
            mu_min=float(meta.get("mu_min", DEFAULT_MU_MIN)),
            prod_min=float(meta.get("prod_min", 1.0)),
            aeration=str(meta.get("aeration_regime", "anaerobic_batch")),
            max_cycles=int(meta.get("max_cycles", 4)),
            budget_cap_usd=float(budget_cap_usd),
            attempt=attempt,
            hybrid_contract=hybrid_input,
        )
        run_id = f"run_{lock.seal()[:12]}"
        try:
            self.runs.start(project_id, run_id, lock)
        except RuntimeError as exc:
            raise RunConflictError(f"A run is already in progress for {project_id}") from exc
        return {"run_id": run_id, "project_id": project_id, "status": "RUNNING", "attempt": attempt, "cap_usd": lock.budget_cap_usd}

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        if not self.sse.has_run(run_id):
            return None
        events = self.sse.replay_since(run_id, 0)
        terminal = next((e for e in events if e.terminal), None)
        state = self.runs.get(run_id)
        if terminal is None and state is None:
            # no live worker and no terminal event: seal the run as interrupted (exactly once), reconcile its holds, update the project
            self.orphan_terminal(run_id)
            events = self.sse.replay_since(run_id, 0)
            terminal = next((e for e in events if e.terminal), None)
        out: dict[str, Any] = {
            "run_id": run_id,
            "status": "RUNNING" if terminal is None else terminal.event_type.upper(),
            "event_count": len(events),
        }
        out.update(self._run_snapshot(state, events, terminal))
        if terminal is not None:
            out["result"] = terminal.data
        elif state is None:
            out["status"] = "RUN_FAILED"
            out["result"] = {"code": "RUN_INTERRUPTED", "message": "Server restarted mid-run; no result recorded.", "hint": "Start the run again."}
        return out

    @staticmethod
    def _run_snapshot(state: Any, events: list[Any], terminal: Any) -> dict[str, Any]:
        """Full HUD snapshot of a run: the live in-memory one while it runs, else rebuilt from its persisted events."""
        keys = ("cycle", "max_cycles", "spent_usd", "reserved_usd", "cap_usd", "stage")
        if state is not None and terminal is None:
            snap = {k: state.telemetry.get(k) for k in (*keys, "started_at")}
            return {**snap, "event_count": len(events)}
        snap = {"cycle": 0, "max_cycles": 0, "spent_usd": 0.0, "reserved_usd": 0.0, "cap_usd": 0.0, "stage": "Understand"}
        for e in events:  # replay in order: the latest value of each field wins; the terminal event is authoritative
            if e.event_type in ("run_started", "cycle_started", "telemetry", "budget_update") or e.terminal:
                for k in keys:
                    if isinstance(e.data, dict) and k in e.data:
                        snap[k] = e.data[k]
        if terminal is not None:
            snap["reserved_usd"] = 0.0
        return snap

    # ----------------------------------------------------------------------- artifacts & tools
    def _results(self, project_id: str) -> dict[str, Any] | None:
        rp = self._project_dir(project_id) / "run_results.json"
        if not rp.exists():
            return None
        try:
            return json.loads(rp.read_text(encoding="utf-8"))
        except ValueError as exc:  # unreadable sealed JSON is tamper evidence (HTTP 409), never a malformed-request 400
            raise AuditFailedError(f"run_results.json is unreadable ({type(exc).__name__}): {exc}", kind="tamper") from exc

    def _bioir(self, project_id: str) -> tuple[BioIR, dict[str, Any]]:
        pdir = self._project_dir(project_id)
        bp = pdir / BIOIR_FILE
        try:
            res = self._results(project_id)
            # `model/bioir.json` also exists for a certified-infeasible hybrid run (G14 provenance): it is a *certified model* only
            # for a CERTIFIED_FEASIBLE verdict, so the probe / SBML / simulator surfaces keep refusing every other verdict.
            if not bp.exists() or res is None or res.get("verdict") != "CERTIFIED_FEASIBLE":
                raise FileNotFoundError(
                    "No certified model exists for this project yet. Run the pipeline to a CERTIFIED_FEASIBLE verdict first."
                )
            bioir = BioIR.model_validate(json.loads(bp.read_text(encoding="utf-8")))
            lock = res["lock"]
        except ValueError as exc:  # corrupted sealed JSON is tamper evidence (HTTP 409), not a malformed request
            raise AuditFailedError(f"sealed model or run_results.json is unreadable ({type(exc).__name__}): {exc}", kind="tamper") from exc
        # a certified model is never trusted on file existence + verdict alone: its BLAKE3 0x01 seal must recompute and match the
        # seal recorded in the sealed run manifest (a ~1 ms direct check, no cache), so an edited model can never be probed or exported
        recomputed = seal_jcs(SealTag.BIOIR, bioir.model_dump(mode="json", exclude={"bioir_seal"}))
        sealed = None
        try:
            sealed = json.loads((pdir / "run_manifest.json").read_text(encoding="utf-8")).get("bioir_seal")
        except (OSError, ValueError, AttributeError):
            pass  # an unreadable manifest is reported by the clean-audit gate that every caller runs next
        if recomputed != bioir.bioir_seal or (sealed is not None and sealed != recomputed):
            raise AuditFailedError("model/bioir.json does not match its BLAKE3 BioIR seal (0x01); the sealed model was modified", kind="tamper")
        return bioir, lock

    def generate_spec(self, project_id: str) -> dict[str, Any]:
        """Re-render the unsealed METABOLIC_SPEC.md from the last real run's results."""
        from biofax_agent.docs_writer.metabolic_spec import write_metabolic_spec
        from biofax_agent.service.run_manager import spec_findings

        meta = self._read_meta(project_id)
        if meta is None:
            raise FileNotFoundError(f"Project not found: {project_id}")
        res = self._results(project_id)
        if res is None:
            raise FileNotFoundError("No completed run for this project; the spec is derived from real run findings only.")
        self._require_clean_audit(project_id)  # never render a spec from tampered run findings
        out = write_metabolic_spec(
            workspace=self._project_dir(project_id),
            run_id=res["run_id"],
            chassis_profile=meta["chassis_profile"],
            exploratory_notes=res.get("exploratory_notes") or ["No verified candidate: refine the directive or raise the budget and retry."],
            findings=spec_findings(res),
        )
        resp: dict[str, Any] = {"path": out.name, "sealed": False, "content": out.read_text(encoding="utf-8")}
        if meta.get("hybrid_mode") and res.get("hybrid"):  # hybrid projects: also re-render the unsealed HYBRID_TECH_SPEC.md (never an audit input)
            from biofax_agent.docs_writer.hybrid_docs import write_hybrid_tech_spec

            hp = write_hybrid_tech_spec(self._project_dir(project_id), res["run_id"], res["hybrid"],
                                        (res["hybrid"].get("operating_point") or {}).get("v_prod"), (res.get("lock") or {}).get("mu_min"))
            resp["hybrid_tech_spec"] = {"path": hp.name, "sealed": False, "content": hp.read_text(encoding="utf-8")}
        return resp

    def audit_project(self, project_id: str) -> dict[str, Any]:
        if self._meta_path(project_id).exists() is False:
            raise FileNotFoundError(f"Project not found: {project_id}")
        return audit_workspace(self._project_dir(project_id), packs_dir=self.live.resolve_packs_dir(self.live.packs_dir))

    def probe_project(self, project_id: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._meta_path(project_id).exists() is False:
            raise FileNotFoundError(f"Project not found: {project_id}")
        params = dict(params)
        hardware = params.pop("hardware", None)
        bioir, lock = self._bioir(project_id)
        self._require_clean_audit(project_id)  # fail closed (HTTP 409) on any tampered / incomplete sealed file, exactly like the exports
        out = run_model_probe(bioir.model_dump(mode="json"), lock, params)
        pdir = self._project_dir(project_id)
        ir_p = pdir / "model" / "hybrid_ir.json"
        if ir_p.exists():  # hybrid project: couple the freshly re-solved metabolic point to the hardware setpoints (still zero tokens)
            if hardware is not None and not isinstance(hardware, dict):
                raise ValueError("BAD_ARGUMENT: 'hardware' must be an object of {name: number}")
            if out.get("v_prod_max") is None:
                out["hybrid"] = {"solve_status": "SKIPPED", "reason": f"metabolic model is {out.get('fba_status')} at this operating point", "llm_tokens_used": 0}
            else:
                out["hybrid"] = run_hybrid_probe(json.loads(ir_p.read_text(encoding="utf-8")), float(out["v_prod_max"]), float(out["mu_min"]), hardware)
        elif hardware is not None:
            raise ValueError("BAD_ARGUMENT: this project is not a hybrid project; 'hardware' setpoints do not apply")
        return out

    # ------------------------------------------------------------------------ verified simulator archive
    def _seal_simulator(self, project_id: str) -> dict[str, Any]:
        m = self.sim.seal_after_run(project_id)
        return {"ready": True, "manifest_seal": m.manifest_seal, "functions_enabled": m.enabled_functions(), "tier1_seconds": m.tier1_seconds,
                "targets": {k: v.status for k, v in m.targets.items()}}

    def get_simulator(self, project_id: str) -> dict[str, Any]:
        return self.sim.get_simulator(project_id)

    def run_simulator(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        function = str(payload.get("function", "probe"))
        args = payload.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):  # `[]`, `""` and `0` are rejected, never silently coerced to the default request
            raise ValueError("BAD_REQUEST: args must be an object")  # same code and text as the Python / Rust / C++20 standalones
        return self.sim.run(project_id, function, args)

    def compile_simulator(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        lang = str(payload.get("target", payload.get("target_lang", payload.get("lang", "python"))))
        t = payload.get("timeout_s")
        timeout_s = float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0 else None
        return self.sim.compile(project_id, lang, wait=bool(payload.get("wait", False)), timeout_s=timeout_s,
                                force_rebuild=payload.get("force_rebuild") is True)

    def _sim_job_key(self, job_id: str) -> tuple[str, str]:
        head, lang, _ts = job_id.rsplit("_", 2)
        return head[len("simjob_"):], lang

    def sim_job_alive(self, job_id: str) -> bool:
        try:
            return self.sim.queue.active_job(self._sim_job_key(job_id)) == job_id
        except ValueError:
            return False

    def sim_job_orphan(self, job_id: str) -> None:
        """A compile stream whose worker is gone (server restarted): end it explicitly instead of streaming keepalives forever."""
        if not self.sse.is_terminal(job_id):
            self.sse.publish(job_id, "sim_compile_failed", {"job_id": job_id, "code": "BUILD_INTERRUPTED",
                                                            "message": "The compile was interrupted before it finished; retry it."}, terminal=True)

    def download_simulator_zip(self, project_id: str, lang: str) -> tuple[str, bytes]:
        return self.sim.download(project_id, lang)

    def _require_clean_audit(self, project_id: str) -> None:
        """Every export first re-audits the workspace; a tampered or incomplete workspace is never exported (HTTP 409)."""
        res = self.audit_project(project_id)
        if not res["ok"]:
            raise AuditFailedError(str(res["detail"]), kind=str(res.get("kind", "tamper")))

    def _sbml_bytes(self, project_id: str) -> bytes:
        bioir, _ = self._bioir(project_id)
        out = self._project_dir(project_id) / "model" / "pathway.sbml.xml"
        export_sbml_l3(bioir, out)
        return out.read_bytes()

    def export_sbml_bytes(self, project_id: str) -> bytes:
        self._bioir(project_id)
        self._require_clean_audit(project_id)
        return self._sbml_bytes(project_id)

    def _sim_bytes(self, project_id: str, lang: str) -> tuple[str, bytes]:
        if lang in ("rust", "cpp20"):
            raise ExportUnsupportedError(
                f"A standalone {lang} simulator is not implemented; use the Python simulator or the SBML export."
            )
        if lang != "python":
            raise ValueError(f"Unknown simulator language '{lang}'")
        bioir, _ = self._bioir(project_id)
        out = self._project_dir(project_id) / "model" / "simulator.py"
        export_standalone_python(bioir, out)
        return "simulator.py", out.read_bytes()

    def export_sim_bytes(self, project_id: str, lang: str = "python") -> tuple[str, bytes]:
        """Legacy `/export/sim`, now routed through the sealed simulator archive: the parity-checked, BLAKE3-sealed
        `sim_<lang>.zip` (python | rust | cpp20) instead of an unsealed single-function script. A heavy target that has not been
        compiled yet is a typed 409 `SIM_TARGET_NOT_BUILT` (compile it via `/simulator/compile`); unsupported archetypes are 422."""
        if lang not in TARGET_LANGS:
            raise ValueError(f"Unknown simulator language '{lang}' (python | rust | cpp20)")
        self._bioir(project_id)
        self._require_clean_audit(project_id)
        return self.sim.download(project_id, lang)

    def export_bundle_zip_bytes(self, project_id: str) -> bytes:
        """Self-verifying, leak-scanned audit bundle: unzip it and run `biofax audit --project <dir>` offline.

        Sealed files ship byte-exact (refused if they contain a leak). The billing hash chain and INIT_LOCK travel as
        ledger_snapshot.json so the bundle can be audited without state.db.
        """
        if self._meta_path(project_id).exists() is False:
            raise FileNotFoundError(f"Project not found: {project_id}")
        pdir = self._project_dir(project_id)
        self._bioir(project_id)  # requires a real certified model
        self._require_clean_audit(project_id)
        snapshot = json.dumps(ledger_snapshot(pdir / "state.db"), indent=2, sort_keys=True) + "\n"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            hybrid_run = (pdir / "model" / "hybrid_contract.json").exists()
            for fname in (*SEALED_BUNDLE_FILES, *(HYBRID_SEALED_BUNDLE_FILES if hybrid_run else ())):
                if fname.endswith("hybrid_ir.json") and not (pdir / fname).exists():
                    continue
                data = (pdir / fname).read_bytes()
                if _SECRET_PATTERN.search(data.decode("utf-8", "replace")):
                    raise ValueError(f"LEAK_DETECTED: sealed file {fname} contains a host path or credential pattern; bundle refused")
                zf.writestr(fname, data)
            if _SECRET_PATTERN.search(snapshot):
                raise ValueError(f"LEAK_DETECTED: {LEDGER_SNAPSHOT_FILE} contains a host path or credential pattern; bundle refused")
            zf.writestr(LEDGER_SNAPSHOT_FILE, snapshot)
            for fname in (*TEXT_BUNDLE_FILES, *(HYBRID_TEXT_BUNDLE_FILES if hybrid_run else ())):
                fp = pdir / fname
                if fp.exists():
                    zf.writestr(fname, _sanitize_text(fp.read_text(encoding="utf-8")))
            zf.writestr("pathway.sbml.xml", self._sbml_bytes(project_id))
            zf.writestr("simulator.py", self._sim_bytes(project_id, "python")[1])
            if archive_has_content(archive_dir(pdir)):  # the sealed simulator archive travels byte-exact and re-audits offline
                man_raw = json.loads((pdir / "run_manifest.json").read_text(encoding="utf-8"))
                manifest, _ = verify_archive_dir(pdir, man_raw)
                for member, data in bundle_archive_files(pdir, manifest):
                    if member.endswith(".json") and _SECRET_PATTERN.search(data.decode("utf-8", "replace")):
                        raise ValueError(f"LEAK_DETECTED: {member} contains a host path or credential pattern; bundle refused")
                    zf.writestr(member, data)
        return buf.getvalue()

    # ------------------------------------------------------------------------- lifecycle (stop / resume / approve)
    def _project_of_run(self, run_id: str) -> str:
        for p in sorted(self.projects_dir.iterdir()):
            if p.is_dir() and (p / "project_meta.json").exists():
                meta = self._read_meta(p.name)
                if meta is not None and (meta.get("last_run_id") == run_id or run_id in meta.get("run_ids", [])):
                    return p.name
        raise FileNotFoundError(f"Run not found: {run_id}")

    def stop_run(self, run_id: str) -> dict[str, Any]:
        """Cooperative stop: the run ends at its next checkpoint boundary with a terminal `run_paused` event."""
        if not self.runs.request_stop(run_id):
            if not self.sse.has_run(run_id):
                raise FileNotFoundError(f"Run not found: {run_id}")
            raise RunConflictError(f"Run {run_id} is not running (nothing to stop)")
        return {"run_id": run_id, "status": "STOPPING", "detail": "The run will pause at its next checkpoint and can be resumed."}

    def _restart_from_checkpoint(self, project_id: str, base_run_id: str, approved: frozenset[str]) -> dict[str, Any]:
        meta = self._read_meta(project_id)
        assert meta is not None
        if self.runs.active_run(project_id) is not None:
            raise RunConflictError(f"A run is already in progress for {project_id}")
        ready = self.live.readiness()
        if not ready["ready"]:
            r = ready["reasons"][0]
            raise LiveRunBlockedError(r["code"], r["message"], r.get("hint", ""))
        db_path = self._project_dir(project_id) / "state.db"
        if not db_path.exists():
            raise RunConflictError("NOTHING_TO_RESUME: this project has no checkpointed run")
        with StateDB(db_path) as db:
            cp = db.latest_checkpoint()
            lock_rec = db.get_metadata("init_lock")
        if cp is None or lock_rec is None or cp["mode"] == "CERTIFY" or "resume_state" not in cp["payload"]:
            raise RunConflictError("NOTHING_TO_RESUME: no resumable checkpoint (the run finished, or never reached a checkpoint)")
        lock_dict = dict(lock_rec[0])
        hybrid_stub = lock_dict.pop("hybrid", None)  # hybrid runs record only a summary in INIT_LOCK; the contract itself is on disk
        hybrid_input = load_contract_input(self._project_dir(project_id)) if hybrid_stub is not None else None
        if hybrid_stub is not None and (hybrid_input is None or hybrid_input.get("contract_seal") != hybrid_stub.get("contract_seal")):
            raise RunConflictError("HYBRID_CONTRACT_MISMATCH: the stored hybrid contract no longer matches this run's INIT_LOCK; start a new run")
        lock = RunLock(**lock_dict, hybrid_contract=hybrid_input)
        n = int(meta.get("resume_count", 0)) + 1
        run_id = f"run_{lock.seal()[:12]}_r{n}"
        self._update_meta(project_id, lambda m: m.update(resume_count=n, run_ids=[*m.get("run_ids", []), run_id]))
        try:
            self.runs.start(project_id, run_id, lock, resume=True, approved=approved)
        except RuntimeError as exc:
            raise RunConflictError(f"A run is already in progress for {project_id}") from exc
        return {"run_id": run_id, "project_id": project_id, "status": "RUNNING", "resumed_from": base_run_id, "cap_usd": lock.budget_cap_usd}

    def resume_run(self, run_id: str) -> dict[str, Any]:
        """Replay the latest checkpoint of a paused / interrupted run into a fresh run id (no work or money is repeated)."""
        project_id = self._project_of_run(run_id)
        meta = self._read_meta(project_id)
        assert meta is not None
        if meta.get("status") == "AWAITING_ASSUMPTIONS":
            raise RunConflictError("This run is waiting for assumption approval; use POST /api/v1/runs/{id}/approve")
        if meta.get("status") not in ("RUN_PAUSED", "RUN_FAILED"):
            raise RunConflictError(f"Project status {meta.get('status')} is not resumable")
        return self._restart_from_checkpoint(project_id, run_id, frozenset())

    def approve_run(self, run_id: str, assumptions_digest: str | None) -> dict[str, Any]:
        """Approve the LLM-inferred assumptions a paused run is waiting on, then resume it from its checkpoint."""
        project_id = self._project_of_run(run_id)
        meta = self._read_meta(project_id)
        assert meta is not None
        awaiting = meta.get("awaiting") or {}
        if meta.get("status") != "AWAITING_ASSUMPTIONS" or awaiting.get("run_id") != run_id:
            raise RunConflictError(f"Run {run_id} is not awaiting assumption approval")
        if not assumptions_digest:
            raise ValueError("assumptions_digest is required to approve (it is returned by the awaiting_assumptions event)")
        if assumptions_digest != awaiting.get("digest"):
            raise AssumptionsMismatchError("assumptions_digest does not match the ledger this run is waiting on")
        return self._restart_from_checkpoint(project_id, run_id, frozenset({str(awaiting["digest"])}))

    def orphan_terminal(self, run_id: str) -> None:
        """A stream found a run with no live worker and no terminal event: end it explicitly and reconcile open budget holds."""
        if self.sse.is_terminal(run_id):
            return
        try:
            project_id = self._project_of_run(run_id)
        except FileNotFoundError:
            project_id = None
        spent = 0.0
        disclosure: dict[str, Any] = {}
        if project_id is not None:
            dbp = self._project_dir(project_id) / "state.db"
            reconcile_workspace_holds(dbp)
            if dbp.exists():
                with StateDB(dbp) as db:
                    spent = db.billing_total_usd()
            disclosure = worst_case_spend_note(dbp)  # R-13: the settled total may include a conservative worst-case booking
            self._update_meta(project_id, lambda m: m.update(
                status="RUN_FAILED", spent_usd=spent,
                error={"code": "RUN_INTERRUPTED", "message": "The run stopped without a result (server restart or crash).",
                       "hint": "Resume it from its last checkpoint, or start a new run.", **disclosure}))
        self.sse.publish(run_id, "run_failed", {
            "run_id": run_id, "code": "RUN_INTERRUPTED", "spent_usd": spent,
            "message": "The run stopped without a result (server restart or crash).",
            "hint": "Resume it from its last checkpoint (POST /api/v1/runs/{id}/resume), or start a new run.", **disclosure}, terminal=True)

    # ------------------------------------------------------------------------------ @project intents
    def run_intent(self, req: dict[str, Any]) -> dict[str, Any]:
        """Server-side dispatch of the Auto / Iterate / Ask / Resume intents addressed with `@project:<id>`."""
        mode = str(req.get("mode", "auto")).lower()
        if mode not in INTENT_MODES:
            raise ValueError(f"mode must be one of {INTENT_MODES}")
        text = str(req.get("directive", ""))
        tags = _PROJECT_TAG.findall(text)
        if len(set(tags)) > 1:
            raise ValueError("Exactly one @project:<id> tag may be used per request")
        tag = tags[0] if tags else (str(req["project_id"]) if req.get("project_id") else None)
        stripped = _PROJECT_TAG.sub("", text).strip()
        if mode == "auto":
            mode = "iterate" if tag else "new"
        if mode == "new":
            raise ValueError("No @project:<id> tag: create a new project with POST /api/v1/projects")
        if tag is None:
            raise ValueError(f"{mode} requires an @project:<id> tag")
        parent = self._read_meta(tag)
        if parent is None:
            raise FileNotFoundError(f"Project not found: @project:{tag}")
        if mode == "ask":
            return self.ask_project(tag, stripped)
        if mode == "resume":
            if not parent.get("last_run_id"):
                raise RunConflictError("NOTHING_TO_RESUME: the tagged project has no run")
            return self.resume_run(parent["last_run_id"])
        return self._iterate_project(parent, stripped, str(req.get("name", "")))

    def _iterate_project(self, parent: dict[str, Any], directive: str, name: str) -> dict[str, Any]:
        """Linked child revision: inherits the parent's locked requirements and its refutation knowledge."""
        supplied_directive = bool(directive)
        directive = directive or str(parent["directive"])
        child_spec = {k: parent[k] for k in ("aeration_regime", "feedstock", "target_product", "mu_min", "prod_min", "max_cycles") if k in parent}
        if parent.get("hybrid_mode"):  # a hybrid parent's revision keeps its coupling contract
            child_spec.update(hybrid_mode=True, hybrid_contract=load_contract_input(self._project_dir(parent["project_id"])))
        child = self.create_project(
            name=name or f"{parent['name']} (rev)", chassis_profile=parent["chassis_profile"], directive=directive,
            spec=child_spec,
        )
        cdir, pdir = self._project_dir(child["project_id"]), self._project_dir(parent["project_id"])
        inherited: dict[str, Any] = {"parent_project_id": parent["project_id"], "refutations": [], "seen_signatures": [], "parent_init_lock_seal": None}
        dbp = pdir / "state.db"
        if dbp.exists():
            with StateDB(dbp) as db:
                inherited["refutations"] = db.list_refutations()
                lock = db.get_metadata("init_lock")
                inherited["parent_init_lock_seal"] = lock[1] if lock else None
                for row in db._conn.execute("SELECT payload_jcs FROM checkpoints").fetchall():  # noqa: SLF001
                    st = json.loads(row["payload_jcs"]).get("resume_state") or {}
                    inherited["seen_signatures"] = sorted(set(inherited["seen_signatures"]) | set(st.get("seen_sigs", [])))
        (cdir / "inherited_knowledge.json").write_text(json.dumps(inherited, indent=2, default=str) + "\n", encoding="utf-8")
        self._update_meta(child["project_id"], lambda m: m.update(
            parent_project_id=parent["project_id"], parent_init_lock_seal=inherited["parent_init_lock_seal"],
            inherited_refutations=len(inherited["refutations"])))
        warnings: list[dict[str, Any]] = []
        if supplied_directive:  # R-11: never let a revision silently keep a number its own directive contradicts
            warnings = iterate_contradictions(directive, {
                "mu_min": float(parent.get("mu_min", 0.0)), "uptake_max": parse_uptake(str(parent.get("feedstock", ""))),
                "prod_min": float(parent.get("prod_min", DEFAULT_PROD_MIN)),
            })
        return {"mode": "iterate", "project": self._read_meta(child["project_id"]), "parent_project_id": parent["project_id"],
                "inherited_refutations": len(inherited["refutations"]), "cost_usd": 0.0, "warnings": warnings}

    def ask_project(self, project_id: str, question: str) -> dict[str, Any]:
        """Strictly read-only, zero-token inspection of a project's sealed artifacts (no run, no writes, no LLM)."""
        meta = self._read_meta(project_id)
        if meta is None:
            raise FileNotFoundError(f"Project not found: {project_id}")
        pdir = self._project_dir(project_id)
        if any((pdir / f).exists() for f in (RESULTS_FILE, "run_manifest.json", "PATHWAY_DOSSIER.md")):
            self._require_clean_audit(project_id)  # sealed artifacts exist: answer only from a workspace that re-audits clean (HTTP 409)
        q = question.lower()
        res = self._results(project_id) or {}
        dossier = (pdir / "PATHWAY_DOSSIER.md").read_text(encoding="utf-8") if (pdir / "PATHWAY_DOSSIER.md").exists() else ""
        answer: dict[str, Any] = {"status": meta.get("status"), "verdict": res.get("verdict"), "cycles": res.get("cycles"),
                                  "spent_usd": res.get("spent_usd", meta.get("spent_usd", 0.0))}
        want_all = not any(k in q for k in ("dossier", "fact", "ledger", "refut", "spec", "cost", "spend", "assum", "cycle"))
        if want_all or any(k in q for k in ("dossier", "fact")):
            answer["verified_facts"] = [ln[2:] for ln in dossier.split("## Certified Machine-Verified Facts", 1)[-1].split("\n## ", 1)[0].splitlines() if ln.startswith("- ")]
        if want_all or any(k in q for k in ("ledger", "refut")):
            answer["refutations"] = res.get("refutations", [])
        if want_all or any(k in q for k in ("cycle",)):
            answer["cycle_log"] = res.get("cycle_log", [])
        if want_all or any(k in q for k in ("spec",)):
            answer["metabolic_spec_unsealed"] = (pdir / "METABOLIC_SPEC.md").read_text(encoding="utf-8") if (pdir / "METABOLIC_SPEC.md").exists() else ""
        if want_all or any(k in q for k in ("cost", "spend")):
            answer["tokens"] = res.get("tokens", {})
        if want_all or "assum" in q:
            answer["awaiting_assumptions"] = meta.get("awaiting")
        return {"mode": "ask", "project_id": project_id, "answer": answer, "cost_usd": 0.0, "read_only": True}

    def native_status(self) -> dict[str, Any]:
        return native_status()


