"""Regression suite for the BIO_AUDIT hardening milestones (G3, G4, G5, G7, G8, G10, G12, G14, G15).

Deterministic and offline: real frozen core, real Rust runtime, real Z3, real SQLite. Only the LLM provider is scripted.
Every test names the audit finding it pins (`G<n>`) so a regression points straight at the report.
"""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from biofax_agent.composition.hybrid_wiring import (
    EXACT_SI_CONSTANTS,
    FARADAY,
    R_GAS,
    apply_chassis_guard,
    apply_overrides,
    build_hybrid_contract,
    domain_template,
    unit_dim,
    unit_scale,
    verify_contract_q7,
    verify_port_bridge_q7,
    wire_hybrid_system,
)
from biofax_agent.consistency.hybrid_gate import run_hybrid_consistency_gates
from biofax_agent.schemas.errors import (
    HybridConstantOverrideError,
    HybridPortCollisionError,
    HybridScaleMismatchError,
    HybridUnitMismatchError,
)
from biofax_agent.schemas.hybrid import ALLOWLISTED_HYBRID_DOMAINS, HybridEquationSpec, PortBridgeSpec
from biofax_agent.service.audit import audit_workspace
from biofax_agent.service.hybrid_service import contract_preview
from biofax_agent.sim.hybrid_runtime import extract_joint_pareto, port_inputs, run_hybrid_32pt_parity
from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_hybrid_coupling import _hybrid_project, _run_certified
from tests.test_live_run_pipeline import Harness

DOMAINS = [d.value for d in ALLOWLISTED_HYBRID_DOMAINS]


# ============================================================================================= M1 / G3
def _with_equation(domain: str, target: str) -> Any:
    tpl = domain_template(domain)
    extra = HybridEquationSpec(
        eq_id=f"eq_overwrite_{target}", target_var=target, target_unit="mmol_gdw_inv_h_inv",
        expr_ast={"op": "const", "value": 3.6, "unit": "mmol_gdw_inv_h_inv"}, form="EXPLICIT",
    )
    return tpl.model_copy(update={"equations": (*tpl.equations, extra)})


@pytest.mark.parametrize("port", ["v_prod"])
def test_writeback_port_name_collision_rejected(port: str) -> None:
    """G3: an equation that targets a metabolic source port is refused before any solve or gate."""
    contract = _with_equation("BIOREACTOR_TRANSPORT", port)
    with pytest.raises(HybridPortCollisionError) as exc:
        verify_contract_q7(contract)
    assert exc.value.code == "E_HYBRID_PORT_COLLISION" and isinstance(exc.value, ValueError)
    assert "defined more than once" in str(exc.value)
    with pytest.raises(HybridPortCollisionError):
        wire_hybrid_system(contract)
    # the gate never solves it and never invents a MODEL_INFEASIBLE attribution: it stops at Level 1 (static)
    gate = run_hybrid_consistency_gates(contract, None, 10.0, 0.2)
    assert gate.status == "INCONCLUSIVE" and gate.certificate is None and gate.parity is None and gate.nominal is None
    assert gate.levels[0].level == 1 and not gate.levels[0].passed and "E_HYBRID_PORT_COLLISION" in gate.levels[0].detail


def test_writeback_collision_via_hardware_variable_and_bridge_target() -> None:
    tpl = domain_template("CONTINUOUS_FLOW_REACTOR")
    hv = tpl.hardware_vars[0].model_copy(update={"name": "mu"})
    with pytest.raises(HybridPortCollisionError):
        verify_contract_q7(tpl.model_copy(update={"hardware_vars": (hv, *tpl.hardware_vars[1:])}))
    br = tpl.port_bridges[0].model_copy(update={"target_engineering_var": "v_prod"})
    with pytest.raises(HybridPortCollisionError):
        verify_contract_q7(tpl.model_copy(update={"port_bridges": (br, *tpl.port_bridges[1:])}))


