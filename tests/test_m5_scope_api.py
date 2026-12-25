"""M5 regression (SIM-09/11/14/16): honest growth-model / certification scope, LP-only scope caveats, compile cache + status
codes, dynamic capabilities, and the legacy export routed through the sealed simulator archive."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from biofax_agent.cli import main as cli_main
from biofax_agent.service import sim_archive_service as sas
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.sim.sim_core import Model, handle
from biofax_agent.storage.state_db import StateDB
from biofax_agent.web.app import create_app
from tests.support_llm import MIXED_ACID_NETWORK
from tests.support_sim_archive import retarget_workspace
from tests.test_live_run_pipeline import SPEC, Harness

pytestmark = pytest.mark.usefixtures("native_runtime")


@pytest.fixture(scope="module", autouse=True)
def _sim_cache(tmp_path_factory: pytest.TempPathFactory) -> Any:
    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path_factory.mktemp("simcache")))
    yield
    mp.undo()


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory, _sim_cache: Any) -> dict[str, Any]:
    root = tmp_path_factory.mktemp("m5")
    dest = root / "projects"
    dest.mkdir()
    ids: dict[str, str] = {}
    for key, over in (("ecoli", {}), ("cglu", {"chassis_profile": "cglu_iCW773", "mu_min": None})):
        h = Harness(root / key, [MIXED_ACID_NETWORK])
        spec = {k: v for k, v in over.items() if v is not None}
        if "mu_min" in over:
            body = {k: v for k, v in SPEC.items() if k != "mu_min"}
            r = h.client.post("/api/v1/projects", json={**body, **spec})
            assert r.status_code == 200, r.text
            pid = r.json()["project_id"]
        else:
            pid = h.project(**spec)
        h.run(pid)
        ids[key] = pid
        for p in h.projects.iterdir():
            if p.is_dir() and p.name.startswith("proj_"):
                shutil.copytree(p, dest / p.name)
    return {"projects": dest, "ids": ids}


@pytest.fixture()
def ws(base: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    dest = tmp_path / "projects"
    shutil.copytree(base["projects"], dest)
    c = TestClient(create_app(projects_dir=dest, max_run_usd=5.0, live=LiveConfig(provider="deepseek"), auto_compile_sim="none"))
    return {"projects": dest, "ids": base["ids"], "client": c}


def _sim(c: TestClient, pid: str, path: str = "", **kw: Any) -> Any:
    return c.request(kw.pop("method", "GET"), f"/api/v1/projects/{pid}/simulator{path}", **kw)


# ------------------------------------------------------------------------------------------------- SIM-09
def test_non_gam_chassis_records_growth_model_none_and_an_honest_pathway_only_scope(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["cglu"]
    info = _sim(c, pid).json()
    assert info["ready"] and info["growth_model"] == "none" and info["mu_min_binding"] is False
    assert info["certification_scope"] == "PATHWAY_ONLY_CHASSIS_UNCHECKED" and "cglu_iCW773" in info["scope_qualifier"]
    assert "CERTIFIED_PATHWAY_ONLY" in info["scope_qualifier"] and "HOST" not in info["scope_qualifier"].replace("host-", "")
    assert "informational" in info["growth_note"] and info["scope_caveat"] is None
    assert info["domain_box"]["growth_model"] == "none" and info["domain_box"]["mu_min_binding"] is False
    man = json.loads((ws["projects"] / pid / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").read_text())
    assert man["growth_model"] == "none" and "cglu_iCW773" in man["scope_qualifier"]  # sealed in the manifest, not only computed in the UI
    r = _sim(c, pid, "/run", method="POST", json={"function": "probe", "args": {}}).json()
    assert r["growth_model"] == "none" and r["growth_note"] and r["certification_scope"] == "PATHWAY_ONLY_CHASSIS_UNCHECKED"


def test_mu_min_really_is_inert_without_a_growth_model_so_the_note_is_truthful(ws: dict[str, Any]) -> None:
    spec = json.loads((ws["projects"] / ws["ids"]["cglu"] / "sim_archive" / "model_spec.json").read_text())
    m = Model(spec)
    assert m.gam == 0
    lo = handle(m, {"function": "probe", "args": {"mu_min": 0.0}})["result"]["v_prod_max"]
    hi = handle(m, {"function": "probe", "args": {"mu_min": 5.0}})["result"]["v_prod_max"]
    assert lo == pytest.approx(hi, abs=1e-9)  # a flat mu_min sweep: exactly what the banner tells the researcher
    assert handle(m, {"function": "info", "args": {}})["result"]["growth_model"] == "none"


def test_growth_coupled_chassis_has_no_growth_note(ws: dict[str, Any]) -> None:
    info = _sim(ws["client"], ws["ids"]["ecoli"]).json()
    assert info["growth_model"] == "gam_atp_proxy" and info["mu_min_binding"] is True and info["growth_note"] is None
    assert "GAM/NGAM" in info["scope_qualifier"]


# ------------------------------------------------------------------------------------------------- SIM-11
def test_lp_only_scope_caveat_is_in_every_response_for_milp_and_chemo_models(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["ecoli"]
    assert _sim(c, pid).json()["scope_caveat"] is None
    retarget_workspace(ws["projects"] / pid, ["EXACT_RATIONAL_CONSERVATION", "CONIC_LP_FLUX", "MILP_THERMO_LOOPLESS", "CHEMO_GRAPH_RULE_CHECK"])
    shutil.rmtree(ws["projects"] / pid / "sim_archive")
    info = _sim(c, pid).json()
    assert info["ready"] and "MILP_THERMO_LOOPLESS" in info["scope_caveat"] and "CHEMO_GRAPH_RULE_CHECK" in info["scope_caveat"]
    for fn in ("probe", "sweep_1d", "bound_scan", "sensitivity"):
        body = _sim(c, pid, "/run", method="POST", json={"function": fn, "args": {}}).json()
        assert "LP-only" in body["scope_caveat"], fn
    for lang in ("python", "rust", "cpp20"):  # standalone targets stay fail-closed
        assert _sim(c, pid, "/compile", method="POST", json={"target": lang, "wait": True}).status_code == 422


# ------------------------------------------------------------------------------------------------- SIM-14
def test_compile_status_codes_cache_hit_and_force_rebuild(ws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    c, pid = ws["client"], ws["ids"]["ecoli"]
    r1 = _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True})
    assert r1.status_code == 200 and r1.json()["status"] == "READY" and r1.json()["cache_hit"] is False  # finished synchronously
    key = r1.json()["state"]["cache_key"]
    assert key and key.count("|") == 2 and r1.json()["state"]["zip_seal"]
    with StateDB(ws["projects"] / pid / "state.db") as db:
        jobs_before = len(db.list_sim_compile_jobs(pid))
    t0 = time.perf_counter()
    r2 = _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True})
    dt = time.perf_counter() - t0
    assert r2.status_code == 200 and r2.json()["cache_hit"] is True and r2.json()["state"]["zip_seal"] == r1.json()["state"]["zip_seal"]
    assert dt < 0.5, f"cache hit took {dt:.3f}s"  # server-side admission + verification only; no emit / compile / parity
    with StateDB(ws["projects"] / pid / "state.db") as db:
        assert len(db.list_sim_compile_jobs(pid)) == jobs_before  # no new job row
    r3 = _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True, "force_rebuild": True})
    assert r3.status_code == 200 and r3.json()["cache_hit"] is False and r3.json()["job_id"]
    assert r3.json()["state"]["zip_seal"] == r1.json()["state"]["zip_seal"]  # byte-deterministic rebuild
    monkeypatch.setattr(sas, "emitter_version", lambda: "changed-emitter")  # an emitter change invalidates the key
    r4 = _sim(c, pid, "/compile", method="POST", json={"target": "python", "wait": True})
    assert r4.json()["cache_hit"] is False and r4.json()["state"]["cache_key"].endswith("|changed-emitter")


def test_async_compile_is_202_and_wait_true_is_200(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["ecoli"]
    a = _sim(c, pid, "/compile", method="POST", json={"target": "python", "force_rebuild": True})
    assert a.status_code == 202 and a.json()["status"] in ("QUEUED", "COMPILING") and "state" not in a.json()
    deadline = time.time() + 60
    while time.time() < deadline and _sim(c, pid).json()["targets"]["python"]["status"] != "READY":
        time.sleep(0.2)
    assert _sim(c, pid).json()["targets"]["python"]["status"] == "READY"


def test_capabilities_exports_follow_the_real_toolchains(ws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    c = ws["client"]
    caps = c.get("/api/v1/capabilities").json()
    for lang, t in caps["simulator_archive"]["targets"].items():
        assert caps["exports"][lang] is t
    assert caps["exports"]["python"] is True and caps["exports"]["sbml"] is True and caps["exports"]["bundle"] is True
    fake = {"python": {"available": True}, "rust": {"available": False}, "cpp20": {"available": True}}
    monkeypatch.setattr("biofax_agent.service.project_service.toolchains", lambda: fake)
    caps = c.get("/api/v1/capabilities").json()
    assert caps["exports"]["rust"] is False and caps["exports"]["cpp20"] is True


# ------------------------------------------------------------------------------------------------- SIM-16
def test_legacy_export_sim_serves_the_sealed_archive_zip(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["ecoli"]
    legacy = c.get(f"/api/v1/projects/{pid}/export/sim?lang=python")
    assert legacy.status_code == 200 and legacy.headers["content-type"].startswith("application/zip")
    sealed = _sim(c, pid, "/download/python")
    assert legacy.content == sealed.content  # one artifact, one seal (BLAKE3 0x34)
    assert c.get(f"/api/v1/projects/{pid}/export/sim").content == sealed.content  # default language
    nb = c.get(f"/api/v1/projects/{pid}/export/sim?lang=rust")
    assert nb.status_code == 409 and nb.json()["error"] == "SIM_TARGET_NOT_BUILT"
    assert c.get(f"/api/v1/projects/{pid}/export/sim?lang=fortran").status_code == 400


def test_legacy_export_sim_refuses_a_tampered_archive(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["ids"]["ecoli"]
    assert c.get(f"/api/v1/projects/{pid}/export/sim?lang=python").status_code == 200
    z = ws["projects"] / pid / "sim_archive" / "sim_python.zip"
    raw = bytearray(z.read_bytes())
    raw[len(raw) // 2] ^= 1
    z.write_bytes(bytes(raw))
    r = c.get(f"/api/v1/projects/{pid}/export/sim?lang=python")
    assert r.status_code == 409 and r.json()["error"] in ("AUDIT_FAILED", "ARCHIVE_TAMPERED")


def test_cli_export_sim_writes_sbml_and_the_sealed_zip(ws: dict[str, Any], tmp_path: Path) -> None:
    pdir = ws["projects"] / ws["ids"]["ecoli"]
    out = tmp_path / "out"
    r = CliRunner().invoke(cli_main, ["export-sim", "--workspace", str(pdir), "--lang", "python", "--out-dir", str(out)])
    assert r.exit_code == 0, r.output
    assert (out / "pathway.sbml.xml").is_file() and (out / "sim_python.zip").read_bytes() == (pdir / "sim_archive" / "sim_python.zip").read_bytes()
    assert not (out / "simulator.py").exists()  # no stale unsealed single-function script
    assert CliRunner().invoke(cli_main, ["export-sim", "--workspace", str(pdir), "--lang", "cobol"]).exit_code != 0


# ------------------------------------------------------------------------------------- manifest canonical form
@pytest.mark.parametrize("mutate", ["rename_defaulted_key", "reformat_whitespace", "unknown_key"])
def test_manifest_edits_the_seal_alone_cannot_see_still_fail_closed(ws: dict[str, Any], mutate: str) -> None:
    c, pid = ws["client"], ws["ids"]["ecoli"]
    mp = ws["projects"] / pid / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json"
    raw = mp.read_text()
    if mutate == "rename_defaulted_key":  # a defaulted field renamed: the parser would fall back to the default and the seal would still match
        assert '"tier1_seconds"' in raw
        raw = raw.replace('"tier1_seconds"', '"tier1_secondz"')
    elif mutate == "reformat_whitespace":
        raw = json.dumps(json.loads(raw))
    else:
        d = json.loads(raw)
        d["injected"] = "x"
        raw = json.dumps(d, indent=2, sort_keys=True) + "\n"
    mp.write_text(raw)
    info = _sim(c, pid).json()
    assert info["ready"] is False and info["code"] == "ARCHIVE_TAMPERED"
    assert _sim(c, pid, "/run", method="POST", json={"function": "probe", "args": {}}).status_code == 422
