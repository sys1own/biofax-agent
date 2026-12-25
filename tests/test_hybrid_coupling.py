"""Optional hybrid coupled-modeling suite (H1-H8): real frozen core, real Rust runtime, real Z3, real SQLite.

Only the LLM provider is scripted (ScriptedProvider); nothing in the verification path is mocked.
"""

from __future__ import annotations

import ast
import copy
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from biofax_agent.cli import main as cli_main
from biofax_agent.composition.hybrid_wiring import (
    HYBRID_SI_UNIT_REGISTRY,
    AstEvalError,
    ast_validate,
    build_hybrid_contract,
    domain_template,
    eval_ast_safe,
    verify_port_bridge_q7,
    wire_hybrid_system,
)
from biofax_agent.schemas.errors import HybridUnitMismatchError
from biofax_agent.schemas.hybrid import ALLOWLISTED_HYBRID_DOMAINS, HybridDomain
from biofax_agent.sim.hybrid_runtime import (
    build_inputs,
    extract_joint_pareto,
    port_inputs,
    run_hybrid_32pt_parity,
    solve_hybrid_batch_rust,
    solve_hybrid_point_python,
)
from biofax_agent.sim.polyglot_emitters import runtime_source_names
from biofax_agent.storage.sealing import SealTag
from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_live_run_pipeline import SPEC, Harness

DOMAINS = [d.value for d in ALLOWLISTED_HYBRID_DOMAINS]
REPO = Path(__file__).resolve().parent.parent


def _hybrid_project(h: Harness, domain: str, **over: Any) -> str:
    return h.project(hybrid_mode=True, hybrid_domain=domain, **over)


def _run_certified(h: Harness, pid: str) -> dict[str, Any]:
    h.run(pid)  # approves the in-run ENGINEERING_PRIOR / METABOLIC_PRIOR pause with the server digest
    return h.client.get(f"/api/v1/projects/{pid}").json()


# --------------------------------------------------------------------------------------------- H1 tags & scope
def test_h1_blake3_tags_0x40_to_0x45_are_allocated_without_collision() -> None:
    values = [t.value for t in SealTag]
    assert len(values) == len(set(values))
    new = {SealTag.HYBRID_CONTRACT: 0x40, SealTag.HYBRID_SYSTEM_IR: 0x41, SealTag.HYBRID_PARITY_RECEIPT: 0x42,
           SealTag.HYBRID_DOSSIER: 0x43, SealTag.HYBRID_CERT_INTERFACE: 0x44, SealTag.HYBRID_SIM_RESULT: 0x45}
    assert {t: t.value for t in new} == new


def test_h1_exactly_five_allow_listed_domains() -> None:
    assert sorted(DOMAINS) == sorted(["ELECTROCHEMICAL_CELL", "BIOREACTOR_TRANSPORT", "PHOTOREACTOR_OPTICS",
                                      "MICROFLUIDIC_SENSOR", "CONTINUOUS_FLOW_REACTOR"])
    assert {d.value for d in HybridDomain} == set(DOMAINS)


