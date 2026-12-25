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
    C,
    V,
    add,
    apply_chassis_guard,
    apply_overrides,
    build_hybrid_contract,
    div,
    domain_template,
    exp_,
    mul,
    neg,
    sub,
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
from biofax_agent.schemas.hybrid import (
    ALLOWLISTED_HYBRID_DOMAINS,
    CouplingMode,
    HybridCouplingContract,
    HybridDomain,
    HybridEquationSpec,
    HybridObjectiveSpec,
    HybridVarSpec,
    PortBridgeSpec,
)
from biofax_agent.service.audit import audit_workspace
from biofax_agent.service.hybrid_service import contract_preview
from biofax_agent.sim.hybrid_runtime import (
    extract_joint_pareto,
    port_inputs,
    run_hybrid_32pt_parity,
    solve_hybrid_batch_rust,
    solve_hybrid_point_python,
)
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


# ---------------------------------------------------------------------------------------- G7: unit-invariant Newton
def _self_shading_loop(s_p: float, s_x: float) -> Any:
    """P2c-like optical self-shading loop (X [kg/m3], P [mol/m2/s]); `s_p`/`s_x` are pure numeric rescalings of the two unknowns."""
    k, g, pfd0, eps, x_in = 1e-9, 50.0, 2e-9, 25.0, 0.5
    r_x = sub(sub(V("X_ss"), C(x_in * s_x, "kg_m_inv3")),
              mul(C(g * s_x, "kg_m_inv3"), div(V("P_abs"), add(C(k * s_p, "mol_m_inv2_s_inv"), V("P_abs")))))
    tau = mul(C(eps / s_x, "m2_kg_inv"), V("X_ss"), V("L_depth_m"))
    r_p = sub(V("P_abs"), mul(C(pfd0 * s_p, "mol_m_inv2_s_inv"), sub(C(1.0), exp_(neg(tau)))))
    return HybridCouplingContract(
        domain=HybridDomain.PHOTOREACTOR_OPTICS, coupling_mode=CouplingMode.BIDIRECTIONAL_FEEDBACK, port_bridges=(),
        hardware_vars=(HybridVarSpec(name="L_depth_m", unit="m", lo=0.01, hi=0.3, default_value=0.02),),
        empirical_priors=(),
        equations=(
            HybridEquationSpec(eq_id="eq_X", target_var="X_ss", target_unit="kg_m_inv3", expr_ast=r_x, form="RESIDUAL"),
            HybridEquationSpec(eq_id="eq_P", target_var="P_abs", target_unit="mol_m_inv2_s_inv", expr_ast=r_p, form="RESIDUAL"),
        ),
        objectives=(HybridObjectiveSpec(objective_id="o", metric_var="X_ss", direction="MAXIMIZE", unit="kg_m_inv3"),),
        constraints=(),
    )


def test_newton_ruiz_unit_invariance() -> None:
    """G7: the same physical loop in SI units vs. x1e4 / x1e-4 rescaled units reaches the same root in Python AND Rust, with parity."""
    base_x, base_p = 33.83333283336485, 1.999999910005676e-9  # reference root of the loop (SI)
    for s_p, s_x in [(1.0, 1.0), (1e4, 1.0), (1e4, 1e-4), (1e9, 1e-4), (1e-4, 1.0)]:
        ir = wire_hybrid_system(_self_shading_loop(s_p, s_x))
        typical = {"X_ss": base_x * s_x, "P_abs": base_p * s_p}  # nominal magnitudes expressed in *this* unit system
        pt = {"L_depth_m": 0.02}
        py = solve_hybrid_point_python(ir, pt, 1e-12, typical)
        rs = solve_hybrid_batch_rust(ir, [pt], typical)[0]
        assert py.status == "OK" and rs.status == "OK", (s_p, s_x, py.failure, rs.failure)
        for res in (py, rs):
            assert abs(res.values["X_ss"] / s_x - base_x) <= 1e-9 * base_x, (s_p, s_x, res.values)
            assert abs(res.values["P_abs"] / s_p - base_p) <= 1e-9 * base_p, (s_p, s_x, res.values)
        assert abs(py.values["X_ss"] - rs.values["X_ss"]) <= 1e-9 * abs(py.values["X_ss"])
        receipt = run_hybrid_32pt_parity(ir, {}, typical_scales=typical)
        assert receipt.passed and receipt.status_match, (s_p, s_x, receipt)