def test_port_collision_is_refused_at_zero_spend_over_http(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    raw = _with_equation("BIOREACTOR_TRANSPORT", "v_prod").model_dump(mode="json")
    r = h.client.post("/api/v1/projects", json={
        "name": "collision", "chassis_profile": "ecoli_iML1515", "directive": "Verify anaerobic glucose fermentation to ethanol",
        "feedstock": "D-Glucose (10.0 mmol/gDW/h)", "target_product": "Ethanol (CHEBI:16236)", "mu_min": 0.2,
        "hybrid_mode": True, "hybrid_contract": raw,
    })
    assert r.status_code == 422, r.text
    assert "E_HYBRID_PORT_COLLISION" in r.text and not h.providers  # no provider was ever built: zero spend


# ============================================================================================= M1 / G4
def test_empty_objectives_no_raise() -> None:
    """G4: a contract / IR with no objective returns INCONCLUSIVE_UNVERIFIED (NO_OBJECTIVE); it never raises IndexError."""
    tpl = domain_template("BIOREACTOR_TRANSPORT")
    empty = tpl.model_copy(update={"objectives": ()})
    gate = run_hybrid_consistency_gates(empty, None, 8.0, 0.2)
    assert gate.status == "INCONCLUSIVE" and gate.reason_code == "NO_OBJECTIVE"
    assert gate.reason.startswith("INCONCLUSIVE_UNVERIFIED: NO_OBJECTIVE")
    # the IR-level sweep is guarded on its own (defence in depth for any caller that bypasses the gate)
    ir = wire_hybrid_system(build_hybrid_contract("BIOREACTOR_TRANSPORT")).model_copy(update={"objectives": ()})
    out = extract_joint_pareto(ir, [{"v_prod": 8.0, "mu": 0.2}], n_samples=8)
    assert out["points"] == [] and out["reason_code"] == "NO_OBJECTIVE"


# ============================================================================================= M1 / G14
@pytest.fixture(scope="module")
def infeasible_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[Harness, str, dict[str, Any]]:
    h = Harness(tmp_path_factory.mktemp("audit_hybrid_inf"), [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "BIOREACTOR_TRANSPORT", hybrid_overrides={"A_jacket_max_m2": 0.005})
    return h, pid, _run_certified(h, pid)


def test_hybrid_infeasible_archives_bioir(infeasible_run: Any) -> None:
    """G14: a certified-infeasible hybrid run keeps a sealed model/bioir.json, passes `biofax audit`, and is still not archivable."""
    h, pid, proj = infeasible_run
    assert proj["status"] == "DEFINITIVE_INFEASIBILITY_CERTIFIED"
    pdir = h.pdir(pid)
    bioir_p = pdir / "model" / "bioir.json"
    assert bioir_p.is_file()
    manifest = json.loads((pdir / "run_manifest.json").read_text(encoding="utf-8"))
    bioir = json.loads(bioir_p.read_text(encoding="utf-8"))
    assert manifest["bioir_seal"] == bioir["bioir_seal"] and len(manifest["bioir_seal"]) == 64
    rep = audit_workspace(pdir)
    assert rep["ok"] and rep["exit_code"] == 0 and rep["bioir_seal_ok"] is True and rep["hybrid_ok"] is True
    # a forged seal in the archived BioIR is a tamper finding (the seal is really checked)
    raw = bioir_p.read_text(encoding="utf-8")
    forged = json.loads(raw)
    forged["bioir_seal"] = "0" * 64
    bioir_p.write_text(json.dumps(forged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        bad = audit_workspace(pdir)
        assert not bad["ok"] and bad["exit_code"] == 6 and bad["bioir_seal_ok"] is False
    finally:
        bioir_p.write_text(raw, encoding="utf-8")
    assert audit_workspace(pdir)["ok"]
    # archiving a simulator stays refused: admission is verdict-based, the BioIR is provenance only
    info = h.client.get(f"/api/v1/projects/{pid}/simulator").json()
    assert info["ready"] is False and info["code"] == "NOT_CERTIFIED"
    assert not (pdir / "sim_archive").exists()


# ============================================================================================= M1 / G15
def test_cell_free_continuous_flow_no_spurious_washout() -> None:
    """G15 (gate level): mu = 0 on a growth-free chassis makes the wash-out margin NOT_APPLICABLE, not 'infeasible'."""
    contract = build_hybrid_contract("CONTINUOUS_FLOW_REACTOR")
    free = run_hybrid_consistency_gates(contract, None, 8.0, 0.0, has_growth_model=False)
    assert free.status == "PASS", (free.reason, [lv.as_dict() for lv in free.levels])
    g = free.chassis_guard
    assert g and g["status"] == "NOT_APPLICABLE" and g["not_applicable_constraints"] == ["washout_margin_min"]
    assert "washout_margin_s_inv" in g["removed_equations"] and g["removed_bridges"] == ["br_mu_si"]
    assert free.ir is not None and all(c.constraint_id != "washout_margin_min" for c in free.ir.constraints)
    assert any(c.constraint_id == "C_prod_min_mol_m3" for c in free.ir.constraints)  # every other check is kept
    # a growing chassis keeps the check: mu = 0 is a genuine wash-out and stays certified infeasible
    living = run_hybrid_consistency_gates(contract, None, 8.0, 0.0, has_growth_model=True)
    assert living.status == "INFEASIBLE" and living.chassis_guard is None
    assert "washout_margin_min" in " ".join(living.certificate.mus_labels if living.certificate else [])
    # ... and mu_min = 0.2 /h on a growing chassis still passes with the wash-out constraint present
    ok = run_hybrid_consistency_gates(contract, None, 8.0, 0.2, has_growth_model=True)
    assert ok.status == "PASS" and any(c.constraint_id == "washout_margin_min" for c in ok.ir.constraints)


def test_chassis_guard_is_a_noop_without_a_growth_port_or_for_growing_chassis() -> None:
    for dom in ("BIOREACTOR_TRANSPORT", "ELECTROCHEMICAL_CELL", "PHOTOREACTOR_OPTICS", "MICROFLUIDIC_SENSOR"):
        c = build_hybrid_contract(dom)
        assert apply_chassis_guard(c, False) == (c, None)
    cf = build_hybrid_contract("CONTINUOUS_FLOW_REACTOR")
    assert apply_chassis_guard(cf, True) == (cf, None)
    guarded, rec = apply_chassis_guard(cf, False)
    assert rec is not None and guarded.contract_seal == rec["guarded_contract_seal"] != cf.contract_seal
    assert guarded.contract_seal == guarded.compute_seal()


def test_cell_free_continuous_flow_end_to_end_certifies_and_audits(tmp_path: Path) -> None:
    """G15 (pipeline): CONTINUOUS_FLOW on cell_free_ecoli used to end DEFINITIVE_INFEASIBILITY_CERTIFIED (`0 - D >= 0`)."""
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "CONTINUOUS_FLOW_REACTOR", chassis_profile="cell_free_ecoli", mu_min=0.0)
    proj = _run_certified(h, pid)
    assert proj["status"] == "CERTIFIED_FEASIBLE", proj["results"].get("hybrid", {}).get("reason")
    hy = proj["results"]["hybrid"]
    assert hy["status"] == "PASS" and hy["chassis_guard"]["not_applicable_constraints"] == ["washout_margin_min"]
    audit = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    assert audit["ok"] and audit["hybrid_ok"] is True
    # the living chassis keeps the check in its sealed IR
    h2 = Harness(tmp_path / "living", [MIXED_ACID_NETWORK])
    pid2 = _hybrid_project(h2, "CONTINUOUS_FLOW_REACTOR")
    p2 = _run_certified(h2, pid2)
    assert p2["status"] == "CERTIFIED_FEASIBLE" and "chassis_guard" not in p2["results"]["hybrid"]
    ir = json.loads((h2.pdir(pid2) / "model" / "hybrid_ir.json").read_text(encoding="utf-8"))
    assert any(c["constraint_id"] == "washout_margin_min" for c in ir["constraints"])


def test_unit_mismatch_error_family_is_one_typed_hierarchy() -> None:
    assert issubclass(HybridPortCollisionError, HybridUnitMismatchError)


# ============================================================================================= M2 / G10
def _bridge(**over: Any) -> PortBridgeSpec:
    base: dict[str, Any] = dict(
        bridge_id="br_t", source_model_port="v_prod", source_unit="mmol_gdw_inv_h_inv", target_engineering_var="v_si",
        target_unit="mol_kg_inv_s_inv", conversion_factors=(("mmol_gdw_h_to_mol_kg_s", 1.0 / 3600.0, "dimensionless"),),
    )
    base.update(over)
    return PortBridgeSpec(**base)


def test_q7_scale_and_exact_si_constant_guards() -> None:
    """G10: dimension-only Q^7 accepted x3600 and faraday = 1.0; the scale-aware registry refuses both with typed codes."""
    assert verify_port_bridge_q7(_bridge()).proof_status == "VERIFIED_Q7"
    with pytest.raises(HybridScaleMismatchError) as inv:  # the inversion the audit demonstrated (x3600 instead of /3600)
        verify_port_bridge_q7(_bridge(conversion_factors=(("mmol_gdw_h_to_mol_kg_s", 3600.0, "dimensionless"),)))
    assert inv.value.code == "E_HYBRID_SCALE_MISMATCH" and isinstance(inv.value, HybridUnitMismatchError)
    with pytest.raises(HybridScaleMismatchError):  # a missing conversion is the same error, not a silent pass
        verify_port_bridge_q7(_bridge(conversion_factors=()))
    with pytest.raises(HybridScaleMismatchError):  # off by 1 %
        verify_port_bridge_q7(_bridge(conversion_factors=(("c", 1.01 / 3600.0, "dimensionless"),)))
    # the dimension check still comes first and keeps its own code
    with pytest.raises(HybridUnitMismatchError) as dim:
        verify_port_bridge_q7(_bridge(target_unit="s_inv"))
    assert dim.value.code == "E_HYBRID_UNIT_MISMATCH"

    # exact constants: the template's own Faraday factor verifies; 1.0 / a rounded value / a wrong unit do not
    ec = domain_template("ELECTROCHEMICAL_CELL")
    i_spec = next(b for b in ec.port_bridges if b.bridge_id == "br_i_spec")
    assert verify_port_bridge_q7(i_spec).proof_status == "VERIFIED_Q7"
    for bad in (1.0, 96485.0, 96485.33):
        facs = tuple((n, bad if n == "faraday" else m, u) for n, m, u in i_spec.conversion_factors)
        with pytest.raises(HybridConstantOverrideError) as exc:
            verify_port_bridge_q7(i_spec.model_copy(update={"conversion_factors": facs}))
        assert exc.value.code == "E_HYBRID_CONSTANT_OVERRIDE"
    with pytest.raises(HybridConstantOverrideError) as ov:  # the user-facing override path (`apply_overrides`)
        build_hybrid_contract("ELECTROCHEMICAL_CELL", overrides={"faraday": 1.0})
    assert ov.value.code == "E_HYBRID_CONSTANT_OVERRIDE" and isinstance(ov.value, ValueError)
    with pytest.raises(HybridConstantOverrideError):  # even the correct value: the constant is not a tunable parameter
        apply_overrides(ec, {"faraday": float(EXACT_SI_CONSTANTS["faraday"].value)})
    with pytest.raises(HybridConstantOverrideError):
        apply_overrides(ec, {"gas_constant": 8.3})

    # all five canonical templates pass with 32/32 parity intact
    for dom in DOMAINS:
        c = build_hybrid_contract(dom)
        assert all(b.proof_status == "VERIFIED_Q7" for b in c.port_bridges)
        ir = wire_hybrid_system(c)
        rec = run_hybrid_32pt_parity(ir, port_inputs(ir, 8.0, 0.2))
        assert rec.n_points == 32 and rec.passed and rec.status_match, dom


def test_exact_si_constants_are_exact_rationals() -> None:
    n_a, e, k_b, h = (EXACT_SI_CONSTANTS[k].value for k in ("avogadro", "elementary_charge", "boltzmann", "planck"))
    assert n_a == Fraction(602214076) * 10**15 and e == Fraction(1602176634, 10**28)
    assert k_b == Fraction(1380649, 10**29) and h == Fraction(662607015, 10**42)
    assert EXACT_SI_CONSTANTS["faraday"].value == n_a * e and EXACT_SI_CONSTANTS["gas_constant"].value == n_a * k_b
    assert all(c.exact_si for c in EXACT_SI_CONSTANTS.values())
    assert FARADAY == float(n_a * e) and abs(FARADAY - 96485.33212331001) < 1e-9 and abs(R_GAS - 8.31446261815324) < 1e-12
    # the registry dimension of every constant closes (F = N_A e, R = N_A k_B in Q^7)
    assert unit_dim("C_mol_inv") == unit_dim("C") * unit_dim("mol_inv")
    assert unit_dim("J_mol_inv_K_inv") == unit_dim("J_K_inv") * unit_dim("mol_inv")
    with pytest.raises(Exception):  # the dataclass is frozen: a constant cannot be mutated in place
        EXACT_SI_CONSTANTS["faraday"].value = Fraction(1)  # type: ignore[misc]


def test_unit_registry_carries_exact_scales() -> None:
    assert unit_scale("mmol_gdw_inv_h_inv") == Fraction(1, 3600) == unit_scale("h_inv") and unit_scale("mol_kg_inv_s_inv") == 1
    assert unit_scale("mol_L_inv") == 1000 and unit_scale("kJ_mol_inv") == 1000 and unit_scale("mV") == Fraction(1, 1000)
    litre = _bridge(source_unit="mol_L_inv", target_unit="mol_m_inv3", conversion_factors=(("mol_per_L_to_mol_per_m3", 1000.0, "dimensionless"),))
    assert verify_port_bridge_q7(litre).proof_status == "VERIFIED_Q7"
    for wrong in (1.0, 1e-3):
        with pytest.raises(HybridScaleMismatchError):
            verify_port_bridge_q7(litre.model_copy(update={"conversion_factors": (("x", wrong, "dimensionless"),)}))
    # a dimensional factor's registered scale enters the closure: mol/s x (dG in kJ/mol) -> W needs exactly x1000
    power = dict(source_model_port="v_prod", source_unit="mol_s_inv", target_unit="W", bridge_id="br_p")
    ok_p = _bridge(**power, conversion_factors=(("dg", 1.0, "kJ_mol_inv"), ("kJ_to_J", 1000.0, "dimensionless")))
    assert verify_port_bridge_q7(ok_p).proof_status == "VERIFIED_Q7"
    for wrong in (1.0, 1e-3):
        with pytest.raises(HybridScaleMismatchError):
            verify_port_bridge_q7(_bridge(**power, conversion_factors=(("dg", 1.0, "kJ_mol_inv"), ("kJ_to_J", wrong, "dimensionless"))))
    # the contract-level gate refuses a mis-scaled bridge at Level 1, so no solve ever runs on it
    bad = domain_template("BIOREACTOR_TRANSPORT")
    bad = bad.model_copy(update={"port_bridges": (_bridge(conversion_factors=(("k", 3600.0, "dimensionless"),)),)})
    gate = run_hybrid_consistency_gates(bad, None, 8.0, 0.2)
    assert gate.status == "INCONCLUSIVE" and gate.levels[0].level == 1 and "E_HYBRID_SCALE_MISMATCH" in gate.levels[0].detail
    assert "faraday" not in contract_preview(build_hybrid_contract("ELECTROCHEMICAL_CELL"))["overridable"]
