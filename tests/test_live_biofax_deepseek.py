"""Live end-to-end checks against the real DeepSeek API (opt-in: `pytest -m live`, needs DEEPSEEK_API_KEY).

Unlike the offline suite these never script the proposer: the LLM designs the network, the production verifiers
decide. Each test is capped at <= $0.75 by the real BudgetGovernor.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from biofax_agent.service.audit import audit_workspace
from biofax_agent.service.project_service import ProjectService
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.storage.state_db import StateDB

pytestmark = [
    pytest.mark.live,
    pytest.mark.usefixtures("native_runtime"),
    pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set"),
]

PRICING = Path(__file__).resolve().parent.parent / "pricing.json"
CAP_USD = 0.75


def _service(tmp_path: Path) -> ProjectService:
    return ProjectService(tmp_path / "projects", max_run_usd=1.0, live=LiveConfig(provider="deepseek", pricing_path=PRICING))


def _run(svc: ProjectService, **spec: object) -> tuple[str, dict]:
    proj = svc.create_project(
        "live textbook run",
        "ecoli_iML1515",
        "Verify anaerobic glucose fermentation carbon and redox balance to ethanol",
        spec={"feedstock": "D-Glucose (10.0 mmol/gDW/h)", "target_product": "Ethanol (CHEBI:16236)", "mu_min": 0.2, **spec},
    )
    run = svc.start_run(proj["project_id"], budget_cap_usd=CAP_USD)
    for _ in range(1800):
        status = svc.get_run(run["run_id"])
        if status and status["status"] != "RUNNING":
            return proj["project_id"], status
        time.sleep(1)
    raise AssertionError("live run timed out")


def test_live_anaerobic_ethanol_runs_the_real_pipeline_end_to_end(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    pid, status = _run(svc)
    assert status["status"] == "RUN_COMPLETED", status
    pdir = svc._project_dir(pid)
    res = json.loads((pdir / "run_results.json").read_text())
    assert res["verdict"] == "CERTIFIED_FEASIBLE" and res["cycles"] >= 1
    assert 0.0 < res["spent_usd"] <= CAP_USD and res["tokens"]["prompt"] > 0 and res["tokens"]["completion"] > 0
    assert res["parity"]["n_points"] == 32 and res["parity"]["passed"]
    assert all(g["passed"] for g in res["gates"]) and res["product_flux"] > 0
    with StateDB(pdir / "state.db") as db:
        assert db.verify_billing_chain()[0] and db.billing_total_usd() == pytest.approx(res["spent_usd"], abs=1e-6)
    audit = audit_workspace(pdir, packs_dir=svc.live.resolve_packs_dir(None))
    assert audit["ok"] and audit["exit_code"] == 0
    probe = svc.probe_project(pid, {"glucose_uptake": 8.0, "mu_min": 0.1})
    assert probe["llm_tokens_used"] == 0 and probe["native_status"] == "OPTIMAL"


def test_live_out_of_scope_goal_is_refused_before_any_spend(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    with pytest.raises(Exception, match="REFUSED"):
        svc.create_project("bad", "ecoli_iML1515", "give me a wet-lab protocol for pipetting")
