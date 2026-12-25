"""`biofax.sim_archive.v1` end to end: Tier-1 sealing, strict admission, the 9-function ABI, polyglot compile + parity,
clean-room exports, leak scanning, bounded builds, crash recovery, CLI, cache GC.

Every certified workspace is produced by the real (scripted-LLM) pipeline; ODE_PDE / CONVEX_ECM_ALLOCATION fixtures re-target the
sealed BioIR through `tests/support_sim_archive.py` and re-seal it so the offline audit stays green.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from biofax_agent.cli import main as cli_main
from biofax_agent.data_packs.loader import DataPackLoader
from biofax_agent.schemas.errors import (
    ExportLeakDetectedError,
    SimArchetypeUnsupportedError,
    SimBuildTimeoutError,
)
from biofax_agent.schemas.sim_archive import CERTIFIED_SIM_VERDICTS
from biofax_agent.service import sim_archive_service as sas
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.sim import archive_builder as ab
from biofax_agent.sim.polyglot_emitters import (
    ARCHETYPE_TARGET_SUPPORT,
    CPP20_MAX_REACTIONS,
    check_archetype_support,
)
from biofax_agent.storage.sealing import SealTag
from biofax_agent.storage.state_db import StateDB
from biofax_agent.web.app import create_app
from tests.support_llm import MIXED_ACID_NETWORK
from tests.support_sim_archive import flip_one_byte, retarget_workspace
from tests.test_live_run_pipeline import Harness
from tests.test_m4_solver_truth import _superset_gem

pytestmark = pytest.mark.usefixtures("native_runtime")

HAVE_CARGO = shutil.which("cargo") is not None
HAVE_CXX = shutil.which("g++") is not None or shutil.which("clang++") is not None
ODE = ["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX", "ODE_PDE"]
ECM = ["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX", "CONVEX_ECM_ALLOCATION"]


# ------------------------------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="module", autouse=True)
def _sim_cache(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Isolated build cache for the whole module (never touches ~/.cache)."""
    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path_factory.mktemp("simcache")))
    yield
    mp.undo()


def _grab(h: Harness, dest: Path) -> None:
    for p in h.projects.iterdir():
        if p.is_dir() and p.name == ".events":
            (dest / p.name).mkdir(exist_ok=True)
            for f in p.iterdir():
                shutil.copy2(f, dest / p.name / f.name)
        elif p.is_dir():
            shutil.copytree(p, dest / p.name)
        elif p.is_file() and not (dest / p.name).exists():
            shutil.copy2(p, dest / p.name)


