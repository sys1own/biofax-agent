"""Comprehensive offline tests for Layer 5 FastAPI server, SSE v2.0, exports, and zero-token probe."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from biofax_agent.service.sse_v2 import SSEEventBroker
from biofax_agent.web.app import create_app


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(projects_dir=tmp_path / "projects", max_run_usd=5.0))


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