# ------------------------------------------------------------------- G5 / G12: interval Krawczyk root enclosure (Level 3b)
def _cubic_contract(c_lo: float, c_hi: float, c_default: float) -> HybridCouplingContract:
    """The fold normal form `u^3 - 3 u + c = 0`, `u = z - 3` (RESIDUAL): 3 roots for |c| < 2, 1 root for |c| > 2, a hardware-box parameter `c`."""
    u = sub(V("z"), C(3.0))  # shifted so the solver's initial guess z = 1 is not the stationary point of the cubic
    expr = add(sub(mul(u, u, u), mul(C(3.0), u)), V("c_fold"))
    return HybridCouplingContract(
        domain=HybridDomain.PHOTOREACTOR_OPTICS, coupling_mode=CouplingMode.BIDIRECTIONAL_FEEDBACK, port_bridges=(),
        hardware_vars=(HybridVarSpec(name="c_fold", unit="dimensionless", lo=c_lo, hi=c_hi, default_value=c_default),),
        empirical_priors=(),
        equations=(HybridEquationSpec(eq_id="eq_z", target_var="z", target_unit="dimensionless", expr_ast=expr, form="RESIDUAL"),),
        objectives=(HybridObjectiveSpec(objective_id="o", metric_var="z", direction="MAXIMIZE", unit="dimensionless"),),
        constraints=(),
    )


def test_seal_tag_0x49_is_allocated_without_collision() -> None:
    from biofax_agent.storage.sealing import SealTag

    values = [t.value for t in SealTag]
    assert len(values) == len(set(values)) and SealTag.HYBRID_ROOT_ENCLOSURE.value == 0x49
    assert 0x46 <= 0x49 <= 0x4F  # inside the unused tail of the hybrid block, clear of 0x40-0x45


def test_multiroot_fold_never_passes() -> None:
    """G5 + G12: the cubic fold reports 3 roots for |c| < 2 and 1 root for |c| > 2 in BOTH runtimes; the gate never PASSes a fold."""
    from biofax_agent.composition.hybrid_wiring import runtime_blocks, runtime_equations
    from biofax_agent.sim.hybrid_runtime import typical_scales_from  # noqa: F401  (documents the box source)
    from biofax_agent.sim.interval_enclosure import enclose_block_python, state_box
    from biofax_agent.sim.native_runtime import solve_hybrid_enclosure_native

    ir = wire_hybrid_system(_cubic_contract(-3.0, 3.0, 0.5))
    eqs_list = runtime_equations(ir)
    eqs = {e["target"]: e for e in eqs_list}
    blk = next(b for b in runtime_blocks(ir) if b["cyclic"])
    for c, n_expected in [(0.0, 3), (1.0, 3), (-1.5, 3), (1.99, 3), (2.01, 1), (3.0, 1), (-2.5, 1), (-3.0, 1)]:
        box = state_box(["z"], {"z": 1.0}, {})
        py = enclose_block_python(eqs, blk, {"c_fold": c}, box, 256)
        rs = solve_hybrid_enclosure_native({
            "equations": eqs_list, "block": blk, "max_boxes": 256, "points": [{"env": {"c_fold": c}, "state_box": box}],
        })["results"][0]
        assert len(py["roots"]) == len(rs["roots"]) == n_expected, (c, py, rs)
        assert py["unresolved_boxes"] == rs["unresolved_boxes"] == 0, (c, py["incomplete_reason"], rs["incomplete_reason"])
        assert py["stability"] == rs["stability"]
        if n_expected == 3:  # the middle branch of a fold is unstable, so the family is never certified stable as a whole
            assert py["stability"] != "CertifiedStable"
        else:
            assert py["stability"] == "CertifiedStable"
    # the exact fold point c = 2 (double root) is never certified as a unique root
    box = state_box(["z"], {"z": 1.0}, {})
    edge = enclose_block_python(eqs, blk, {"c_fold": 2.0}, box, 256)
    assert len(edge["roots"]) <= 1 and (edge["unresolved_boxes"] > 0 or len(edge["roots"]) == 1)

    # gate: a fold inside the declared hardware box is INCONCLUSIVE_MULTISTABLE, never PASS
    fold = run_hybrid_consistency_gates(_cubic_contract(-1.5, 1.5, 0.5), None, 8.0, 0.2)
    assert fold.status == "INCONCLUSIVE" and fold.reason_code == "INCONCLUSIVE_MULTISTABLE", (fold.status, fold.reason)
    assert fold.reason.startswith("INCONCLUSIVE_MULTISTABLE") and fold.enclosure is not None
    assert fold.enclosure.status == "MULTISTABLE" and fold.enclosure.max_roots == 3 and fold.enclosure.python_rust_agree
    assert fold.enclosure.seal_hex == fold.enclosure.compute_seal()
    assert fold.design_hardware == {} and fold.certificate is None  # nothing was designed or "proved" on a multistable loop

    # a hardware box that straddles the fold from the single-root side only is certified, with a sealed 0x49 receipt
    ok = run_hybrid_consistency_gates(_cubic_contract(2.5, 4.0, 3.0), None, 8.0, 0.2)
    assert ok.status == "PASS" and ok.enclosure is not None, (ok.status, ok.reason)
    assert ok.enclosure.status == "UNIQUE_ROOT" and ok.enclosure.max_roots == 1 and ok.enclosure.stability == "CertifiedStable"
    assert ok.enclosure.n_points >= 16 and ok.enclosure.unresolved_boxes == 0
    lvl = next(lv for lv in ok.levels if lv.name == "root enclosure")
    assert lvl.passed and "UNIQUE_ROOT" in lvl.detail