# ------------------------------------------------------------------------------------------- H2 default-off
def test_h2_default_off_run_carries_no_hybrid_key_anywhere(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    proj = _run_certified(h, pid)
    assert proj["status"] == "CERTIFIED_FEASIBLE"
    assert "hybrid" not in proj["results"] and not proj.get("hybrid_mode") and "hybrid_tech_spec_md" not in proj
    pdir = h.pdir(pid)
    manifest = json.loads((pdir / "run_manifest.json").read_text())
    assert not [k for k in manifest if k.startswith("hybrid")]
    assert "hybrid" not in json.loads((pdir / "run_results.json").read_text())
    assert not (pdir / "HYBRID_TECH_SPEC.md").exists() and not (pdir / "model" / "hybrid_ir.json").exists()
    audit = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    assert audit["ok"] and audit["exit_code"] == 0 and "hybrid_ok" not in audit
    sim = h.client.get(f"/api/v1/projects/{pid}/simulator").json()
    assert sim["ready"] is True and "hybrid" not in sim
    bad = h.client.post(f"/api/v1/projects/{pid}/probe", json={"hardware": {"V_reactor_m3": 2.0}})
    assert bad.status_code == 400  # hardware setpoints exist only for hybrid projects
    assert h.client.get("/api/v1/capabilities").json()["hybrid"]["default"] is False


def test_h2_hybrid_fields_without_the_opt_in_are_refused_loudly(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    r = h.client.post("/api/v1/projects", json={**SPEC, "hybrid_domain": "BIOREACTOR_TRANSPORT"})
    assert r.status_code == 400 and "hybrid_mode" in r.text
    r = h.client.post("/api/v1/projects", json={**SPEC, "hybrid_mode": True})
    assert r.status_code == 400 and "hybrid_domain" in r.text


# ---------------------------------------------------------------------------------------------- H3 Q^7 bridges
@pytest.mark.parametrize("domain", DOMAINS)
def test_h3_every_template_bridge_closes_in_exact_q7(domain: str) -> None:
    c = build_hybrid_contract(domain)
    assert c.port_bridges and all(b.proof_status == "VERIFIED_Q7" for b in c.port_bridges)
    assert len(c.contract_seal) == 64


def test_h3_dimensionally_wrong_bridge_fails_closed() -> None:
    c = domain_template("BIOREACTOR_TRANSPORT")
    bridge = c.port_bridges[0].model_copy(update={"target_unit": "m2"})
    with pytest.raises(HybridUnitMismatchError) as ei:
        verify_port_bridge_q7(bridge)
    assert ei.value.code == "E_HYBRID_UNIT_MISMATCH"
    assert "m2" in HYBRID_SI_UNIT_REGISTRY


def test_h3_unit_mismatch_is_refused_at_zero_spend_over_http(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    raw = domain_template("BIOREACTOR_TRANSPORT").model_dump(mode="json")
    raw["port_bridges"][0]["target_unit"] = "m2"
    r = h.client.post("/api/v1/projects", json={**SPEC, "hybrid_mode": True, "hybrid_contract": raw})
    assert r.status_code == 422 and r.json()["error"] == "REFUSED_IMPOSSIBLE" and "E_HYBRID_UNIT_MISMATCH" in r.json()["detail"]
    assert h.providers == []  # no provider was even constructed: $0.00


def test_h3_out_of_scope_domain_is_refused_unsuitable_at_zero_spend(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    r = h.client.post("/api/v1/projects", json={**SPEC, "hybrid_mode": True, "hybrid_domain": "HYPERSONIC_FLOW"})
    assert r.status_code == 422 and r.json()["error"] == "REFUSED_UNSUITABLE"
    assert h.providers == []


@pytest.mark.parametrize("limit", [-5, 0])
def test_h3_non_positive_upper_limit_is_refused_before_any_provider_call(tmp_path: Path, limit: float) -> None:
    """Live-discovered (L5): a negative hardware limit was accepted by plan/preflight and only a wasted planner call hinted at it."""
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    body = {**SPEC, "hybrid_mode": True, "hybrid_domain": "BIOREACTOR_TRANSPORT", "hybrid_overrides": {"A_jacket_max_m2": limit}}
    for path in ("/api/v1/projects", "/api/v1/plan"):
        r = h.client.post(path, json=body)
        assert r.status_code == 400 and r.json()["error"] == "BAD_REQUEST", (path, r.status_code, r.text)
        assert "upper limit must be a positive number" in r.text
    assert h.providers == []  # $0.00
    with pytest.raises(ValueError):
        build_hybrid_contract("BIOREACTOR_TRANSPORT", None, {"A_jacket_max_m2": limit})
    assert build_hybrid_contract("BIOREACTOR_TRANSPORT", None, {"A_jacket_max_m2": 0.005}).contract_seal  # tiny but positive is fine


# ------------------------------------------------------------------------------------- H4 safe expression language
def test_h4_json_ast_evaluator_is_closed_and_never_executes_text() -> None:
    expr = {"op": "add", "args": [{"op": "var", "name": "x"}, {"op": "const", "value": 2.0, "unit": "dimensionless"}]}
    ast_validate(expr)
    assert eval_ast_safe(expr, {"x": 3.0}) == 5.0
    with pytest.raises(AstEvalError):
        ast_validate({"op": "__import__", "args": [{"op": "const", "value": 1.0}]})
    with pytest.raises(AstEvalError):
        eval_ast_safe({"op": "add", "args": [{"op": "var", "name": "missing"}, {"op": "const", "value": 1.0}]}, {})
    deep: dict[str, Any] = {"op": "const", "value": 1.0}
    for _ in range(200):
        deep = {"op": "neg", "args": [deep]}
    with pytest.raises(AstEvalError):
        ast_validate(deep)


# --------------------------------------------------------------------------------------- H5 SCC tearing
def test_h5_feedback_domain_has_a_cyclic_scc_torn_and_feedforward_domains_have_none() -> None:
    ec = wire_hybrid_system(build_hybrid_contract("ELECTROCHEMICAL_CELL", "BIDIRECTIONAL_FEEDBACK"))
    assert ec.n_cyclic_sccs >= 1 and ec.tear_variables
    for d in DOMAINS:
        if d != "ELECTROCHEMICAL_CELL":
            assert wire_hybrid_system(build_hybrid_contract(d)).n_cyclic_sccs == 0


def test_h5_coupling_mode_must_match_the_loop_structure() -> None:
    with pytest.raises(ValueError, match="does not match"):
        build_hybrid_contract("ELECTROCHEMICAL_CELL", "DOWNSTREAM_SIZING")
    with pytest.raises(ValueError, match="does not match"):
        build_hybrid_contract("BIOREACTOR_TRANSPORT", "BIDIRECTIONAL_FEEDBACK")


# ----------------------------------------------------------------------------- H6 five-domain 32-point parity
@pytest.mark.parametrize("domain", DOMAINS)
def test_h6_rust_python_32_point_parity_for_every_domain(domain: str) -> None:
    ir = wire_hybrid_system(build_hybrid_contract(domain))
    receipt = run_hybrid_32pt_parity(ir, port_inputs(ir, 8.0, 0.2))
    assert receipt.n_points == 32 and receipt.passed and receipt.status_match
    assert receipt.max_rel_err <= (1e-6 if ir.n_cyclic_sccs else 1e-8)
    assert len(receipt.seal_hex) == 64 and receipt.seal_hex == receipt.compute_seal()


def test_h6_rust_batch_solves_the_same_point_as_python() -> None:
    ir = wire_hybrid_system(build_hybrid_contract("ELECTROCHEMICAL_CELL"))
    inputs = build_inputs(ir, port_inputs(ir, 6.0, 0.25), None)
    py = solve_hybrid_point_python(ir, inputs)
    rs = solve_hybrid_batch_rust(ir, [inputs])[0]
    assert py.status == rs.status == "OK"
    for k, v in py.values.items():
        assert abs(rs.values[k] - v) <= 1e-6 * max(1.0, abs(v))


def test_h6_joint_pareto_uses_the_nominal_point_for_growth_free_chassis() -> None:
    ir = wire_hybrid_system(build_hybrid_contract("BIOREACTOR_TRANSPORT"))
    nominal = {"v_prod": 8.0, "mu": 0.0}  # cell_free_ecoli has no growth term: the caller supplies the nominal point
    out = extract_joint_pareto(ir, [nominal], n_samples=64)
    assert out["points"], out


def test_h6_rust_crate_vendors_the_hybrid_sources_into_standalone_archives() -> None:
    names = set(runtime_source_names())
    assert {"hybrid_eval.rs", "scc_solver.rs"} <= names


# ------------------------------------------------------------------------------ H7 end-to-end certified runs
@pytest.fixture(scope="module")
def bioreactor_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[Harness, str, dict[str, Any]]:
    h = Harness(tmp_path_factory.mktemp("hybrid_bio"), [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "BIOREACTOR_TRANSPORT")
    return h, pid, _run_certified(h, pid)


def test_h7_downstream_sizing_run_certifies_with_sealed_hybrid_evidence(bioreactor_run: Any) -> None:
    h, pid, proj = bioreactor_run
    assert proj["status"] == "CERTIFIED_FEASIBLE" and proj["hybrid_mode"] is True
    hy = proj["results"]["hybrid"]
    assert hy["status"] == "PASS" and hy["domain"] == "BIOREACTOR_TRANSPORT" and hy["parity"]["n_points"] == 32 and hy["parity"]["passed"]
    assert "certificate" not in hy or hy["certificate"] is None
    pdir = h.pdir(pid)
    manifest = json.loads((pdir / "run_manifest.json").read_text())
    assert {"hybrid_domain", "hybrid_coupling_mode", "hybrid_contract_seal", "hybrid_ir_seal", "hybrid_parity_seal"} <= set(manifest)
    receipts = json.dumps(manifest.get("receipts", manifest))
    assert "hybrid_dossier (0x43)" in receipts
    audit = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    assert audit["ok"] and audit["exit_code"] == 0 and audit["hybrid_ok"] is True


def test_h7_two_document_trust_wall(bioreactor_run: Any) -> None:
    h, pid, proj = bioreactor_run
    pdir = h.pdir(pid)
    assert "HYBRID_TECH_SPEC.md" in proj["hybrid_tech_spec_md"] or proj["hybrid_tech_spec_md"]
    manifest_text = (pdir / "run_manifest.json").read_text()
    assert "HYBRID_TECH_SPEC" not in manifest_text  # the engineering note is explicitly UNSEALED
    assert "Hybrid" in (pdir / "PATHWAY_DOSSIER.md").read_text()
    before = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    res = h.client.post(f"/api/v1/projects/{pid}/spec").json()
    assert res.get("hybrid_tech_spec", {}).get("sealed") is False
    after = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    assert before["ok"] and after["ok"] and before["dossier_seal"] == after["dossier_seal"]


def test_h7_zero_token_probe_in_and_out_of_the_certified_hardware_box(bioreactor_run: Any) -> None:
    h, pid, _ = bioreactor_run
    sim = h.client.get(f"/api/v1/projects/{pid}/simulator").json()
    hw = {v["name"]: v for v in sim["hybrid"]["hardware_vars"]}
    first = sorted(hw)[0]
    ok = h.client.post(f"/api/v1/projects/{pid}/probe", json={"hardware": {first: hw[first]["default"]}}).json()
    assert ok["hybrid"]["domain_status"] == "IN_CERTIFIED_DOMAIN" and ok["hybrid"]["llm_tokens_used"] == 0
    assert ok["hybrid"]["solve_status"] == "OK" and ok["hybrid"]["constraints"]
    oob = h.client.post(f"/api/v1/projects/{pid}/simulator/run", json={"function": "probe", "args": {"hardware": {first: hw[first]["hi"] * 50}}})
    body = oob.json()
    assert oob.status_code == 200 and body["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN"
    assert body["result"]["hybrid"]["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN" and body["result"]["hybrid"]["violations"]
    unk = h.client.post(f"/api/v1/projects/{pid}/probe", json={"hardware": {"not_a_var": 1.0}})
    assert unk.status_code == 400


def test_h7_bundle_exports_hybrid_artifacts_and_leaks_no_secrets(bioreactor_run: Any) -> None:
    h, pid, _ = bioreactor_run
    r = h.client.get(f"/api/v1/projects/{pid}/export/bundle")
    assert r.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = set(z.namelist())
    assert {"HYBRID_TECH_SPEC.md", "model/hybrid_contract.json", "model/hybrid_ir.json"} <= names
    blob = b"".join(z.read(n) for n in names if not n.endswith(".zip")).lower()
    for needle in (b"api_key", b"sk-", b"authorization", b"bearer "):
        assert needle not in blob


def test_h7_one_byte_tamper_of_a_hybrid_seal_is_detected_with_exit_6(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "BIOREACTOR_TRANSPORT")
    _run_certified(h, pid)
    runner = CliRunner()
    assert runner.invoke(cli_main, ["audit", "--workspace", str(h.pdir(pid))]).exit_code == 0
    ir_path = h.pdir(pid) / "model" / "hybrid_ir.json"
    ir_path.write_text(ir_path.read_text().replace("m3", "m4", 1))
    assert runner.invoke(cli_main, ["audit", "--workspace", str(h.pdir(pid))]).exit_code == 6
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["exit_code"] == 6


def test_h7_bidirectional_feedback_run_tears_a_cyclic_scc_and_certifies(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "ELECTROCHEMICAL_CELL", hybrid_coupling_mode="BIDIRECTIONAL_FEEDBACK")
    proj = _run_certified(h, pid)
    hy = proj["results"]["hybrid"]
    assert proj["status"] == "CERTIFIED_FEASIBLE" and hy["coupling_mode"] == "BIDIRECTIONAL_FEEDBACK"
    assert hy["n_cyclic_sccs"] >= 1 and hy["tear_variables"] and hy["parity"]["passed"] and hy["pareto"]["points"]
    assert h.client.get(f"/api/v1/projects/{pid}/audit").json()["exit_code"] == 0


# ------------------------------------------------------------------------------------- H8 coupled infeasibility
@pytest.fixture(scope="module")
def infeasible_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[Harness, str, dict[str, Any]]:
    h = Harness(tmp_path_factory.mktemp("hybrid_inf"), [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "BIOREACTOR_TRANSPORT", hybrid_overrides={"A_jacket_max_m2": 0.005})
    return h, pid, _run_certified(h, pid)


def test_h8_coupled_interface_infeasibility_is_certified_and_sealed(infeasible_run: Any) -> None:
    h, pid, proj = infeasible_run
    assert proj["status"] == "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    hy = proj["results"]["hybrid"]
    assert hy["status"] == "INFEASIBLE" and hy["certificate"]["origin"] == "COUPLED_INTERFACE_INFEASIBLE"
    assert hy["certificate"]["mus_labels"] and len(hy["certificate_seal"]) == 64
    assert any(r.get("origin") == "INTERFACE" for r in proj["results"]["refutations"])
    audit = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    assert audit["ok"] and audit["exit_code"] == 0 and audit["hybrid_ok"] is True


def test_h8_no_simulator_is_archived_for_a_certified_infeasible_result(infeasible_run: Any) -> None:
    h, pid, _ = infeasible_run
    info = h.client.get(f"/api/v1/projects/{pid}/simulator").json()
    assert info["ready"] is False and info["code"] == "NOT_CERTIFIED"
    run = h.client.post(f"/api/v1/projects/{pid}/simulator/run", json={"function": "probe", "args": {}})
    assert run.status_code == 422 and run.json()["error"] == "NOT_CERTIFIED"
    assert h.client.post(f"/api/v1/projects/{pid}/probe", json={}).status_code == 404
    assert h.client.get(f"/api/v1/projects/{pid}/export/sim").status_code in (404, 422)
    assert not (h.pdir(pid) / "sim_archive").exists() and not (h.pdir(pid) / "bioir.json").exists()


def test_h8_infeasible_run_event_stream_carries_hybrid_substages(infeasible_run: Any) -> None:
    h, pid, proj = infeasible_run
    rid = proj["last_run_id"]
    evs = h.events(rid)
    subs = {e[2].get("substage") for e in evs if e[1] == "step_log"}
    assert {"MODEL VERIFY", "PORT BRIDGE"} <= subs
    done = [e for e in evs if e[1] == "run_completed"][-1][2]
    assert done["verdict"] == "DEFINITIVE_INFEASIBILITY_CERTIFIED" and done["hybrid"]["status"] == "INFEASIBLE"


def test_h8_default_off_event_stream_has_no_substage(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    rid = h.client.get(f"/api/v1/projects/{pid}").json()["last_run_id"]
    for _id, kind, data in h.events(rid):
        assert "substage" not in data and "hybrid" not in data, (kind, data)


def test_h8_plan_preview_lists_bridges_and_engineering_priors(tmp_path: Path) -> None:
    payload = {"feedstock": "glc__D_c", "target_product": "etoh_c", "aeration_regime": "anaerobic_batch",
               "feedstock_uptake_max": 10, "mu_min": 0.2, "min_product_flux": 1.0, "notes": "x"}
    h = Harness(tmp_path, [MIXED_ACID_NETWORK], fast_payload=payload)
    plan = h.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "anaerobic glucose pathway yield with oxygen transfer sizing",
                                               "hybrid_mode": True, "hybrid_domain": "BIOREACTOR_TRANSPORT"}).json()
    assert plan["status"] == "PLAN_READY" and plan["hybrid"]["domain"] == "BIOREACTOR_TRANSPORT"
    assert all(b["proof_status"] == "VERIFIED_Q7" for b in plan["hybrid"]["port_bridges"])
    groups = {a["key"]: a.get("group") for a in plan["assumptions_ledger"]}
    assert any(k.startswith("hybrid_prior[") and g == "ENGINEERING_PRIOR" for k, g in groups.items())
    off = h.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "ethanol"}).json()
    assert "hybrid" not in off and not any(a.get("group") for a in off["assumptions_ledger"])


# ----------------------------------------------------------------------------------------------------- CLI
def test_cli_hybrid_flags_exist_and_refuse_out_of_scope_domains_with_exit_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy-not-a-real-key")
    runner = CliRunner()
    helptext = runner.invoke(cli_main, ["run", "--help"]).output
    for flag in ("--hybrid-domain", "--hybrid-mode", "--hybrid-spec"):
        assert flag in helptext
    res = runner.invoke(cli_main, ["run", "--workspace", str(tmp_path / "w"), "--hybrid-domain", "HYPERSONIC_FLOW"])
    assert res.exit_code == 3 and "REFUSED_UNSUITABLE" in res.output
    spec = copy.deepcopy(domain_template("BIOREACTOR_TRANSPORT").model_dump(mode="json"))
    spec["port_bridges"][0]["target_unit"] = "m2"
    sp = tmp_path / "bad.json"
    sp.write_text(json.dumps(spec))
    res = runner.invoke(cli_main, ["run", "--workspace", str(tmp_path / "w2"), "--hybrid-domain", "BIOREACTOR_TRANSPORT", "--hybrid-spec", str(sp)])
    assert res.exit_code == 3 and "E_HYBRID_UNIT_MISMATCH" in res.output


# ------------------------------------------------------------------------------------ static scope guarantees
def test_hybrid_modules_contain_no_dynamic_code_execution() -> None:
    for rel in ("composition/hybrid_wiring.py", "sim/hybrid_runtime.py", "consistency/hybrid_gate.py", "sandbox/hybrid_z3_worker.py"):
        tree = ast.parse((REPO / "biofax_agent" / rel).read_text())
        calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert not calls & {"eval", "exec", "compile", "__import__"}, rel


# ------------------------------------------------------------- live-discovered: CLI probe must be hybrid-aware (L3)
def test_cli_sim_archive_run_accepts_hardware_setpoints_like_the_http_surface(tmp_path: Path) -> None:
    """Regression (found live in L3): `biofax sim-archive run --args '{"hardware": ...}'` used to bypass the hybrid coupling and
    answer BAD_ARGUMENT, because only the HTTP service wrapped run_archived_simulator. Every surface now shares one entry point."""
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "BIOREACTOR_TRANSPORT")
    _run_certified(h, pid)
    runner = CliRunner()
    ok = runner.invoke(cli_main, ["sim-archive", "run", "--project", str(h.pdir(pid)), "--function", "probe", "--args", '{"hardware": {"V_reactor_m3": 2.0}}'])
    assert ok.exit_code == 0, ok.output
    body = json.loads(ok.stdout)
    assert body["domain_status"] == "IN_CERTIFIED_DOMAIN" and body["result"]["hybrid"]["solve_status"] == "OK"
    oob = runner.invoke(cli_main, ["sim-archive", "run", "--project", str(h.pdir(pid)), "--function", "probe", "--args", '{"hardware": {"V_reactor_m3": 5000}}'])
    assert oob.exit_code == 0 and json.loads(oob.stdout)["domain_status"] == "OUT_OF_CERTIFIED_DOMAIN"
    plain = Harness(tmp_path / "plain", [MIXED_ACID_NETWORK])
    ppid = plain.project()
    _run_certified(plain, ppid)
    bad = runner.invoke(cli_main, ["sim-archive", "run", "--project", str(plain.pdir(ppid)), "--function", "probe", "--args", '{"hardware": {"V_reactor_m3": 2.0}}'])
    assert bad.exit_code != 0  # default-off projects keep rejecting hardware setpoints
