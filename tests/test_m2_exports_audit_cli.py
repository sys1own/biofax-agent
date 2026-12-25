"""Milestone-2 regression tests: valid SBML, self-verifying bundles, pre-export audit gate, CLI hygiene, chassis readiness."""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from biofax_agent.cli import main as cli_main
from biofax_agent.service.audit import audit_workspace
from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_live_run_pipeline import SPEC, Harness

pytestmark = pytest.mark.usefixtures("native_runtime")


@pytest.fixture()
def certified(tmp_path: Path) -> tuple[Harness, str]:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    assert h.client.get(f"/api/v1/projects/{pid}").json()["status"] == "CERTIFIED_FEASIBLE"
    return h, pid


def test_sbml_is_libsbml_consistent_strict_fbc_with_reversible_ids_and_seal(certified: tuple[Harness, str]) -> None:
    libsbml = pytest.importorskip("libsbml")
    h, pid = certified
    xml = h.client.get(f"/api/v1/projects/{pid}/export/sbml").content
    doc = libsbml.readSBMLFromString(xml.decode("utf-8"))
    assert doc.getNumErrors() == 0
    assert doc.checkConsistency() == 0
    model = doc.getModel()
    assert model.getPlugin("fbc").getStrict() is True
    text = xml.decode("utf-8")
    assert "distrib" not in text
    ids = {model.getSpecies(i).getId() for i in range(model.getNumSpecies())}
    assert {"M_13dpg_c", "M_3pg_c", "M_2pg_c"} <= ids  # digit-leading symbols get a legal, reversible SId
    assert all(re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", i) for i in ids)
    assert 'bioirSeal tag="0x01"' in text or "bioirSeal" in text
    bioir = json.loads((h.pdir(pid) / "model" / "bioir.json").read_text())
    assert bioir["bioir_seal"] in text
    assert "identifiers.org/bigg.metabolite/13dpg" in text


def test_bundle_unzips_and_audits_clean_offline_with_no_leaks(certified: tuple[Harness, str], tmp_path: Path) -> None:
    h, pid = certified
    raw = h.client.get(f"/api/v1/projects/{pid}/export/bundle").content
    out = tmp_path / "unzipped"
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        names = set(zf.namelist())
        zf.extractall(out)
    assert {"PATHWAY_DOSSIER.md", "run_manifest.json", "run_results.json", "ledger_snapshot.json", "model/bioir.json"} <= names
    assert "state.db" not in names
    res = CliRunner().invoke(cli_main, ["audit", "--project", str(out)])
    assert res.exit_code == 0, res.output
    assert "AUDIT OK" in res.output
    for f in out.rglob("*"):
        if f.is_file():
            blob = f.read_text(encoding="utf-8", errors="replace")
            assert not re.search(r"/tmp/|/home/|/content/|/root/|sk-[A-Za-z0-9]{10,}|DEEPSEEK_API_KEY", blob), f.name
    # byte-flip in the unzipped bundle's sealed results is detected
    rp = out / "run_results.json"
    rp.write_bytes(rp.read_bytes().replace(b'"verdict"', b'"verdicT"', 1))
    bad = CliRunner().invoke(cli_main, ["audit", "--project", str(out)])
    assert bad.exit_code == 6 and "TAMPER" in bad.output


def test_tampered_workspace_blocks_every_export_with_http_409(certified: tuple[Harness, str]) -> None:
    h, pid = certified
    d = h.pdir(pid) / "PATHWAY_DOSSIER.md"
    d.write_bytes(d.read_bytes().replace(b"Verdict", b"Verdixt", 1))
    for path in ("export/sbml", "export/bundle", "export/sim?lang=python"):
        r = h.client.get(f"/api/v1/projects/{pid}/{path}")
        assert r.status_code == 409, (path, r.status_code, r.text)
        assert r.json()["error"] == "AUDIT_FAILED"


def test_tampered_run_results_fails_audit_and_blocks_export(certified: tuple[Harness, str]) -> None:
    h, pid = certified
    assert audit_workspace(h.pdir(pid))["ok"]
    rp = h.pdir(pid) / "run_results.json"
    rp.write_text(rp.read_text().replace('"cycles"', '"cyclez"', 1))
    res = audit_workspace(h.pdir(pid))
    assert not res["ok"] and res["results_seal_ok"] is False and res["kind"] == "tamper"
    assert h.client.get(f"/api/v1/projects/{pid}/export/sbml").status_code == 409


def test_audit_distinguishes_missing_files_from_tamper_and_state_db_truncation(certified: tuple[Harness, str]) -> None:
    h, pid = certified
    miss = audit_workspace(h.pdir(pid) / "does_not_exist")
    assert miss["kind"] == "missing" and miss["exit_code"] == 1 and "NOTHING TO AUDIT" in miss["detail"]  # absent is not tamper (R-10)
    import sqlite3

    con = sqlite3.connect(h.pdir(pid) / "state.db")
    con.execute("DELETE FROM billing_chain WHERE seq = (SELECT MAX(seq) FROM billing_chain)")
    con.commit()
    con.close()
    res = audit_workspace(h.pdir(pid))
    assert not res["ok"] and res["kind"] == "tamper" and res["billing_head_ok"] is False


def test_cli_hygiene_unknown_chassis_missing_workspace_and_audit_alias(tmp_path: Path) -> None:
    r = CliRunner().invoke(cli_main, ["simulate", "--chassis-profile", "nope"])
    assert r.exit_code == 1 and "UNKNOWN CHASSIS" in r.output and "Traceback" not in r.output
    assert not isinstance(r.exception, KeyError)
    ghost = tmp_path / "ghost"
    for cmd in ("status", "resume"):
        r = CliRunner().invoke(cli_main, [cmd, "--workspace", str(ghost)])
        assert r.exit_code != 0 and "NO WORKSPACE" in r.output
        assert not ghost.exists()  # nothing was created
    r = CliRunner().invoke(cli_main, ["audit", "--project", str(ghost)])
    assert r.exit_code == 1 and "NOTHING TO AUDIT" in r.output and not ghost.exists()  # R-10: exit 6 is reserved for tamper / a removed sealed member


# ------------------------------------------------------------------------------- chassis readiness
def test_capabilities_expose_per_chassis_growth_and_scope(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    caps = h.client.get("/api/v1/capabilities").json()["chassis_capabilities"]
    assert set(caps) == set(h.client.get("/api/v1/capabilities").json()["chassis_profiles"])
    assert caps["ecoli_iML1515"]["has_growth_model"] is True and caps["ecoli_iML1515"]["default_mu_min"] == 0.2
    for name in ("bsub_iYO844", "cglu_iCW773", "pput_iJN1463", "cell_free_ecoli", "yeast_Yeast9"):
        assert caps[name]["has_growth_model"] is False and caps[name]["default_mu_min"] == 0.0
        assert caps[name]["certification_scope"] == "PATHWAY_ONLY_CHASSIS_UNCHECKED" and caps[name]["gem_coupled"] is False


@pytest.mark.parametrize("chassis", ["bsub_iYO844", "cglu_iCW773", "pput_iJN1463", "cell_free_ecoli", "yeast_Yeast9"])
def test_chassis_without_growth_model_never_200_then_fail(tmp_path: Path, chassis: str) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    bad = h.client.post("/api/v1/projects", json={**SPEC, "chassis_profile": chassis, "mu_min": 0.2})
    assert bad.status_code == 422 and bad.json()["error"] == "GROWTH_MODEL_UNAVAILABLE"
    assert list(h.projects.glob("proj_*")) == []
    spec = {k: v for k, v in SPEC.items() if k != "mu_min"}
    ok = h.client.post("/api/v1/projects", json={**spec, "chassis_profile": chassis})  # capability-appropriate default mu_min
    assert ok.status_code == 200 and ok.json()["mu_min"] == 0.0
    pid = ok.json()["project_id"]
    run = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert run.status_code == 200, run.text
    final = h.wait(run.json()["run_id"])
    if final["status"] == "AWAITING_ASSUMPTIONS":
        final = h.wait(h.approve(run.json()["run_id"], final))
    assert final["status"] in {"RUN_COMPLETED", "CERTIFIED_FEASIBLE", "INCONCLUSIVE_UNVERIFIED"}, final


def test_certified_results_and_dossier_carry_pathway_only_scope(certified: tuple[Harness, str]) -> None:
    h, pid = certified
    res = json.loads((h.pdir(pid) / "run_results.json").read_text())
    assert res["certification_scope"] == "PATHWAY_ONLY_CHASSIS_UNCHECKED"
    assert "PATHWAY_ONLY_CHASSIS_UNCHECKED" in (h.pdir(pid) / "PATHWAY_DOSSIER.md").read_text()