def test_monotone_electrochemical_template_certifies_uniquely_with_a_sealed_enclosure(tmp_path: Path) -> None:
    gate = run_hybrid_consistency_gates(domain_template("ELECTROCHEMICAL_CELL"), None, 8.0, 0.2)
    assert gate.status == "PASS" and gate.enclosure is not None, gate.reason
    enc = gate.enclosure
    assert enc.status == "UNIQUE_ROOT" and enc.max_roots == 1 and enc.stability == "CertifiedStable" and enc.python_rust_agree
    assert enc.n_cyclic_blocks == 1 and enc.nominal[0]["tear"] == ["j_cell_A_m2"] and len(enc.nominal[0]["roots"]) == 1
    # acyclic templates have nothing to enclose: no Level 3b, no receipt
    for dom in ("BIOREACTOR_TRANSPORT", "PHOTOREACTOR_OPTICS", "MICROFLUIDIC_SENSOR", "CONTINUOUS_FLOW_REACTOR"):
        g = run_hybrid_consistency_gates(domain_template(dom), None, 8.0, 0.2)
        assert g.enclosure is None and all(lv.name != "root enclosure" for lv in g.levels), dom
    # end to end: the receipt is sealed into run_results.json / the manifest and `biofax audit` re-verifies it offline
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = _hybrid_project(h, "ELECTROCHEMICAL_CELL")
    proj = _run_certified(h, pid)
    assert proj["status"] == "CERTIFIED_FEASIBLE", proj["results"].get("hybrid", {}).get("reason")
    hy = proj["results"]["hybrid"]
    assert hy["root_enclosure"]["status"] == "UNIQUE_ROOT" and hy["root_enclosure_seal"] == hy["root_enclosure"]["seal_hex"]
    manifest = json.loads((h.pdir(pid) / "run_manifest.json").read_text())
    assert manifest["receipt_seals"]["hybrid_root_enclosure (0x49)"] == hy["root_enclosure_seal"]
    audit = h.client.get(f"/api/v1/projects/{pid}/audit").json()
    assert audit["ok"] and audit["hybrid_ok"] is True
    # tampering with the receipt is caught by the offline audit
    rp = h.pdir(pid) / "run_results.json"
    res = json.loads(rp.read_text(encoding="utf-8"))
    res["hybrid"]["root_enclosure"]["max_roots"] = 7
    rp.write_text(json.dumps(res), encoding="utf-8")
    assert audit_workspace(h.pdir(pid))["ok"] is False


