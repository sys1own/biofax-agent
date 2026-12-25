"""M2 regression (SIM-01/04/06/08): one shared archive verifier across `biofax audit`, `/audit`, `/export/bundle` and
`sim-archive verify`; a manifest-less populated archive is tamper evidence (never re-sealed over); a corrupted
`run_results.json` still opens as HTTP 200 + `integrity: TAMPERED`; the rail is read-only."""

from __future__ import annotations

import io
import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from biofax_agent.cli import main as cli_main
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.web.app import create_app
from tests.support_llm import MIXED_ACID_NETWORK
from tests.support_sim_archive import flip_one_byte
from tests.test_live_run_pipeline import Harness

pytestmark = pytest.mark.usefixtures("native_runtime")
HAVE_CARGO = shutil.which("cargo") is not None


@pytest.fixture(scope="module", autouse=True)
def _sim_cache(tmp_path_factory: pytest.TempPathFactory) -> Any:
    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path_factory.mktemp("simcache")))
    yield
    mp.undo()


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory, _sim_cache: Any) -> dict[str, Any]:
    """One certified, auto-sealed project with python (+ rust when cargo exists) targets compiled."""
    root = tmp_path_factory.mktemp("m2")
    h = Harness(root / "h", [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    dest = root / "projects"
    shutil.copytree(h.projects, dest)
    c = TestClient(create_app(projects_dir=dest, max_run_usd=5.0, live=LiveConfig(provider="deepseek"), auto_compile_sim="none"))
    langs = ["python", "rust"] if HAVE_CARGO else ["python"]
    for lang in langs:
        r = c.post(f"/api/v1/projects/{pid}/simulator/compile", json={"target": lang, "wait": True})
        assert r.status_code in (200, 202), r.text
    assert c.get(f"/api/v1/projects/{pid}/simulator").json()["targets"]["python"]["status"] == "READY"
    return {"projects": dest, "pid": pid, "langs": langs}


@pytest.fixture()
def ws(base: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    dest = tmp_path / "projects"
    shutil.copytree(base["projects"], dest)
    c = TestClient(create_app(projects_dir=dest, max_run_usd=5.0, live=LiveConfig(provider="deepseek"), auto_compile_sim="none"))
    return {"projects": dest, "pid": base["pid"], "pdir": dest / base["pid"], "client": c, "langs": base["langs"]}


def _cli(*args: str) -> Any:
    return CliRunner().invoke(cli_main, list(args))


def test_clean_archive_audits_ok_before_and_after_tier2(ws: dict[str, Any]) -> None:
    r = _cli("audit", "--project", str(ws["pdir"]))
    assert r.exit_code == 0, r.output
    assert "sim_archive_ok" in r.output  # the archive is part of the audit verdict
    v = _cli("sim-archive", "verify", "--project", str(ws["pdir"]), "--json")
    assert v.exit_code == 0 and json.loads(v.output)["ok"] is True
    a = ws["client"].get(f"/api/v1/projects/{ws['pid']}/audit").json()
    assert a["ok"] is True and a["sim_archive_ok"] is True


ARCHIVE_TARGETS = ["SIM_ARCHIVE_MANIFEST.json", "model_spec.json", "sim_python.zip", "sim_rust.zip"]


@pytest.mark.parametrize("name", ARCHIVE_TARGETS)
def test_one_byte_flip_in_any_archive_file_fails_audit_audit_endpoint_bundle_and_verify(ws: dict[str, Any], name: str) -> None:
    if name == "sim_rust.zip" and not HAVE_CARGO:
        pytest.skip("cargo not available")
    pdir, c, pid = ws["pdir"], ws["client"], ws["pid"]
    flip_one_byte(pdir / "sim_archive" / name)
    r = _cli("audit", "--project", str(pdir))
    assert r.exit_code == 6, r.output
    assert "ARCHIVE_TAMPERED" in r.output and "TAMPER DETECTED: TAMPER DETECTED" not in r.output  # SIM-19: no doubled prefix
    a = c.get(f"/api/v1/projects/{pid}/audit").json()
    assert a["ok"] is False and a["archive_code"] == "ARCHIVE_TAMPERED"
    assert c.get(f"/api/v1/projects/{pid}/export/bundle").status_code == 409
    v = _cli("sim-archive", "verify", "--project", str(pdir))
    assert v.exit_code == 6, v.output


def test_missing_manifest_on_a_populated_archive_is_tamper_and_preserves_the_zips(ws: dict[str, Any]) -> None:
    pdir, c, pid = ws["pdir"], ws["client"], ws["pid"]
    arch = pdir / "sim_archive"
    before = {p.name: p.read_bytes() for p in arch.glob("sim_*.zip")}
    assert before
    (arch / "SIM_ARCHIVE_MANIFEST.json").unlink()
    sim = c.get(f"/api/v1/projects/{pid}/simulator").json()
    assert sim["ready"] is False and sim["code"] == "ARCHIVE_TAMPERED"
    assert c.post(f"/api/v1/projects/{pid}/simulator/run", json={"function": "probe", "args": {}}).status_code == 422
    assert not (arch / "SIM_ARCHIVE_MANIFEST.json").exists()  # nothing re-sealed behind the user's back
    assert {p.name: p.read_bytes() for p in arch.glob("sim_*.zip")} == before  # sealed Tier-2 artifacts preserved
    assert _cli("audit", "--project", str(pdir)).exit_code == 6
    assert _cli("sim-archive", "seal", "--project", str(pdir)).exit_code != 0  # refuses without --force
    assert _cli("sim-archive", "seal", "--project", str(pdir), "--force").exit_code == 0  # explicit destructive re-seal only
    assert (arch / "SIM_ARCHIVE_MANIFEST.json").is_file()


def test_corrupted_run_results_opens_the_project_with_integrity_tampered(ws: dict[str, Any]) -> None:
    pdir, c, pid = ws["pdir"], ws["client"], ws["pid"]
    (pdir / "run_results.json").write_text('{"verdict": "CERTIFIED_FEA', encoding="utf-8")  # truncated JSON
    r = c.get(f"/api/v1/projects/{pid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["integrity"] == "TAMPERED" and "run_results.json" in body["integrity_error"] and body["results"] is None
    assert body["simulator"]["ready"] is False
    listed = [p for p in c.get("/api/v1/projects").json() if p["project_id"] == pid][0]
    assert listed["integrity"] == "TAMPERED"  # the rail sees it without opening the project
    assert c.post(f"/api/v1/projects/{pid}/simulator/run", json={"function": "probe", "args": {}}).status_code == 422
    assert c.get(f"/api/v1/projects/{pid}/export/bundle").status_code == 409
    assert _cli("audit", "--project", str(pdir)).exit_code == 6


def test_bundle_carries_the_sealed_archive_and_reaudits_offline(ws: dict[str, Any], tmp_path: Path) -> None:
    c, pid = ws["client"], ws["pid"]
    r = c.get(f"/api/v1/projects/{pid}/export/bundle")
    assert r.status_code == 200
    out = tmp_path / "unzipped"
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        names = zf.namelist()
        zf.extractall(out)
    assert "sim_archive/SIM_ARCHIVE_MANIFEST.json" in names and "sim_archive/model_spec.json" in names and "sim_archive/sim_python.zip" in names
    assert not (out / "state.db").exists()  # offline: ledger travels as ledger_snapshot.json
    ok = _cli("audit", "--project", str(out))
    assert ok.exit_code == 0, ok.output
    flip_one_byte(out / "sim_archive" / "sim_python.zip")
    bad = _cli("audit", "--project", str(out))
    assert bad.exit_code == 6 and "ARCHIVE_TAMPERED" in bad.output


def test_rail_listing_is_read_only_and_never_seals(ws: dict[str, Any]) -> None:
    pdir, c, pid = ws["pdir"], ws["client"], ws["pid"]
    shutil.rmtree(pdir / "sim_archive")
    listed = [p for p in c.get("/api/v1/projects").json() if p["project_id"] == pid][0]
    assert listed["simulator"]["ready"] is False and listed["simulator"]["reason"] == "ARCHIVE_MISSING"
    assert not (pdir / "sim_archive").exists()  # GET /projects must not write
    assert c.get(f"/api/v1/projects/{pid}/simulator").json()["ready"] is True  # opening the Workbench seals lazily
    assert (pdir / "sim_archive" / "SIM_ARCHIVE_MANIFEST.json").is_file()


def test_rail_cache_key_sees_wal_and_data_pack_changes(ws: dict[str, Any]) -> None:
    svc = ws["client"].app.state.service if hasattr(ws["client"].app.state, "service") else None
    if svc is None:
        pytest.skip("service not exposed on app.state")
    sim = svc.sim
    sig1 = sim._rail_signature(ws["pdir"])  # noqa: SLF001
    names = [t[0] for t in sig1]
    assert "state.db-wal" in names and "DATA_PACKS.lock" in names


# R-01: the zero-token read paths (`/probe`, `ask`, `/spec`) fail closed on a tampered workspace exactly like the exports
R01_SEALED = [
    "model/bioir.json", "PATHWAY_DOSSIER.md", "run_results.json", "run_manifest.json",
    "sim_archive/SIM_ARCHIVE_MANIFEST.json", "sim_archive/sim_python.zip", "sim_archive/model_spec.json",
]


def test_clean_workspace_probe_ask_and_spec_still_work(ws: dict[str, Any]) -> None:
    c, pid = ws["client"], ws["pid"]
    assert c.post(f"/api/v1/projects/{pid}/probe", json={}).status_code == 200
    r = c.post("/api/v1/intents", json={"mode": "ask", "directive": f"@project:{pid} what are the verified facts?"})
    assert r.status_code == 200 and r.json()["cost_usd"] == 0.0
    assert c.post(f"/api/v1/projects/{pid}/spec").status_code == 200


@pytest.mark.parametrize("name", R01_SEALED)
def test_r01_one_byte_flip_fails_probe_ask_and_spec_closed(ws: dict[str, Any], name: str) -> None:
    c, pid, pdir = ws["client"], ws["pid"], ws["pdir"]
    flip_one_byte(pdir / name)
    probe = c.post(f"/api/v1/projects/{pid}/probe", json={})
    assert probe.status_code == 409, (name, probe.status_code, probe.text)
    assert probe.json()["error"] == "AUDIT_FAILED" and "v_prod_max" not in probe.text  # never a computed FBA answer
    ask = c.post("/api/v1/intents", json={"mode": "ask", "directive": f"@project:{pid} cost"})
    assert ask.status_code == 409 and ask.json()["error"] == "AUDIT_FAILED", (name, ask.text)
    assert c.post(f"/api/v1/projects/{pid}/spec").status_code == 409, name
    assert c.get(f"/api/v1/projects/{pid}/export/sbml").status_code == 409


def test_r01_edited_but_well_formed_model_is_caught_by_the_bioir_seal(ws: dict[str, Any]) -> None:
    """A syntactically and schema valid edit (an INIT_LOCK obligation value) must not be probed: `_bioir` recomputes the 0x01 seal itself."""
    c, pid, pdir = ws["client"], ws["pid"], ws["pdir"]
    bp = pdir / "model" / "bioir.json"
    doc = json.loads(bp.read_text(encoding="utf-8"))
    ob = next(o for o in doc["body"]["obligations"] if o["key"] == "uptake_max")
    ob["value"] = "11.0"
    bp.write_text(json.dumps(doc), encoding="utf-8")
    r = c.post(f"/api/v1/projects/{pid}/probe", json={})
    assert r.status_code == 409 and r.json()["error"] == "AUDIT_FAILED" and "v_prod_max" not in r.text, r.text
    assert "BioIR seal" in r.json()["detail"]


def test_r01_incomplete_workspace_with_no_sealed_files_still_answers_ask(ws: dict[str, Any]) -> None:
    """A draft project (no sealed artifacts yet) is not 'tampered': ask keeps answering from what exists."""
    c = ws["client"]
    d = c.post("/api/v1/projects", json={"name": "d", "chassis_profile": "ecoli_iML1515", "directive": "anaerobic glucose to ethanol"}).json()
    r = c.post("/api/v1/intents", json={"mode": "ask", "directive": f"@project:{d['project_id']} status"})
    assert r.status_code == 200, r.text
