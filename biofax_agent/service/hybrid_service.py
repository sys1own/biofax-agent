"""Layer 6 helpers for the optional hybrid coupled-modeling mode: spec parsing, plan preview and the zero-token hardware probe.

Everything here is deterministic and offline. The hybrid mode is OFF unless a request explicitly enables it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from biofax_agent.composition.hybrid_wiring import (
    DOMAIN_BLURBS,
    EXACT_SI_CONSTANTS,
    build_hybrid_contract,
    contract_from_dict,
)
from biofax_agent.control.live_pipeline import hybrid_prior_records
from biofax_agent.control.preflight_scope import run_hybrid_preflight
from biofax_agent.schemas.errors import HybridUnitMismatchError, PreflightRefusalError
from biofax_agent.schemas.hybrid import ALLOWLISTED_HYBRID_DOMAINS, HybridCouplingContract, HybridSystemIR
from biofax_agent.sim.hybrid_runtime import (
    build_inputs,
    evaluate_constraints,
    hardware_domain_violations,
    nominal_hardware,
    port_inputs,
    solve_hybrid_point_python,
)

HYBRID_INPUT_FILE = "hybrid_contract_input.json"
IN_DOMAIN = "IN_CERTIFIED_DOMAIN"
OUT_OF_DOMAIN = "OUT_OF_CERTIFIED_DOMAIN"
SPEC_KEYS = ("hybrid_mode", "hybrid_domain", "hybrid_coupling_mode", "hybrid_overrides", "hybrid_contract")


def hybrid_requested(spec: dict[str, Any]) -> bool:
    """Opt-in only: `hybrid_mode` must be exactly true. Hybrid fields without it are refused loudly, never silently ignored."""
    if spec.get("hybrid_mode") is True:
        return True
    stray = [k for k in ("hybrid_domain", "hybrid_contract", "hybrid_overrides", "hybrid_coupling_mode") if spec.get(k)]
    if stray and spec.get("hybrid_mode") is None:
        raise ValueError(f"BAD_REQUEST: {', '.join(stray)} given but hybrid_mode is not true; set hybrid_mode=true to opt in")
    return False


def contract_from_spec(spec: dict[str, Any]) -> HybridCouplingContract | None:
    """Parse + verify the hybrid contract of a request (None when hybrid mode is off). Zero spend; fails closed."""
    if not hybrid_requested(spec):
        return None
    raw = spec.get("hybrid_contract")
    if raw is not None:
        if not isinstance(raw, dict):
            raise ValueError("hybrid_contract must be a JSON object")
        run_hybrid_preflight(raw)
        return contract_from_dict(raw)
    dom = spec.get("hybrid_domain")
    if not dom:
        raise ValueError("hybrid_mode is on but hybrid_domain is missing; choose one of: " + ", ".join(d.value for d in ALLOWLISTED_HYBRID_DOMAINS))
    if dom not in {d.value for d in ALLOWLISTED_HYBRID_DOMAINS}:
        raise PreflightRefusalError(
            "REFUSED_UNSUITABLE",
            f"hybrid domain {dom!r} is outside the allow-list ({', '.join(d.value for d in ALLOWLISTED_HYBRID_DOMAINS)})",
        )
    ov = spec.get("hybrid_overrides")
    if ov is not None and not isinstance(ov, dict):
        raise ValueError("hybrid_overrides must be a JSON object of {name: number}")
    try:
        return build_hybrid_contract(dom, spec.get("hybrid_coupling_mode") or None, ov)
    except HybridUnitMismatchError as exc:
        raise PreflightRefusalError("REFUSED_IMPOSSIBLE", f"{exc.code}: {exc.detail}") from exc


def save_contract_input(pdir: Path, contract: HybridCouplingContract) -> None:
    (pdir / HYBRID_INPUT_FILE).write_text(json.dumps(contract.model_dump(mode="json"), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_contract_input(pdir: Path) -> dict[str, Any] | None:
    p = pdir / HYBRID_INPUT_FILE
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def meta_fields(contract: HybridCouplingContract) -> dict[str, Any]:
    """Project-meta keys that exist ONLY for hybrid projects (default-off projects carry none of them)."""
    return {
        "hybrid_mode": True, "hybrid_domain": contract.domain.value, "hybrid_coupling_mode": contract.coupling_mode.value,
        "hybrid_contract_seal": contract.contract_seal,
    }


def contract_preview(contract: HybridCouplingContract) -> dict[str, Any]:
    """What the plan card and port-preview show before any run: bridges (exact Q^7 status), hardware boxes, priors, constraints."""
    return {
        "domain": contract.domain.value,
        "coupling_mode": contract.coupling_mode.value,
        "summary": DOMAIN_BLURBS[contract.domain.value]["summary"],
        "contract_seal": contract.contract_seal,
        "port_bridges": [
            {
                "bridge_id": b.bridge_id, "source_port": b.source_model_port, "source_unit": b.source_unit,
                "target_var": b.target_engineering_var, "target_unit": b.target_unit, "proof_status": b.proof_status,
                "factors": [{"name": n, "multiplier": m, "unit": u} for n, m, u in b.conversion_factors],
            }
            for b in contract.port_bridges
        ],
        "hardware_vars": [
            {"name": h.name, "unit": h.unit, "lo": h.lo, "hi": h.hi, "default": h.default_value, "description": h.description}
            for h in contract.hardware_vars
        ],
        "engineering_priors": hybrid_prior_records(contract),
        "constraints": [
            {"constraint_id": c.constraint_id, "metric_var": c.metric_var, "comparator": c.comparator, "threshold": c.threshold, "unit": c.unit}
            for c in contract.constraints
        ],
        "objectives": [{"objective_id": o.objective_id, "metric_var": o.metric_var, "direction": o.direction, "unit": o.unit} for o in contract.objectives],
        "overridable": sorted(
            {h.name for h in contract.hardware_vars} | {p.name for p in contract.empirical_priors} | {c.constraint_id for c in contract.constraints}
            | {n for b in contract.port_bridges for n, _m, _u in b.conversion_factors if n not in EXACT_SI_CONSTANTS}
        ),
    }


def hybrid_info(ir_json: dict[str, Any]) -> dict[str, Any]:
    """Static description of the certified hybrid system for the Simulator Workbench (hardware boxes for the probe controls)."""
    ir = HybridSystemIR.model_validate(ir_json)
    return {
        "domain": ir.domain.value, "coupling_mode": ir.coupling_mode.value, "hybrid_ir_seal": ir.hybrid_ir_seal,
        "n_cyclic_sccs": ir.n_cyclic_sccs, "tear_variables": list(ir.tear_variables),
        "hardware_vars": [{"name": h.name, "unit": h.unit, "lo": h.lo, "hi": h.hi, "default": h.default_value, "description": h.description} for h in ir.hardware_vars],
        "constraints": [{"constraint_id": c.constraint_id, "metric_var": c.metric_var, "comparator": c.comparator, "threshold": c.threshold, "unit": c.unit} for c in ir.constraints],
        "objectives": [{"objective_id": o.objective_id, "metric_var": o.metric_var, "direction": o.direction, "unit": o.unit} for o in ir.objectives],
    }


def run_hybrid_probe(ir_json: dict[str, Any], v_prod: float, mu: float, hardware: dict[str, Any] | None) -> dict[str, Any]:
    """Zero-token coupled probe: solve the certified hybrid system at the given metabolic port values and hardware setpoints.

    Setpoints outside the certified box are still solved (so the engineer can see the trend) but tagged OUT_OF_CERTIFIED_DOMAIN.
    """
    ir = HybridSystemIR.model_validate(ir_json)
    names = {h.name for h in ir.hardware_vars}
    hw_in = dict(hardware or {})
    unknown = sorted(set(hw_in) - names)
    if unknown:
        raise ValueError(f"BAD_ARGUMENT: unknown hardware variable(s) {', '.join(unknown)}; allowed: {', '.join(sorted(names))}")
    hw: dict[str, float] = nominal_hardware(ir)
    for k, v in hw_in.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(float(v)) == float("inf"):
            raise ValueError(f"BAD_ARGUMENT: hardware '{k}' must be a finite number")
        hw[k] = float(v)
    violations = hardware_domain_violations(ir, hw)
    res = solve_hybrid_point_python(ir, build_inputs(ir, port_inputs(ir, v_prod, mu), hw))
    values = {k: float(f"{v:.9g}") for k, v in res.values.items()} if res.status == "OK" else {}
    return {
        "llm_tokens_used": 0,
        "hybrid_ir_seal": ir.hybrid_ir_seal,
        "domain_status": IN_DOMAIN if not violations else OUT_OF_DOMAIN,
        "violations": violations,
        "solve_status": res.status,
        "failure": res.failure,
        "hardware": {k: float(f"{v:.9g}") for k, v in hw.items()},
        "values": values,
        "constraints": evaluate_constraints(ir, res.values) if res.status == "OK" else [],
        "metabolic_ports": {"v_prod": v_prod, "mu": mu},
    }