# ----------------------------------------------------------------------------------- G8: continuous, support-audited MDF
@pytest.fixture(scope="module")
def mdf_case(tmp_path_factory: pytest.TempPathFactory) -> tuple[Any, dict[str, float], dict[Any, Any]]:
    """A certified network, its LP optimum and its sealed cofactor pins."""
    from biofax_agent.schemas.bioir import BioIR
    from biofax_agent.sim.network_lp import build_flux_model, solve_lp

    h = Harness(tmp_path_factory.mktemp("mdf"), [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    bioir = BioIR.model_validate(json.loads((h.pdir(pid) / "model" / "bioir.json").read_text(encoding="utf-8")))
    lp = solve_lp(build_flux_model(bioir.symbol_table), {"EX_etoh_c": 1.0}, maximize=True)
    pins = {(n, d): (lo, hi) for n, d, lo, hi in bioir.symbol_table.cofactor_ratio_bounds}
    return bioir.symbol_table, lp["flux"], pins


def _eet_like_flux(table: Any, flux: dict[str, float], magnitude: float) -> tuple[dict[str, float], str]:
    """Run one flux-carrying internal reaction *against* its driving force at `magnitude` (the P2d thermodynamically wrong EET).

    The reaction is the first one whose reversal is thermodynamically infeasible at a flux far above the cut-off, so the reference
    value (>= min_flux) is a genuine refutation (MDF <= 0) and any smaller `magnitude` is the P2d situation."""
    from biofax_agent.sim.network_lp import mdf_analysis

    pins = {(n, d): (lo, hi) for n, d, lo, hi in table.cofactor_ratio_bounds}
    for r in table.reactions:
        if r.is_exchange or r.dg0_prime_kj_mol is None or abs(flux.get(r.rxn_id, 0.0)) <= 1e-3:
            continue
        out = dict(flux)
        out[r.rxn_id] = -1.0 if flux[r.rxn_id] > 0 else 1.0
        probe = mdf_analysis(table, out, ratio_pins=pins)
        if probe["status"] == "OPTIMAL" and probe["mdf_kj_mol"] is not None and probe["mdf_kj_mol"] <= 1e-6:
            out[r.rxn_id] = -magnitude if flux[r.rxn_id] > 0 else magnitude
            return out, r.rxn_id
    pytest.skip("no flux-carrying reaction of this network is thermodynamically infeasible when reversed")


def test_mdf_support_discontinuity_guard(mdf_case: tuple[Any, dict[str, float], dict[Any, Any]]) -> None:
    """G8: a thermodynamically wrong reaction at |flux| <= min_flux can no longer flip the verdict silently to a certified MDF > 0."""
    from biofax_agent.sim.network_lp import MDF_MIN_FLUX, MDF_SUPPORT_FLOOR, mdf_analysis

    table, flux, pins = mdf_case
    base = mdf_analysis(table, flux, ratio_pins=pins)
    assert base["status"] == "OPTIMAL" and base["mdf_kj_mol"] > 0
    assert base["min_flux"] == MDF_MIN_FLUX and base["support_floor"] == MDF_SUPPORT_FLOOR  # the cut-off is a recorded parameter
    assert base["support_sensitivity"]["status"] == "NO_BAND"

    verdicts: dict[float, tuple[str, float]] = {}
    for mag in (1e-3, 1e-5, 9.9e-7, 1e-7, 1e-9, 1e-11):
        wrong, rid = _eet_like_flux(table, flux, mag)
        r = mdf_analysis(table, wrong, ratio_pins=pins)
        verdicts[mag] = (r["status"], r["mdf_kj_mol"])
        # never a silently certified positive MDF once the reaction carries any nonzero flux against its driving force
        assert not (r["status"] == "OPTIMAL" and r["mdf_kj_mol"] is not None and r["mdf_kj_mol"] > 1e-6), (mag, r)
        if mag <= MDF_MIN_FLUX:
            sens = r["support_sensitivity"]
            assert r["status"] == "MDF_SUPPORT_DISCONTINUITY" and sens["sign_flip"] is True, (mag, r)
            assert sens["mdf_nominal_kj_mol"] > 0 >= sens["mdf_extended_kj_mol"] and r["mdf_kj_mol"] == sens["mdf_extended_kj_mol"]
            assert sens["band_reactions"][0]["rxn_id"] == rid and "MDF_SUPPORT_DISCONTINUITY" in r["reason"]
    # the verdict is continuous across the cut-off: the extended value for a band flux equals the value above the cut-off
    above, _ = _eet_like_flux(table, flux, 1e-3)
    ref = mdf_analysis(table, above, ratio_pins=pins)["mdf_kj_mol"]
    assert ref <= 1e-6 and abs(verdicts[1e-7][1] - ref) < 1e-6 and abs(verdicts[1e-9][1] - ref) < 1e-6

    # an explicit, larger cut-off is honoured and recorded (a declared policy, not a hidden constant)
    wrong, _ = _eet_like_flux(table, flux, 1e-4)
    custom = mdf_analysis(table, wrong, ratio_pins=pins, min_flux=1e-3)
    assert custom["min_flux"] == 1e-3 and custom["status"] == "MDF_SUPPORT_DISCONTINUITY"
    # a band flux in the *right* direction (the same reaction at 1e-8, original sign) raises no false alarm
    flux_ok = dict(flux)
    rid = next(r.rxn_id for r in table.reactions if not r.is_exchange and r.dg0_prime_kj_mol is not None and abs(flux.get(r.rxn_id, 0.0)) > 1e-3)
    flux_ok[rid] = 1e-8 if flux[rid] > 0 else -1e-8
    tiny = mdf_analysis(table, flux_ok, ratio_pins=pins)
    assert tiny["support_sensitivity"]["n_band_reactions"] == 1
    assert tiny["status"] == "OPTIMAL" and tiny["support_sensitivity"]["status"] == "STABLE" and tiny["mdf_kj_mol"] > 0
