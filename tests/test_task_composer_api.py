"""Task-composer contract: Plan with Flash only advises, every inferred value is disclosed, and approval is bound to the exact plan.

Covers the server half of the "no silent assumption bypass" guarantee (HTTP 400 / 409 / AWAITING_ASSUMPTIONS) for metabolic and hybrid runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_live_run_pipeline import SPEC, Harness

pytestmark = pytest.mark.usefixtures("native_runtime")

PLAN_REQ: dict[str, Any] = {
    "chassis_profile": "ecoli_iML1515",
    "directive": "Verify anaerobic glucose fermentation carbon and redox balance to ethanol",
    "aeration_regime": "anaerobic_batch",
    "feedstock": "D-Glucose (10 mmol/gDW/h)",
    "target_product": "Ethanol (CHEBI:16236)",
    "mu_min": 0.2,
    "prod_min": 1.0,
}
PLANNER = {"feedstock": "glc__D_c", "target_product": "etoh_c", "aeration_regime": "anaerobic_batch",
           "feedstock_uptake_max": 10, "mu_min": 0.2, "min_product_flux": 1.0, "notes": "ok"}


def _harness(tmp_path: Path, **planner: Any) -> Harness:
    return Harness(tmp_path, [MIXED_ACID_NETWORK], fast_payload={**PLANNER, **planner})


def _spec(**over: Any) -> dict[str, Any]:
    base = {"name": "t", "chassis_profile": PLAN_REQ["chassis_profile"], "directive": PLAN_REQ["directive"], "aeration_regime": "anaerobic_batch",
            "feedstock": "D-Glucose (10 mmol/gDW/h)", "target_product": "Ethanol (CHEBI:16236)", "mu_min": 0.2, "prod_min": 1.0}
    base.update(over)
    return base


def _ledger(plan: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {a["key"]: a for a in plan["assumptions_ledger"]}


# --------------------------------------------------------------------------------------------- /plan never launches
def test_plan_never_starts_a_run_and_persists_a_ledger_with_a_digest(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    plan = h.client.post("/api/v1/plan", json=PLAN_REQ).json()
    assert plan["status"] == "PLAN_READY" and plan["plan_started_run"] is False and plan["requires_assumption_approval"] is True
    assert len(plan["assumptions_digest"]) == 64
    assert h.client.get("/api/v1/projects").json() == []  # no project, hence no run, was created by planning
    assert not list((h.projects).glob("proj_*"))
    assert len(h.providers) == 1 and len(h.providers[0].calls) == 0  # only the metered Flash call; no CEGIS proposal call was made


def test_every_planner_inferred_value_is_disclosed_in_the_ledger_with_provenance(tmp_path: Path) -> None:
    # the planner changes every optional value; the goal text states none of them, so the user's numbers must survive
    h = _harness(tmp_path, feedstock_uptake_max=25, mu_min=0.45, min_product_flux=4.0, aeration_regime="aerobic_batch")
    plan = h.client.post("/api/v1/plan", json=PLAN_REQ).json()
    f = plan["fields"]
    assert f["feedstock_uptake_max"] == 10 and f["physiological_constraints"]["mu_min"] == 0.2
    assert f["physiological_constraints"]["min_product_flux"] == 1.0 and f["aeration_regime"] == "anaerobic_batch"
    assert len(plan["kept_user_values"]) == 3  # silently replacing a typed number is impossible: it is kept and reported
    led = _ledger(plan)
    for key in ("feedstock_species", "target_product_species", "aeration_regime", "feedstock_uptake_max_mmol_gdw_h", "mu_min_per_h",
                "min_product_flux_mmol_gdw_h", "ngam_atp_mmol_gdw_h", "gam_atp_mmol_gdw", "pinned_cofactor_ratios", "delta_g0_prime_kj_mol"):
        assert key in led and led[key]["rationale"], key
    assert all(p["origin"] == "USER" for p in plan["field_provenance"].values())


def test_numbers_the_goal_text_states_are_accepted_but_labelled_llm_suggested(tmp_path: Path) -> None:
    h = _harness(tmp_path, feedstock_uptake_max=25, mu_min=0.45, aeration_regime="microaerobic")
    req = {**PLAN_REQ, "directive": "Verify a microaerobic ethanol route with uptake 25 and growth of at least 0.45"}
    plan = h.client.post("/api/v1/plan", json=req).json()
    f = plan["fields"]
    assert f["feedstock_uptake_max"] == 25 and f["physiological_constraints"]["mu_min"] == 0.45 and f["aeration_regime"] == "microaerobic"
    led = _ledger(plan)
    for key in ("feedstock_uptake_max_mmol_gdw_h", "mu_min_per_h", "aeration_regime"):
        assert led[key]["source_tier"] == "LLM_INFERRED", key
    assert plan["field_provenance"]["mu_min"]["origin"] == "LLM_SUGGESTED"
    assert plan["field_provenance"]["prod_min"]["origin"] == "USER"


def test_planner_hybrid_overrides_are_listed_as_assumptions(tmp_path: Path) -> None:
    h = _harness(tmp_path, hybrid_overrides={"A_jacket_max_m2": 0.5})
    req = {**PLAN_REQ, "hybrid_mode": True, "hybrid_domain": "BIOREACTOR_TRANSPORT", "directive": PLAN_REQ["directive"] + " then size a jacket of 0.5 m2"}
    plan = h.client.post("/api/v1/plan", json=req).json()
    led = _ledger(plan)
    assert led["hybrid_override[A_jacket_max_m2]"]["source_tier"] == "LLM_INFERRED" and led["hybrid_override[A_jacket_max_m2]"]["group"] == "ENGINEERING_PRIOR"
    assert any(a.get("group") == "ENGINEERING_PRIOR" for a in plan["assumptions_ledger"]) and "hybrid_contract_seal" in led


# --------------------------------------------------------------------------------------------- approval binding (400 / 409)
def test_a_run_of_a_planned_project_needs_the_digest_and_a_matching_one(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    digest = h.client.post("/api/v1/plan", json=PLAN_REQ).json()["assumptions_digest"]
    pid = h.client.post("/api/v1/projects", json={**_spec(), "assumptions_digest": digest}).json()["project_id"]
    body = {"project_id": pid, "budget_cap_usd": 0.5}
    assert h.client.post("/api/v1/runs", json=body).status_code == 400  # digest omitted although this project was planned
    wrong = h.client.post("/api/v1/runs", json={**body, "assumptions_digest": "0" * 64})
    assert wrong.status_code == 409 and wrong.json()["error"] == "ASSUMPTIONS_DIGEST_MISMATCH"
    assert h.client.post("/api/v1/runs", json={**body, "assumptions_digest": digest}).status_code == 200


@pytest.mark.parametrize(
    "over, diverged",
    [
        ({"mu_min": 0.3}, "mu_min"),
        ({"feedstock": "D-Glucose (12 mmol/gDW/h)"}, "feedstock_uptake_max"),
        ({"prod_min": 2.0}, "prod_min"),
        ({"aeration_regime": "aerobic_batch"}, "aeration_regime"),
        ({"feedstock": "Acetate (10 mmol/gDW/h)"}, "feedstock"),
        ({"target_product": "Acetate (CHEBI:30089)"}, "target_product"),
        ({"directive": PLAN_REQ["directive"] + " and also tighten everything"}, "directive"),
        ({"chassis_profile": "cell_free_ecoli", "mu_min": 0.0}, "chassis_profile"),
    ],
)
def test_parameters_that_diverge_from_the_reviewed_plan_are_refused_409(tmp_path: Path, over: dict[str, Any], diverged: str) -> None:
    h = _harness(tmp_path)
    digest = h.client.post("/api/v1/plan", json=PLAN_REQ).json()["assumptions_digest"]
    r = h.client.post("/api/v1/projects", json={**_spec(**over), "assumptions_digest": digest})
    assert r.status_code == 409 and r.json()["error"] == "ASSUMPTIONS_DIGEST_MISMATCH", r.text
    assert diverged in r.json()["detail"]
    assert not list(h.projects.glob("proj_*"))  # nothing was created for an unapproved parameter set
    ok = h.client.post("/api/v1/projects", json={**_spec(), "assumptions_digest": digest})
    assert ok.status_code == 200  # the exact reviewed values are accepted


def test_a_digest_is_bound_to_the_planned_hybrid_contract(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    hy = {"hybrid_mode": True, "hybrid_domain": "BIOREACTOR_TRANSPORT"}
    digest = h.client.post("/api/v1/plan", json={**PLAN_REQ, **hy}).json()["assumptions_digest"]
    assert h.client.post("/api/v1/projects", json={**_spec(), "assumptions_digest": digest}).status_code == 409  # hybrid plan, pure request
    assert h.client.post("/api/v1/projects", json={**_spec(), **hy, "hybrid_overrides": {"A_jacket_max_m2": 0.5}, "assumptions_digest": digest}).status_code == 409
    assert h.client.post("/api/v1/projects", json={**_spec(), **hy, "assumptions_digest": digest}).status_code == 200


def test_a_digest_issued_for_one_plan_cannot_approve_a_different_directive(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    a = h.client.post("/api/v1/plan", json=PLAN_REQ).json()["assumptions_digest"]
    b = h.client.post("/api/v1/plan", json={**PLAN_REQ, "directive": PLAN_REQ["directive"] + " (variant)"}).json()["assumptions_digest"]
    assert a != b  # same ledger, different goal text: the digest binds the directive too


# --------------------------------------------------------------------------------------------- direct runs and mid-run pauses
def test_direct_run_sends_no_digest_and_still_pauses_for_llm_inferred_priors(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    pid = h.client.post("/api/v1/projects", json=_spec()).json()["project_id"]
    run = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.75}).json()
    st = h.wait(run["run_id"])
    assert st["status"] == "AWAITING_ASSUMPTIONS" and st["result"]["assumptions"]  # the in-run gate replaces the plan-time review
    assert h.client.post(f"/api/v1/runs/{run['run_id']}/approve", json={"assumptions_digest": "1" * 64}).status_code == 409
    assert h.client.post(f"/api/v1/runs/{run['run_id']}/approve", json={"assumptions_digest": st["result"]["digest"]}).status_code == 200


# --------------------------------------------------------------------------------------------- numeric / boundary inputs
@pytest.mark.parametrize("feedstock", ["D-Glucose (-5 mmol/gDW/h)", "D-Glucose (0 mmol/gDW/h)", "D-Glucose (1e6 mmol/gDW/h)"])
def test_out_of_range_uptake_is_refused_never_replaced_by_the_default(tmp_path: Path, feedstock: str) -> None:
    h = _harness(tmp_path)
    assert h.client.post("/api/v1/projects", json=_spec(feedstock=feedstock)).status_code == 400
    assert h.client.post("/api/v1/plan", json={**PLAN_REQ, "feedstock": feedstock}).status_code == 400
    assert h.providers == []  # refused before any provider call: $0.00


@pytest.mark.parametrize("over", [{"mu_min": -0.1}, {"mu_min": 11}, {"prod_min": -1}, {"aeration_regime": "vacuum"}, {"mu_min": "abc"}])
def test_negative_or_invalid_numbers_and_regimes_are_refused(tmp_path: Path, over: dict[str, Any]) -> None:
    h = _harness(tmp_path)
    assert h.client.post("/api/v1/projects", json=_spec(**over)).status_code == 400
    assert h.client.post("/api/v1/plan", json={**PLAN_REQ, **over}).status_code == 400
    assert h.providers == []


@pytest.mark.parametrize("directive, ok", [("", False), ("x", True), ("y" * 8000, True), ("y" * 8001, False), ("bad\x00char", False), ("bad\x07char", False)])
def test_directive_boundaries_match_the_client_validation(tmp_path: Path, directive: str, ok: bool) -> None:
    h = _harness(tmp_path)
    r = h.client.post("/api/v1/projects", json=_spec(directive=directive))
    if not ok:
        assert r.status_code == 400
    else:  # a 1-char or 8000-char directive passes validation; the scope preflight may still refuse it as unsuitable (never a 500)
        assert r.status_code in (200, 422), r.text


def test_capabilities_publish_the_composer_defaults_and_limits(tmp_path: Path) -> None:
    caps = _harness(tmp_path).client.get("/api/v1/capabilities").json()
    comp = caps["composer"]
    assert comp["aeration_regimes"] == ["anaerobic_batch", "aerobic_batch", "microaerobic"]
    assert comp["limits"]["directive_max_chars"] == 8000 and comp["defaults"]["prod_min"] == 1.0
    cap = caps["chassis_capabilities"]
    assert cap["ecoli_iML1515"]["has_growth_model"] is True and cap["ecoli_iML1515"]["default_mu_min"] == 0.2
    assert cap["cell_free_ecoli"]["has_growth_model"] is False and cap["cell_free_ecoli"]["default_mu_min"] == 0.0


def test_growth_free_chassis_refuses_a_growth_floor_and_accepts_zero(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    bad = h.client.post("/api/v1/projects", json=_spec(chassis_profile="cell_free_ecoli", mu_min=0.2))
    assert bad.status_code == 422 and bad.json()["error"] == "GROWTH_MODEL_UNAVAILABLE"
    assert h.client.post("/api/v1/projects", json=_spec(chassis_profile="cell_free_ecoli", mu_min=0.0)).status_code == 200


# --------------------------------------------------------------------------------------------- @project:<id> intents
def test_invalid_and_ambiguous_project_tags_are_refused_cleanly(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    r = h.client.post("/api/v1/intents", json={"mode": "ask", "directive": "@project:proj_nope what happened?"})
    assert r.status_code == 404 and r.json()["error"] == "NOT_FOUND"
    pid = h.client.post("/api/v1/projects", json=SPEC).json()["project_id"]
    two = h.client.post("/api/v1/intents", json={"mode": "ask", "directive": f"@project:{pid} @project:proj_other why"})
    assert two.status_code == 400
    ask = h.client.post("/api/v1/intents", json={"mode": "ask", "directive": f"@project:{pid} what is the status?"})
    assert ask.status_code == 200 and ask.json()["mode"] == "ask" and ask.json().get("cost_usd", 0.0) == 0.0
    assert h.providers == []  # Ask is read-only and zero-token