def _client(projects: Path, auto: str = "none") -> TestClient:
    return TestClient(create_app(projects_dir=projects, max_run_usd=5.0, live=LiveConfig(provider="deepseek"), auto_compile_sim=auto))


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory, _sim_cache: Any) -> dict[str, Any]:
    """projects/ holding: certified (auto-sealed by the run), ode, ecm, infeasible, inconclusive, draft."""
    root = tmp_path_factory.mktemp("world")
    dest = root / "projects"
    dest.mkdir()
    ids: dict[str, str] = {}
    t0 = time.monotonic()
    h = Harness(root / "a", [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    ids["certified"] = pid
    ids["run_seconds"] = time.monotonic() - t0  # type: ignore[assignment]
    _grab(h, dest)
    h = Harness(root / "b", [MIXED_ACID_NETWORK])
    pid = h.project(name="ode")
    h.run(pid)
    retarget_workspace(h.pdir(pid), ODE)
    shutil.rmtree(h.pdir(pid) / "sim_archive", ignore_errors=True)  # archived against the *retargeted* sealed BioIR
    ids["ode"] = pid
    _grab(h, dest)
    h = Harness(root / "c", [MIXED_ACID_NETWORK])
    pid = h.project(name="ecm")
    h.run(pid)
    retarget_workspace(h.pdir(pid), ECM, ecm=True)
    shutil.rmtree(h.pdir(pid) / "sim_archive", ignore_errors=True)
    ids["ecm"] = pid
    _grab(h, dest)
    orig = DataPackLoader.load_chassis_gem
    with mock.patch.object(DataPackLoader, "load_chassis_gem", lambda self, c: _superset_gem(orig(self, c))):
        h = Harness(root / "d", [MIXED_ACID_NETWORK])
        pid = h.project(name="infeasible", mu_min=0.8)
        h.run(pid)
        ids["infeasible"] = pid
        _grab(h, dest)
    h = Harness(root / "e", [MIXED_ACID_NETWORK, MIXED_ACID_NETWORK])
    pid = h.project(name="inconclusive", mu_min=0.8, max_cycles=2)
    h.run(pid, approve=False)
    ids["inconclusive"] = pid
    _grab(h, dest)
    h = Harness(root / "f", [])
    ids["draft"] = h.project(name="draft")
    _grab(h, dest)
    return {"projects": dest, "ids": ids, "root": root}


@pytest.fixture()
def ws(world: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    """A private mutable copy of the world, with a client."""
    dest = tmp_path / "projects"
    shutil.copytree(world["projects"], dest)
    return {"projects": dest, "ids": world["ids"], "client": _client(dest)}


def _sim(c: TestClient, pid: str, path: str = "", **kw: Any) -> Any:
    return c.request(kw.pop("method", "GET"), f"/api/v1/projects/{pid}/simulator{path}", **kw)


def _run(c: TestClient, pid: str, function: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    r = _sim(c, pid, "/run", method="POST", json={"function": function, "args": args or {}})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------------------------- Tier-1 seal
def test_certified_run_auto_seals_tier1_archive_within_sla(world: dict[str, Any]) -> None:
    pid = world["ids"]["certified"]
    arc = world["projects"] / pid / "sim_archive"
    assert (arc / "SIM_ARCHIVE_MANIFEST.json").is_file() and (arc / "model_spec.json").is_file()
    man = json.loads((arc / "SIM_ARCHIVE_MANIFEST.json").read_text())
    assert man["schema_version"] == "biofax.sim_archive.v1" and man["verdict"] in CERTIFIED_SIM_VERDICTS
    assert man["tier1_seconds"] < 2.0, man["tier1_seconds"]  # spec SLA
    assert man["manifest_seal"] and set(man["targets"]) == {"python", "rust", "cpp20"}
    assert man["domain_box"]["uptake_max"] == 10.0  # the INIT_LOCK ceiling the guardrail enforces


def test_run_completed_payload_and_rail_summary_carry_simulator_meta(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    proj = c.get(f"/api/v1/projects/{pid}").json()
    assert proj["simulator"]["ready"] is True and len(proj["simulator"]["manifest_seal"]) == 64
    raw = c.get("/api/v1/projects").json()
    listing = {p["project_id"]: p for p in (raw["projects"] if isinstance(raw, dict) else raw)}
    assert listing[pid]["simulator"]["ready"] is True
    assert "probe" in listing[pid]["simulator"]["functions_enabled"]
    assert "trajectory" not in listing[pid]["simulator"]["functions_enabled"]  # no ODE_PDE archetype
    assert c.get("/api/v1/capabilities").json()["simulator_archive"]["schema"] == "biofax.sim_archive.v1"


def test_legacy_certified_project_without_archive_is_lazily_sealed(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    arc = ws["projects"] / pid / "sim_archive"
    shutil.rmtree(arc)
    r = _sim(c, pid)
    assert r.status_code == 200 and r.json()["ready"] is True
    assert (arc / "SIM_ARCHIVE_MANIFEST.json").is_file()


def test_manifest_seal_is_deterministic_across_reseal(ws: dict[str, Any]) -> None:
    pid = ws["ids"]["certified"]
    pdir = ws["projects"] / pid
    first = json.loads((pdir / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").read_text())
    r = CliRunner().invoke(cli_main, ["sim-archive", "seal", "--project", str(pdir), "--force"])
    assert r.exit_code == 0, r.output
    second = json.loads((pdir / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").read_text())
    assert first["model_spec_seal"] == second["model_spec_seal"] and first["init_lock_seal"] == second["init_lock_seal"]


# ---------------------------------------------------------------------------------------- strict admission
@pytest.mark.parametrize("kind", ["infeasible", "inconclusive", "draft"])
def test_non_certified_projects_are_rejected_with_typed_422(ws: dict[str, Any], kind: str) -> None:
    c, pid = ws["client"], ws["ids"][kind]
    r = _sim(c, pid)
    assert r.status_code == 200, r.text  # honest locked state, never a 500 / console error
    body = r.json()
    assert body["ready"] is False and body["state"] == "LOCKED" and body["code"] in {"NOT_CERTIFIED"}
    assert _sim(c, pid, "/run", method="POST", json={"function": "probe", "args": {}}).status_code == 422
    assert _sim(c, pid, "/compile", method="POST", json={"target": "python"}).status_code == 422
    assert _sim(c, pid, "/download/python").status_code == 422
    assert not (ws["projects"] / pid / "sim_archive").exists()
    assert c.get(f"/api/v1/projects/{pid}").json()["simulator"]["ready"] is False


def test_run_error_body_is_typed(ws: dict[str, Any]) -> None:
    r = _sim(ws["client"], ws["ids"]["infeasible"], "/run", method="POST", json={"function": "probe", "args": {}})
    assert r.status_code == 422 and r.json()["error"] == "NOT_CERTIFIED"


@pytest.mark.parametrize(
    "rel,expected",
    [
        ("PATHWAY_DOSSIER.md", {"AUDIT_FAILED"}),
        ("model/bioir.json", {"AUDIT_FAILED"}),
        ("sim_archive/SIM_ARCHIVE_MANIFEST.json", {"ARCHIVE_TAMPERED"}),
        ("sim_archive/model_spec.json", {"ARCHIVE_TAMPERED"}),
    ],
)
def test_one_byte_tamper_fails_closed(ws: dict[str, Any], rel: str, expected: set[str]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    flip_one_byte(ws["projects"] / pid / rel)
    r = _sim(c, pid)
    assert r.status_code == 200 and r.json()["ready"] is False and r.json()["code"] in expected, r.text
    run = _sim(c, pid, "/run", method="POST", json={"function": "probe", "args": {}})
    assert run.status_code == 422 and run.json()["error"] in expected
    assert c.get(f"/api/v1/projects/{pid}").json()["simulator"]["ready"] is False  # no SIM READY on a tampered card


def test_tampered_sim_python_zip_is_refused_on_download(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    r = _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True})
    assert r.status_code in (200, 202) and r.json()["status"] == "READY", r.text
    zp = ws["projects"] / pid / "sim_archive" / "sim_python.zip"
    assert _sim(c, pid, "/download/python").status_code == 200
    flip_one_byte(zp)
    bad = _sim(c, pid, "/download/python")
    assert bad.status_code == 422 and bad.json()["error"] == "ARCHIVE_TAMPERED"


# ---------------------------------------------------------------------------------------- the 9-function ABI
def test_all_simulator_functions_and_in_domain_status(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    info = _sim(c, pid).json()
    fns = {f["name"]: f for f in info["functions"]}
    assert set(fns) == {"probe", "sweep_1d", "sweep_2d", "sensitivity", "bound_scan", "trajectory", "pareto_query"}
    assert fns["trajectory"]["enabled"] is False and "ODE_PDE" in fns["trajectory"]["reason"]
    p = _run(c, pid, "probe", {"glucose_uptake": 10.0, "mu_min": 0.2})
    assert p["domain_status"] == "IN_CERTIFIED_DOMAIN" and p["result"]["fba_status"] == "OPTIMAL"
    assert abs(p["result"]["v_prod_max"] - 10.0) < 1e-6 and p["result"]["residual"] < 1e-9
    assert p["native_parity"]["available"] and p["native_parity"]["max_abs_err"] < 1e-4
    s1 = _run(c, pid, "sweep_1d", {"axis": "glucose_uptake", "start": 0, "stop": 14, "steps": 8})
    assert len(s1["result"]["points"]) == 8 and s1["result"]["certified_boundary"] == 10.0 and s1["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN"
    assert [pt["domain_status"] for pt in s1["result"]["points"]].count("OUT_OF_CERTIFIED_DOMAIN") == 2  # x = 12, 14
    s2 = _run(c, pid, "sweep_2d", {"x_axis": "glucose_uptake", "x_start": 4, "x_stop": 12, "x_steps": 3, "y_axis": "mu_min", "y_start": 0.1, "y_stop": 0.3, "y_steps": 3})
    assert len(s2["result"]["cells"]) == 9 and s2["result"]["x_boundary"] == 10.0 and s2["result"]["y_boundary"] == 0.2
    se = _run(c, pid, "sensitivity", {})
    assert abs(se["result"]["dv_du"] - 1.0) < 1e-6 and se["result"]["binding_constraints"] and se["result"]["mdf_shadow_prices"]
    bs = _run(c, pid, "bound_scan", {"levels": [0.0, 0.25, 0.5]})
    assert bs["result"]["levels"] == [0.0, 0.25, 0.5] and any(r["essential"] for r in bs["result"]["reactions"])
    assert all(len(r["cells"]) == 3 for r in bs["result"]["reactions"])
    pq = _run(c, pid, "pareto_query", {})
    assert pq["result"]["points"] and pq["result"]["mu_max"] > 0
    tr = _sim(c, pid, "/run", method="POST", json={"function": "trajectory", "args": {}})
    assert tr.status_code == 422 and tr.json()["error"] == "SIM_FUNCTION_DISABLED", tr.text


def test_out_of_certified_domain_is_flagged_with_exact_violations(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    r = _run(c, pid, "probe", {"glucose_uptake": 18.0, "mu_min": 0.1})
    assert r["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN" and r["result"]["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN"
    v = r["domain_check"]["violations"]
    assert any("glucose_uptake=18 > 10" in x for x in v) and any("mu_min=0.1 < 0.2" in x for x in v)
    widened = _run(c, pid, "probe", {"glucose_uptake": 10.0, "mu_min": 0.2, "bound_overrides": {"PGI": [-5000.0, 5000.0]}})
    assert widened["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN" and any("widens sealed bounds" in x for x in widened["domain_check"]["violations"])
    tight = _run(c, pid, "probe", {"glucose_uptake": 10.0, "mu_min": 0.2, "bound_overrides": {"PGI": [0.0, 10.0]}})
    assert tight["domain_status"] == "IN_CERTIFIED_DOMAIN"  # restricting a sealed bound stays inside the certificate


def test_legacy_probe_endpoint_still_works(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    r = c.post(f"/api/v1/projects/{pid}/probe", json={"glucose_uptake": 10.0, "mu_min": 0.2})
    assert r.status_code == 200 and r.json()["fba_status"] == "OPTIMAL" and r.json()["llm_tokens_used"] == 0


def test_unknown_function_and_bad_args_are_typed_errors(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    assert _sim(c, pid, "/run", method="POST", json={"function": "nope", "args": {}}).status_code in (400, 422)
    bad = _sim(c, pid, "/run", method="POST", json={"function": "probe", "args": {"glucose_uptake": "x"}})
    assert bad.status_code in (400, 422)


# --------------------------------------------------------------------------- polyglot compile + clean-room
def _cleanroom(zip_bytes: bytes, tmp_path: Path, lang: str) -> subprocess.CompletedProcess[str]:
    """Unzip into a fresh directory with no repo / cache on PATH-relative paths and run the bundled verify_parity.py."""
    root = tmp_path / f"cleanroom_{lang}"
    root.mkdir()
    zp = root / f"sim_{lang}.zip"
    zp.write_bytes(zip_bytes)
    with zipfile.ZipFile(zp) as zf:
        names = zf.namelist()
        assert all(not n.startswith("/") and ".." not in n.split("/") for n in names)
        zf.extractall(root / "x")
    top = next((root / "x").iterdir())
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "LANG", "LC_ALL"}}
    env["CARGO_TARGET_DIR"] = str(root / "cargo_target")  # a clean build, independent of the app's cache
    return subprocess.run([sys.executable, "-I", "verify_parity.py"], cwd=top, env=env, capture_output=True, text=True, timeout=900)


def _compile_and_download(c: TestClient, pid: str, lang: str) -> tuple[dict[str, Any], bytes]:
    r = _sim(c, pid, "/compile", method="POST", json={"target": lang, "wait": True})
    assert r.status_code in (200, 202), r.text
    body = r.json()
    assert body["status"] == "READY", body
    st = body["state"]
    d = _sim(c, pid, f"/download/{lang}")
    assert d.status_code == 200 and d.headers["content-type"].startswith("application/zip") and len(d.content) > 5000
    return st, d.content


def test_python_target_compile_parity_and_cleanroom(ws: dict[str, Any], tmp_path: Path) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    st, data = _compile_and_download(c, pid, "python")
    par = st["parity"]
    assert par["passed"] and par["n_probe_points"] == 32 and par["n_in_domain"] == 26 and par["n_out_of_domain"] == 6
    assert par["status_match"] == par["status_total"] and par["domain_match"] == par["domain_total"] and par["non_finite_count"] == 0
    assert par["max_abs_err"] <= 1e-4
    res = _cleanroom(data, tmp_path, "python")
    assert res.returncode == 0 and "PARITY PASS" in res.stdout, res.stdout + res.stderr
    _assert_negative_corpus_passed(res.stdout)


@pytest.mark.skipif(not HAVE_CARGO, reason="cargo not installed")
def test_rust_target_compile_parity_and_cleanroom(ws: dict[str, Any], tmp_path: Path) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    st, data = _compile_and_download(c, pid, "rust")
    assert st["parity"]["passed"] and st["parity"]["max_abs_err"] <= 1e-4 and st["parity"]["status_match"] == st["parity"]["status_total"]
    res = _cleanroom(data, tmp_path, "rust")
    assert res.returncode == 0 and "PARITY PASS" in res.stdout, res.stdout[-2000:] + res.stderr[-2000:]
    _assert_negative_corpus_passed(res.stdout)
    top = next((tmp_path / "cleanroom_rust" / "x").iterdir())
    lock = (top / "Cargo.lock").read_text(encoding="utf-8")  # SIM-05: runtime-only lock, so `cargo build --locked` is hermetic
    assert "biofax_hypo_native" not in lock and "biofax_sim_runtime" in lock and "--locked" in (top / "verify_parity.py").read_text(encoding="utf-8")
    assert "crates.io" in (top / "README.md").read_text(encoding="utf-8")


@pytest.mark.skipif(not HAVE_CXX, reason="no C++ compiler")
def test_cpp20_target_compile_parity_and_cleanroom(ws: dict[str, Any], tmp_path: Path) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    st, data = _compile_and_download(c, pid, "cpp20")
    assert st["parity"]["passed"] and st["parity"]["max_abs_err"] <= 1e-6 and st["parity"]["status_match"] == st["parity"]["status_total"]
    with zipfile.ZipFile(zipfile_io(data)) as zf:
        blob = b"".join(zf.read(n) for n in zf.namelist())
    assert b"-std=c++20" in blob and b"-ffp-contract=off" in blob and b"-march=native" not in blob
    res = _cleanroom(data, tmp_path, "cpp20")
    assert res.returncode == 0 and "PARITY PASS" in res.stdout, res.stdout[-2000:] + res.stderr[-2000:]
    _assert_negative_corpus_passed(res.stdout)


def _assert_negative_corpus_passed(stdout: str) -> None:
    """SIM-02/10: every standalone clean-room run also executes the shared negative-vector corpus and must reject all of it."""
    from biofax_agent.sim.parity_compare import negative_vectors

    n = len(negative_vectors("x"))
    assert f"negative vectors: {n}/{n} rejected as specified" in stdout, stdout[-1500:]


def zipfile_io(data: bytes) -> Any:
    import io

    return io.BytesIO(data)


def test_zip_builds_are_byte_deterministic_and_leak_free(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    a = _compile_and_download(c, pid, "python")[1]
    b = _compile_and_download(c, pid, "python")[1]
    assert a == b  # fixed ZipInfo timestamps, sorted members
    with zipfile.ZipFile(zipfile_io(a)) as zf:
        assert all(i.date_time == (1980, 1, 1, 0, 0, 0) for i in zf.infolist())
        text = b"".join(zf.read(n) for n in zf.namelist())
    for needle in (b"/home/", b"/Users/", b"/root/", b"/tmp/", b"file://", str(ws["projects"]).encode()):
        assert needle not in text, needle
    assert zipfile.ZipFile(zipfile_io(a)).read(next(n for n in zipfile.ZipFile(zipfile_io(a)).namelist() if n.endswith("MANIFEST.blake3")))


def test_download_of_unbuilt_heavy_target_is_409(ws: dict[str, Any]) -> None:
    r = _sim(ws["client"], ws["ids"]["certified"], "/download/rust")
    assert r.status_code == 409 and r.json()["error"] == "SIM_TARGET_NOT_BUILT"


def test_sse_compile_events_stream(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    r = _sim(c, pid, "/compile", method="POST", json={"target": "python"})
    assert r.status_code == 202
    sid = r.json()["stream_id"]
    assert sid.startswith("simjob_")
    deadline, names = time.time() + 60, []
    while time.time() < deadline:
        with c.stream("GET", f"/api/v1/runs/{sid}/events") as resp:
            body = "".join(resp.iter_text())
        names = [ln.split(": ", 1)[1] for ln in body.splitlines() if ln.startswith("event: ")]
        if "sim_compile_completed" in names or "sim_compile_failed" in names:
            break
        time.sleep(0.2)
    assert "sim_compile_started" in names and names[-1] == "sim_compile_completed", names
    assert "sim_compile_progress" in names


# ---------------------------------------------------------------------- M5 archetypes: ODE_PDE and ECM
@pytest.mark.parametrize("lang", ["python", "rust", "cpp20"])
def test_ode_pde_trajectory_parity_on_every_target(ws: dict[str, Any], tmp_path: Path, lang: str) -> None:
    if lang == "rust" and not HAVE_CARGO:
        pytest.skip("cargo not installed")
    if lang == "cpp20" and not HAVE_CXX:
        pytest.skip("no C++ compiler")
    c, pid = ws["client"], ws["ids"]["ode"]
    info = _sim(c, pid).json()
    assert info["ready"] and {f["name"]: f["enabled"] for f in info["functions"]}["trajectory"] is True
    t = _run(c, pid, "trajectory", {"t_end_h": 0.002, "steps": 120})["result"]
    assert t["integrator"] == "MPRK22(1.0)" and t["positivity_ok"] is True and t["rho_conv_ok"] is True and t["min_rho_conv"] > 0.05
    assert t["min_value_mM"] > 0 and t["series"]
    st, data = _compile_and_download(c, pid, lang)
    par = st["parity"]
    assert "trajectory" in par["functions_checked"] and par["n_trajectory"] >= 1
    assert par["trajectory_max_abs_err"] <= 1e-6, par
    assert par["passed"]
    res = _cleanroom(data, tmp_path, lang)
    assert res.returncode == 0 and "PARITY PASS" in res.stdout, res.stdout[-1500:] + res.stderr[-1500:]


@pytest.mark.parametrize("lang", ["python", "rust"])
def test_ecm_allocation_parity_on_python_and_rust(ws: dict[str, Any], lang: str) -> None:
    if lang == "rust" and not HAVE_CARGO:
        pytest.skip("cargo not installed")
    c, pid = ws["client"], ws["ids"]["ecm"]
    p = _run(c, pid, "probe", {"glucose_uptake": 10.0, "mu_min": 0.2})["result"]
    assert p["ecm"]["status"] == "OPTIMAL" and p["ecm"]["total_enzyme_mass_g_gdw"] <= p["ecm"]["proteome_budget_g_gdw"]
    st, _ = _compile_and_download(c, pid, lang)
    par = st["parity"]
    assert par["n_ecm"] >= 1 and par["ecm_max_abs_err"] <= 1e-4 and par["passed"], par


def test_ecm_on_cpp20_fails_closed_with_422(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["ecm"]
    info = _sim(c, pid).json()
    assert info["targets"]["cpp20"]["status"] == "UNSUPPORTED_ARCHETYPE"
    r = _sim(c, pid, "/compile", method="POST", json={"target": "cpp20", "wait": True})
    assert r.status_code == 422 and r.json()["error"] == "SIM_ARCHETYPE_UNSUPPORTED" and "CONVEX_ECM_ALLOCATION" in r.json()["detail"]
    assert _sim(c, pid, "/download/cpp20").status_code in (409, 422)


def test_archetype_matrix_is_fail_closed_exactly_where_specified() -> None:
    assert set(ARCHETYPE_TARGET_SUPPORT) == {
        "ALGEBRAIC_CLOSURE", "PARAM_SWEEP", "ODE_PDE", "FIXED_POINT", "MONTE_CARLO", "EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX",
        "MILP_THERMO_LOOPLESS", "CONVEX_ECM_ALLOCATION", "CHEMO_GRAPH_RULE_CHECK",
    }
    for lang in ("python", "rust", "cpp20"):
        for a in ("MILP_THERMO_LOOPLESS", "CHEMO_GRAPH_RULE_CHECK"):
            with pytest.raises(SimArchetypeUnsupportedError):
                check_archetype_support([a], lang)
        check_archetype_support(["ODE_PDE", "CONIC_LP_FLUX"], lang, 40)
    check_archetype_support(["CONVEX_ECM_ALLOCATION"], "python")
    check_archetype_support(["CONVEX_ECM_ALLOCATION"], "rust")
    with pytest.raises(SimArchetypeUnsupportedError):
        check_archetype_support(["CONVEX_ECM_ALLOCATION"], "cpp20")
    check_archetype_support(["CONIC_LP_FLUX"], "cpp20", CPP20_MAX_REACTIONS)  # the bound is inclusive
    with pytest.raises(SimArchetypeUnsupportedError) as ei:
        check_archetype_support(["CONIC_LP_FLUX"], "cpp20", CPP20_MAX_REACTIONS + 1)
    assert "128" in ei.value.detail
    check_archetype_support(["CONIC_LP_FLUX"], "rust", 5000)  # only cpp20 has the dense-simplex limit


def test_milp_archetype_workspace_fails_closed_with_422(ws: dict[str, Any]) -> None:
    pid = ws["ids"]["certified"]
    retarget_workspace(ws["projects"] / pid, ["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX", "MILP_THERMO_LOOPLESS"])
    shutil.rmtree(ws["projects"] / pid / "sim_archive")
    c = ws["client"]
    info = _sim(c, pid).json()
    assert info["ready"] and all(info["targets"][t]["status"] == "UNSUPPORTED_ARCHETYPE" for t in ("python", "rust", "cpp20"))
    for lang in ("python", "rust", "cpp20"):
        r = _sim(c, pid, "/compile", method="POST", json={"target": lang, "wait": True})
        assert r.status_code == 422 and r.json()["error"] == "SIM_ARCHETYPE_UNSUPPORTED", (lang, r.text)


# ------------------------------------------------------------------------------------------ leak scanner
def test_leak_scanner_blocks_host_paths_secrets_and_symlinks(tmp_path: Path) -> None:
    clean = ab.write_clean_zip({"a/readme.txt": b"hello", "a/x.bin": b"\x00\x01\x02"}, tmp_path / "ok.zip", "pkg")
    assert clean and ab.scan_archive_for_leaks(tmp_path / "ok.zip") is None
    for name, payload in {
        "home": b"cfg=/home/alice/work",
        "users": b"/Users/bob/Library",
        "root": b"/root/.cache",
        "tmp": b"/tmp/build123",
        "content": b"/content/drive",
        "fileuri": b"file:///etc/passwd",
        "binary": b"\x7fELF\x00\x00/home/ci/build/\x00\x00",
        "secret": b"KEY=sk-ant-api03-" + b"A" * 40,
        "ghp": b"token ghp_" + b"a" * 36,
    }.items():
        z = tmp_path / f"{name}.zip"
        ab.write_clean_zip({"f/data": payload}, z, "pkg")
        with pytest.raises(ExportLeakDetectedError):
            ab.scan_archive_for_leaks(z)
        assert not z.exists(), f"{name}: tainted zip must be unlinked"
    z = tmp_path / "wsleak.zip"
    ab.write_clean_zip({"f/data": b"see /srv/ws/projects/proj_1/run"}, z, "pkg")
    with pytest.raises(ExportLeakDetectedError):
        ab.scan_archive_for_leaks(z, ["/srv/ws/projects"])
    assert not z.exists()
    link = tmp_path / "sym.zip"
    with zipfile.ZipFile(link, "w") as zf:
        zi = zipfile.ZipInfo("pkg/link")
        zi.create_system = 3
        zi.external_attr = (0o120777 << 16)
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(ExportLeakDetectedError):
        ab.scan_archive_for_leaks(link)


def test_write_clean_zip_rejects_symlinks_and_unsafe_names(tmp_path: Path) -> None:
    with pytest.raises(Exception):  # noqa: B017 - ValueError / ExportLeakDetectedError both acceptable fail-closed forms
        ab.write_clean_zip({"../escape": b"x"}, tmp_path / "bad.zip", "pkg")
    assert not (tmp_path / "bad.zip").exists()
    src = tmp_path / "tree"
    src.mkdir()
    (src / "real.txt").write_text("x")
    (src / "ln").symlink_to(src / "real.txt")
    with pytest.raises(Exception):  # noqa: B017
        ab.collect_dir_files(src)


def test_leak_during_build_maps_to_http_409(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    with mock.patch("biofax_agent.sim.archive_builder.build_target", side_effect=ExportLeakDetectedError("f: contains host path '/home/'")):
        r = _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True})
    assert r.status_code == 409 and r.json()["error"] == "EXPORT_LEAK_DETECTED"


# -------------------------------------------------------------------------------- toolchains and timeouts
def test_missing_cpp_toolchain_degrades_gracefully_while_python_and_in_app_stay_healthy(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    real_which = shutil.which
    sas._toolchain_memo = None

    def which(name: str, *a: Any, **k: Any) -> str | None:
        return None if name in {"g++", "clang++", "c++"} else real_which(name, *a, **k)

    with mock.patch.object(ab.shutil, "which", which):
        info = _sim(c, pid).json()
        assert info["targets"]["cpp20"]["status"] == "UNSUPPORTED_TOOLCHAIN"
        r = _sim(c, pid, "/compile", method="POST", json={"target": "cpp20", "wait": True})
        assert r.status_code in (200, 202) and r.json()["status"] == "UNSUPPORTED_TOOLCHAIN", r.text
        assert _sim(c, pid, "/download/cpp20").status_code in (409, 422)
        assert _run(c, pid, "probe", {})["domain_status"] == "IN_CERTIFIED_DOMAIN"  # in-app simulator unaffected
        py = _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True})
        assert py.json()["status"] == "READY"
    sas._toolchain_memo = None


def test_bounded_process_kills_the_whole_process_group_without_orphans(tmp_path: Path) -> None:
    marker = f"biofax_orphan_probe_{os.getpid()}_{int(time.time() * 1000)}"
    script = f"sleep 300 & sleep 301 & exec -a {marker} sleep 302"
    t0 = time.monotonic()
    with pytest.raises(SimBuildTimeoutError) as ei:
        ab.run_bounded_process(["bash", "-c", script], timeout_s=1.0, label="orphan probe")
    assert time.monotonic() - t0 < 10 and ei.value.timeout_s == 1.0
    time.sleep(0.3)
    left = subprocess.run(["bash", "-c", "ps -eo args | grep -E 'sleep (300|301|302)' | grep -v grep || true"], capture_output=True, text=True).stdout
    assert left.strip() == "", f"orphan children survived: {left!r}"
    out = ab.run_bounded_process(["echo", "ok"], timeout_s=5.0)
    assert out.returncode == 0 and out.stdout.strip() == b"ok"


def test_build_timeout_maps_to_http_504(ws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    if not HAVE_CXX:
        pytest.skip("no C++ compiler")
    monkeypatch.setenv("BIOFAX_SIM_BUILD_TIMEOUT_S", "0.05")
    c, pid = ws["client"], ws["ids"]["certified"]
    r = _sim(c, pid, "/compile", method="POST", json={"target": "cpp20", "wait": True})
    assert r.status_code == 504 and r.json()["error"] == "SIM_BUILD_TIMEOUT", r.text


# ---------------------------------------------------------------------------------- sqlite crash recovery
def test_sqlite_wal_crash_recovery_marks_interrupted_jobs(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.upsert_sim_compile_job("j1", "p1", "r1", "rust", "d" * 64, "COMPILING", {"stage": "compile"})
    db.upsert_sim_compile_job("j2", "p1", "r1", "cpp20", "d" * 64, "READY", {})
    db.upsert_sim_compile_job("j3", "p2", "r2", "python", "d" * 64, "QUEUED", {})
    assert db._conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    del db  # simulated kill: no clean shutdown
    db2 = StateDB(tmp_path / "state.db")
    assert sorted(db2.recover_interrupted_sim_jobs()) == ["j1", "j3"]
    rows = {r["job_id"]: r for r in db2.list_sim_compile_jobs()}
    assert rows["j1"]["status"] == "INTERRUPTED" and rows["j1"]["payload"]["error_code"] == "BUILD_INTERRUPTED"
    assert rows["j2"]["status"] == "READY" and all(r["seal_ok"] for r in rows.values())
    assert db2.recover_interrupted_sim_jobs() == []  # idempotent
    assert SealTag.SIM_BUILD_JOB == 0x33


def test_service_startup_recovers_interrupted_jobs(world: dict[str, Any], tmp_path: Path) -> None:
    dest = tmp_path / "projects"
    shutil.copytree(world["projects"], dest)
    pid = world["ids"]["certified"]
    with StateDB(dest / pid / "state.db") as db:
        db.upsert_sim_compile_job("simjob_x", pid, "simjob_x", "rust", "d" * 64, "COMPILING", {"stage": "compile"})
    c = _client(dest)  # app start-up runs SimArchiveService.recover()
    assert _sim(c, pid).status_code == 200
    with StateDB(dest / pid / "state.db") as db:
        row = next(r for r in db.list_sim_compile_jobs(pid) if r["job_id"] == "simjob_x")
    assert row["status"] == "INTERRUPTED" and row["seal_ok"]
    tgt = _sim(c, pid).json()["targets"]["rust"]
    assert tgt["status"] in {"INTERRUPTED", "NOT_BUILT", "UNSUPPORTED_TOOLCHAIN"}  # never stuck on COMPILING after a crash


def test_seal_tags_are_distinct_and_in_the_sim_range() -> None:
    tags = [SealTag.SIM_ARCHIVE_MANIFEST, SealTag.SIM_ARCHIVE_ARTIFACT, SealTag.SIM_PARITY_RECEIPT, SealTag.SIM_BUILD_JOB, SealTag.SIM_EXPORT_BUNDLE]
    assert [int(t) for t in tags] == [0x30, 0x31, 0x32, 0x33, 0x34]


# ---------------------------------------------------------------------------------------------- locking / gc
def test_flock_serialises_concurrent_builders(tmp_path: Path) -> None:
    lock = tmp_path / "build.lock"
    state = {"inside": 0, "max_inside": 0}
    guard = threading.Lock()

    def worker() -> None:
        with ab.file_lock(lock):
            with guard:
                state["inside"] += 1
                state["max_inside"] = max(state["max_inside"], state["inside"])
            time.sleep(0.15)
            with guard:
                state["inside"] -= 1

    ts = [threading.Thread(target=worker) for _ in range(4)]
    t0 = time.monotonic()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert state["max_inside"] == 1 and time.monotonic() - t0 >= 0.55


def test_gc_prunes_stale_stages_but_never_projects_or_sealed_zips(ws: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "gc_cache"
    monkeypatch.setenv("BIOFAX_SIM_CACHE_DIR", str(cache))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "gc_target"))
    cache.mkdir()
    old, new = time.time() - 7200, time.time()
    for name, ts in (("rust_sim_old", old), ("cpp_sim_fresh", new)):
        d = cache / name
        d.mkdir()
        (d / "blob").write_bytes(b"x" * 1024)
        os.utime(d, (ts, ts))
    (cache / "runtime_stage").mkdir()
    for i, ts in enumerate((old, old + 10, new)):
        d = cache / "runtime_stage" / f"digest{i}"
        d.mkdir()
        (d / "blob").write_bytes(b"x" * 2048)
        os.utime(d, (ts, ts))
    (cache / "crate_stage").mkdir()
    (cache / "crate_stage" / "blob").write_bytes(b"x" * (2 * 1048576))
    standalone = tmp_path / "gc_target" / "biofax_sim_standalone" / "release"
    standalone.mkdir(parents=True)
    (standalone / "big").write_bytes(b"x" * (3 * 1048576))
    # a sealed project zip must survive any pruning
    c, pid = ws["client"], ws["ids"]["certified"]
    assert _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True}).json()["status"] == "READY"
    zp = ws["projects"] / pid / "sim_archive" / "sim_python.zip"
    before = zp.read_bytes()
    rep = ab.gc_build_cache(1.0)
    assert not (cache / "rust_sim_old").exists() and (cache / "cpp_sim_fresh").exists()
    assert [p.name for p in (cache / "runtime_stage").iterdir()] == ["digest2"] or not (cache / "runtime_stage").exists()
    assert rep["within_budget"] and rep["after_mb"] <= 1.0 and rep["removed"]
    assert zp.read_bytes() == before and (ws["projects"] / pid / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").is_file()
    assert _sim(c, pid, "/download/python").status_code == 200  # archive still verifies after gc
    assert ab.gc_build_cache(1.0)["removed"] == []  # idempotent


def test_gc_waits_for_an_active_build_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path / "gc2"))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "gc2_target"))
    (tmp_path / "gc2").mkdir()
    (tmp_path / "gc2_target").mkdir()
    done = threading.Event()
    with ab.file_lock(tmp_path / "gc2_target" / ".biofax_sim_build.lock"):
        t = threading.Thread(target=lambda: (ab.gc_build_cache(512.0), done.set()))
        t.start()
        assert not done.wait(0.5), "gc must block while a build holds the shared lock"
    t.join(timeout=10)
    assert done.is_set()


# ------------------------------------------------------------------------------------------------- CLI
def test_cli_sim_archive_seal_run_compile_gc(ws: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pdir = ws["projects"] / ws["ids"]["certified"]
    shutil.rmtree(pdir / "sim_archive")
    runner = CliRunner()
    r = runner.invoke(cli_main, ["sim-archive", "seal", "--project", str(pdir)])
    assert r.exit_code == 0, r.output
    sealed = json.loads(r.output.strip().splitlines()[-1])
    assert sealed["sealed"] is True and len(sealed["manifest_seal"]) == 64 and "probe" in sealed["functions"]
    r = runner.invoke(cli_main, ["sim-archive", "run", "--project", str(pdir), "--function", "probe", "--args", '{"glucose_uptake": 18, "mu_min": 0.2}'])
    assert r.exit_code == 0 and "OUT_OF_CERTIFIED_DOMAIN" in r.output  # printed in stdout JSON and the stderr NOTE
    body = json.loads(r.output[r.output.index("{") : r.output.rindex("}") + 1])
    assert body["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN"
    r = runner.invoke(cli_main, ["sim-archive", "run", "--project", str(pdir), "--function", "probe"])
    assert r.exit_code == 0 and '"IN_CERTIFIED_DOMAIN"' in r.output
    r = runner.invoke(cli_main, ["sim-archive", "compile", "--project", str(pdir), "--target", "python"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output.strip().splitlines()[-1])["status"] == "READY"
    r = runner.invoke(cli_main, ["sim-archive", "gc", "--max-cache-mb", "512"])
    assert r.exit_code == 0 and json.loads(r.output.strip().splitlines()[-1])["within_budget"] is True


@pytest.mark.parametrize("kind", ["infeasible", "inconclusive", "draft"])
def test_cli_seal_rejects_non_certified_workspaces(ws: dict[str, Any], kind: str) -> None:
    pdir = ws["projects"] / ws["ids"][kind]
    r = CliRunner().invoke(cli_main, ["sim-archive", "seal", "--project", str(pdir)])
    assert r.exit_code == 1 and "NOT_CERTIFIED" in (r.output or "")
    assert not (pdir / "sim_archive").exists()


def test_cli_seal_rejects_tampered_workspace(ws: dict[str, Any]) -> None:
    pdir = ws["projects"] / ws["ids"]["certified"]
    shutil.rmtree(pdir / "sim_archive")
    flip_one_byte(pdir / "PATHWAY_DOSSIER.md")
    r = CliRunner().invoke(cli_main, ["sim-archive", "seal", "--project", str(pdir)])
    assert r.exit_code == 1 and "AUDIT_FAILED" in r.output and not (pdir / "sim_archive").exists()


def test_cli_compile_unsupported_archetype_exits_nonzero(ws: dict[str, Any]) -> None:
    pdir = ws["projects"] / ws["ids"]["ecm"]
    r = CliRunner().invoke(cli_main, ["sim-archive", "compile", "--project", str(pdir), "--target", "cpp20"])
    assert r.exit_code == 1 and "SIM_ARCHETYPE_UNSUPPORTED" in r.output


def test_serve_exposes_auto_compile_sim_option() -> None:
    r = CliRunner().invoke(cli_main, ["serve", "--help"])
    assert r.exit_code == 0 and "--auto-compile-sim" in r.output and "none|python|all" in r.output.replace("[", "").replace("]", "")


def test_rust_cli_version_flag_does_not_block_on_stdin() -> None:
    from biofax_agent.sim.native_runtime import locate_runtime_binary

    exe = str(locate_runtime_binary())
    t0 = time.monotonic()
    proc = subprocess.Popen([exe, "--version"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # stdin left OPEN
    try:
        assert proc.stdout is not None
        out = proc.stdout.read()  # EOF only once the process exits on its own, without us ever closing its stdin
        proc.wait(timeout=5)
    finally:
        proc.kill()
    assert proc.returncode == 0 and b"biofax_sim_runtime" in out and time.monotonic() - t0 < 1.0


def test_compile_accepts_spec_aliases_target_lang_and_timeout(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["certified"]
    r = _sim(c, pid, "/compile", method="POST", json={"target_lang": "python", "timeout_s": 60, "wait": True})
    assert r.status_code == 200 and r.json()["status"] == "READY" and r.json()["target"] == "python"
