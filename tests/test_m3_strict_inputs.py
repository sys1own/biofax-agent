"""M3 regression (SIM-02/10/17): ONE strict argument contract for the in-app runtime and the python / rust / cpp20 targets, a shared
negative-vector corpus inside the differential gate, and an honest `verify_parity.py` (full stderr, integrity skips are not passes)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.sim import archive_builder as ab
from biofax_agent.sim import parity_compare as pc
from biofax_agent.sim.sim_core import Model, handle, handle_text
from biofax_agent.web.app import create_app
from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_live_run_pipeline import Harness

pytestmark = pytest.mark.usefixtures("native_runtime")


@pytest.fixture(scope="module", autouse=True)
def _sim_cache(tmp_path_factory: pytest.TempPathFactory) -> Any:
    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path_factory.mktemp("simcache")))
    yield
    mp.undo()


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory, _sim_cache: Any) -> dict[str, Any]:
    root = tmp_path_factory.mktemp("m3")
    h = Harness(root / "h", [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    dest = root / "projects"
    shutil.copytree(h.projects, dest)
    c = TestClient(create_app(projects_dir=dest, max_run_usd=5.0, live=LiveConfig(provider="deepseek"), auto_compile_sim="none"))
    spec = json.loads((dest / pid / "sim_archive" / "model_spec.json").read_text(encoding="utf-8"))
    return {"client": c, "pid": pid, "spec": spec, "root": root}


def _post(w: dict[str, Any], text: str) -> Any:
    return w["client"].post(f"/api/v1/projects/{w['pid']}/simulator/run", content=text, headers={"content-type": "application/json"})


# ------------------------------------------------------------------------------------------------ the corpus itself
def test_corpus_is_deterministic_unique_and_covers_every_documented_class() -> None:
    a, b = pc.negative_vectors("R1"), pc.negative_vectors("R1")
    assert a == b and len({v["name"] for v in a}) == len(a) >= 60
    names = " ".join(v["name"] for v in a)
    for needle in ("nan_literal", "inf_literal", "overflow_literal", "null", "bool", "string", "steps_float", "steps_integral_float",
                   "steps_zero", "steps_one", "overrides_array", "overrides_pair_overflow", "levels_bool", "include_flux", "axis"):
        assert needle in names, needle


def test_in_app_runtime_conforms_to_the_full_negative_corpus(world: dict[str, Any]) -> None:
    m = Model(world["spec"])
    errs = pc.run_negative_vectors(pc.negative_vectors(world["spec"]["rxn_ids"][0]), lambda t: _as_exit(handle_text(m, t)))
    assert errs == []


def _as_exit(r: tuple[int, dict[str, Any]]) -> tuple[int, str]:
    return r[0], json.dumps(r[1])


@pytest.mark.parametrize("v", pc.negative_vectors("R1"), ids=lambda v: v["name"])
def test_http_api_rejects_every_negative_vector_without_a_500(world: dict[str, Any], v: dict[str, Any]) -> None:
    text = v["request"].replace('"R1"', json.dumps(world["spec"]["rxn_ids"][0]))
    r = _post(world, text)
    assert r.status_code in (400, 422), (r.status_code, r.text[:200])  # never 200 (coercion) and never 500
    body = r.json()
    code = body.get("error") if isinstance(body.get("error"), str) else (body.get("error") or {}).get("code")
    assert r.status_code == 422 or code in v["codes"], body


def test_the_two_audited_crashes_are_closed(world: dict[str, Any]) -> None:
    """SIM-02/10: bound_overrides=[] was an HTTP 500 (`.items`), and an overflowing literal used to widen a bound silently."""
    rid = world["spec"]["rxn_ids"][0]
    assert _post(world, '{"function":"probe","args":{"bound_overrides":[]}}').status_code == 400
    assert _post(world, '{"function":"probe","args":{"bound_overrides":{"%s":[0,1e999]}}}' % rid).status_code == 400
    assert _post(world, '{"function":"probe","args":{"glucose_uptake":NaN}}').status_code == 400


def test_boundary_values_are_accepted_exactly_at_the_documented_limits(world: dict[str, Any]) -> None:
    m = Model(world["spec"])
    umax = float(world["spec"]["lock"]["uptake_max"])
    for args in ({"glucose_uptake": 0}, {"glucose_uptake": 1000}, {"mu_min": 0}, {"mu_min": 10}, {"glucose_uptake": umax},
                 {"include_flux": True}, {"include_flux": False}, {"bound_overrides": {}}):
        assert handle(m, {"function": "probe", "args": args})["ok"] is True, args
    assert handle(m, {"function": "sweep_1d", "args": {"steps": 2}})["ok"] and handle(m, {"function": "sweep_1d", "args": {"steps": 201}})["ok"]
    assert handle(m, {"function": "probe", "args": {"glucose_uptake": umax + 1e-6}})["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN"
    assert handle(m, {"function": "probe", "args": {"glucose_uptake": umax}})["domain_status"] == "IN_CERTIFIED_DOMAIN"
    assert handle(m, {"function": "pareto_query", "args": {"n_points": 2}})["ok"]
    assert handle(m, {"function": "bound_scan", "args": {"levels": [0, 0.999]}})["ok"]


# ---------------------------------------------------------------------------------------------------- the build gate
def test_build_gate_rejects_a_lenient_target(tmp_path: Path, world: dict[str, Any]) -> None:
    lenient = tmp_path / "lenient.py"
    lenient.write_text('import sys\nsys.stdin.read()\nprint(\'{"ok": true, "responses": []}\')\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="negative-vector conformance failed"):
        ab.run_negative_vector_gate([sys.executable, "-I", str(lenient)], world["spec"], target_lang="python", cwd=tmp_path)


def test_build_gate_rejects_a_crashing_target(tmp_path: Path, world: dict[str, Any]) -> None:
    crashing = tmp_path / "crash.py"
    crashing.write_text("import sys\nsys.stdin.read()\nraise SystemExit(139)\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="negative-vector conformance failed"):
        ab.run_negative_vector_gate([sys.executable, "-I", str(crashing)], world["spec"], target_lang="python", cwd=tmp_path)


# --------------------------------------------------------------------------------------- verify_parity.py (SIM-17)
def _unzip_python_bundle(w: dict[str, Any], dest: Path) -> Path:
    r = w["client"].post(f"/api/v1/projects/{w['pid']}/simulator/compile", json={"target": "python", "wait": True})
    assert r.status_code in (200, 202), r.text
    d = w["client"].get(f"/api/v1/projects/{w['pid']}/simulator/download/python")
    assert d.status_code == 200
    zp = dest / "sim_python.zip"
    dest.mkdir(parents=True, exist_ok=True)
    zp.write_bytes(d.content)
    with zipfile.ZipFile(zp) as zf:
        zf.extractall(dest / "x")
    return next((dest / "x").iterdir())


_NO_BLAKE3 = (
    "import runpy, sys\nsys.modules['blake3'] = None  # `import blake3` -> ImportError\n"
    "sys.argv = ['verify_parity.py'] + sys.argv[1:]\nrunpy.run_path('verify_parity.py', run_name='__main__')\n"
)


def _vp(top: Path, *args: str, hide_blake3: bool = False) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-I", "-c", _NO_BLAKE3, *args] if hide_blake3 else [sys.executable, "-I", "verify_parity.py", *args]
    return subprocess.run(cmd, cwd=top, capture_output=True, text=True, timeout=600, env={"PATH": "/usr/bin:/bin"})


def test_verify_parity_runs_the_negative_corpus_and_passes(world: dict[str, Any], tmp_path: Path) -> None:
    top = _unzip_python_bundle(world, tmp_path / "ok")
    r = _vp(top)
    assert r.returncode == 0 and "PARITY PASS" in r.stdout, r.stdout + r.stderr
    n = len(pc.negative_vectors("x"))
    assert f"negative vectors: {n}/{n} rejected as specified" in r.stdout


def test_skipped_integrity_check_is_a_distinct_non_pass_unless_explicitly_allowed(world: dict[str, Any], tmp_path: Path) -> None:
    top = _unzip_python_bundle(world, tmp_path / "skip")
    strict = _vp(top, hide_blake3=True)
    assert strict.returncode == 3 and "INTEGRITY_SKIPPED" in strict.stdout and "PARITY PASS" not in strict.stdout, strict.stdout
    ok = _vp(top, "--allow-skip-integrity", hide_blake3=True)
    assert ok.returncode == 0 and "PARITY PASS" in ok.stdout and "explicitly allowed" in ok.stdout, ok.stdout + ok.stderr


def test_verify_parity_prints_the_full_stderr_of_a_failing_simulator(world: dict[str, Any], tmp_path: Path) -> None:
    top = _unzip_python_bundle(world, tmp_path / "stderr")
    sim = top / "simulator.py"
    sim.write_text("import sys\nsys.stderr.write('BOOM_MARKER_' + 'x' * 5000 + '_END_MARKER')\nsys.exit(1)\n", encoding="utf-8")
    r = _vp(top, "--allow-skip-integrity")
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "BOOM_MARKER_" in out and "_END_MARKER" in out and "--- stderr ---" in out  # nothing truncated
    assert "manifest: MISMATCH simulator.py" in out  # the tampered file is also reported
