"""Comprehensive offline tests for Layer 5 FastAPI server, SSE v2.0, exports, and zero-token probe."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from biofax_agent.service.probe_service import run_zero_token_probe
from biofax_agent.service.sse_v2 import SSEEventBroker
from biofax_agent.web.app import create_app


def _client(tmp_path: Path) -> TestClient:
    app = create_app(projects_dir=tmp_path / "projects", max_run_usd=5.0)
    return TestClient(app)


def test_capabilities_packs_and_zero_legacy_strings(tmp_path: Path) -> None:
    client = _client(tmp_path)
    caps = client.get("/api/v1/capabilities")
    assert caps.status_code == 200
    body = caps.json()
    assert len(body["chassis_profiles"]) == 6
    assert set(body["chassis_profiles"]) == {
        "ecoli_iML1515",
        "yeast_Yeast9",
        "bsub_iYO844",
        "cglu_iCW773",
        "pput_iJN1463",
        "cell_free_ecoli",
    }

    packs = client.get("/api/v1/packs")
    assert packs.status_code == 200
    assert "packs" in packs.json()
    assert len(packs.json()["packs"]) >= 6

    for rel in ("index.html", "app.js", "styles.css"):
        text = (Path(__file__).resolve().parent.parent / "biofax_agent" / "static" / rel).read_text(encoding="utf-8")
        low = text.lower()
        assert "artifax" not in low
        assert re.search(r"\bshbt\b", low) is None
        assert "physics" not in low


def test_preflight_refusals_and_plan_transitions(tmp_path: Path) -> None:
    client = _client(tmp_path)

    # REFUSED_UNSUITABLE (non-modeling wet-lab protocol)
    r_unsuit = client.post(
        "/api/v1/plan",
        json={"chassis_profile": "ecoli_iML1515", "directive": "give me a wet-lab protocol for pipetting"},
    )
    assert r_unsuit.status_code == 422
    assert r_unsuit.json()["error"] == "REFUSED_UNSUITABLE"

    # REFUSED_IMPOSSIBLE (carbon flux exceeds feedstock ceiling)
    r_imp = client.post(
        "/api/v1/plan",
        json={
            "chassis_profile": "ecoli_iML1515",
            "directive": "high-yield ethanol",
            "feedstock_carbons": 6,
            "target_carbons": 2,
            "max_feedstock_uptake": 10.0,
            "target_product_flux": 50.0,
        },
    )
    assert r_imp.status_code == 422
    assert r_imp.json()["error"] == "REFUSED_IMPOSSIBLE"

    # Plan -> Auto-fill & Run -> Approve Assumptions & Run
    plan = client.post(
        "/api/v1/plan",
        json={
            "chassis_profile": "ecoli_iML1515",
            "directive": "anaerobic glucose to ethanol pathway",
            "budget_cap_usd": 2.5,
        },
    )
    assert plan.status_code == 200
    assert plan.json()["requires_assumption_approval"] is True
    assert len(plan.json()["assumptions_ledger"]) >= 2

    proj = client.post(
        "/api/v1/projects",
        json={"name": "Ethanol Test", "chassis_profile": "ecoli_iML1515", "directive": "anaerobic glucose to ethanol"},
    ).json()
    pid = proj["project_id"]

    # Unapproved assumptions rejected
    r_no = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 2.0, "assumptions_approved": False})
    assert r_no.status_code == 400

    # Budget ceiling exceeded rejected
    r_over = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 99.0, "assumptions_approved": True})
    assert r_over.status_code == 400

    # Approved run succeeds
    run = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 2.0, "assumptions_approved": True})
    assert run.status_code == 200
    run_data = run.json()
    assert run_data["verdict"] == "CERTIFIED_FEASIBLE"


def test_sse_v2_replay_and_exactly_once_terminal(tmp_path: Path) -> None:
    broker = SSEEventBroker()
    e1 = broker.publish("run_x", "run_started", {"step": 1})
    e2 = broker.publish("run_x", "progress", {"step": 2})
    e3 = broker.publish("run_x", "run_completed", {"status": "CERTIFIED_FEASIBLE"}, terminal=True)
    e4 = broker.publish("run_x", "run_completed", {"status": "DUPLICATE"}, terminal=True)
    assert e1 is not None and e1.event_id == 1
    assert e2 is not None and e2.event_id == 2
    assert e3 is not None and e3.event_id == 3
    assert e4 is None  # exactly-once terminal event emission

    replayed = broker.replay_since("run_x", last_event_id=1)
    assert [e.event_id for e in replayed] == [2, 3]

    # Live HTTP SSE endpoint with Last-Event-ID replay and required headers
    client = _client(tmp_path)
    proj = client.post(
        "/api/v1/projects",
        json={"name": "SSE Proj", "chassis_profile": "yeast_Yeast9", "directive": "ethanol"},
    ).json()
    run = client.post(
        "/api/v1/runs",
        json={"project_id": proj["project_id"], "budget_cap_usd": 2.0, "assumptions_approved": True},
    ).json()
    resp = client.get(f"/api/v1/runs/{run['run_id']}/events", headers={"Last-Event-ID": "1"})
    assert resp.status_code == 200
    assert resp.headers.get("x-accel-buffering") == "no"
    assert "no-cache" in resp.headers.get("cache-control", "")
    assert "id: 2" in resp.text
    assert "event: run_completed" in resp.text


def test_probe_parity_audit_exports_and_trash_undo(tmp_path: Path) -> None:
    client = _client(tmp_path)
    proj = client.post(
        "/api/v1/projects",
        json={"name": "Export Proj", "chassis_profile": "ecoli_iML1515", "directive": "ethanol"},
    ).json()
    pid = proj["project_id"]
    client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 2.0, "assumptions_approved": True})

    # Zero-token probe parity with Python oracle
    probe_api = client.post(
        f"/api/v1/projects/{pid}/probe",
        json={"glucose_uptake": 10.0, "mu_min": 0.2},
    ).json()
    probe_oracle = run_zero_token_probe(glucose_uptake=10.0, mu_min=0.2)
    assert probe_api == probe_oracle
    assert probe_api["llm_tokens_used"] == 0

    # Live audit
    audit = client.get(f"/api/v1/projects/{pid}/audit").json()
    assert audit["ok"] is True

    # Metabolic spec generation (explicitly unsealed)
    spec = client.post(f"/api/v1/projects/{pid}/spec").json()
    assert spec["sealed"] is False
    assert "UNSEALED" in spec["content"]

    # SBML L3 export well-formed XML
    sbml_resp = client.get(f"/api/v1/projects/{pid}/export/sbml")
    assert sbml_resp.status_code == 200
    root = ET.fromstring(sbml_resp.content)
    assert root.tag.endswith("sbml")
    assert root.attrib["level"] == "3"

    # Standalone simulator export
    for lang in ("python", "rust", "cpp20"):
        sim = client.get(f"/api/v1/projects/{pid}/export/sim?lang={lang}")
        assert sim.status_code == 200
        assert len(sim.content) > 50

    # Sanitized bundle.zip export (0 host paths or secrets)
    bundle_resp = client.get(f"/api/v1/projects/{pid}/export/bundle")
    assert bundle_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(bundle_resp.content), "r") as zf:
        names = zf.namelist()
        assert "PATHWAY_DOSSIER.md" in names
        for name in names:
            content = zf.read(name).decode("utf-8", errors="ignore")
            assert "/home/" not in content
            assert "/Users/" not in content
            assert "sk-" not in content

    # Trash / Undo
    client.post(f"/api/v1/projects/{pid}/trash")
    assert all(p["project_id"] != pid for p in client.get("/api/v1/projects").json())
    client.post(f"/api/v1/projects/{pid}/undo-trash")
    assert any(p["project_id"] == pid for p in client.get("/api/v1/projects").json())


def test_step_log_sse_replay_and_project_hydration(tmp_path: Path) -> None:
    app = create_app(projects_dir=tmp_path / "projects")
    client = TestClient(app)

    proj = client.post(
        "/api/v1/projects",
        json={"name": "Live Telemetry Route", "chassis_profile": "ecoli_iML1515", "directive": "Ethanol"},
    ).json()
    pid = proj["project_id"]
    run = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 2.0, "assumptions_approved": True}).json()
    run_id = run["run_id"]

    # Hydrated recent_logs on project detail endpoint
    detail = client.get(f"/api/v1/projects/{pid}").json()
    logs = detail.get("recent_logs", [])
    assert len(logs) == 7
    assert [entry["stage"] for entry in logs] == [
        "Understand", "Diagnose", "Propose", "Verify", "Integrate", "Simulate", "Evaluate",
    ]
    event_ids = [entry["event_id"] for entry in logs]
    assert event_ids == sorted(event_ids) and len(set(event_ids)) == 7

    # SSE Last-Event-ID replay omits already-seen events (zero duplicates)
    midpoint_id = event_ids[3]
    with client.stream("GET", f"/api/v1/runs/{run_id}/events", headers={"Last-Event-ID": str(midpoint_id)}) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    replayed_ids = [int(line.split(":", 1)[1].strip()) for line in body.splitlines() if line.startswith("id:")]
    assert replayed_ids and all(eid > midpoint_id for eid in replayed_ids)
    assert len(replayed_ids) == len(set(replayed_ids))

