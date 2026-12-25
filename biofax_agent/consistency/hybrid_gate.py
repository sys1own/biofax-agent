"""Hybrid coupled-modeling consistency gates (Layer 4): Level 1-4 plus the coupled-interface infeasibility prover.

Level 1  static: allow-listed domain, exact Q^7 bridge + equation closure, AST symbol closure, non-degenerate hardware box.
Level 2  topology: Tarjan/Kahn wiring is consistent with the coupling mode and the nominal operating point converges.
Level 3  differential parity: 32 hardware points solved by the Python oracle and the compiled Rust runtime must agree.
Level 4  feasibility: some hardware point satisfies every constraint at the certified metabolic operating point, otherwise a
         Z3 QF_NRA minimal unsatisfiable subset (or a sound interval bound) proves *where* the conflict originates.

Everything fails closed: any solver failure is `INCONCLUSIVE_UNVERIFIED`, never a silent pass.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from biofax_agent.composition.hybrid_wiring import (
    HYBRID_SI_UNIT_REGISTRY,
    apply_chassis_guard,
    ast_free_vars,
    ast_to_str,
    bridge_equation,
    verify_contract_q7,
    wire_hybrid_system,
)
from biofax_agent.sandbox.hybrid_z3_worker import run_hybrid_mus
from biofax_agent.schemas.errors import HybridSolverError, HybridUnitMismatchError
from biofax_agent.schemas.hybrid import (
    ALLOWLISTED_HYBRID_DOMAINS,
    HybridCouplingContract,
    HybridInfeasibilityCertificate,
    HybridParityReceipt,
    HybridRootEnclosureReceipt,
    HybridSystemIR,
    InfeasibilityOrigin,
)
from biofax_agent.sim.hybrid_runtime import (
    PointResult,
    build_inputs,
    evaluate_constraints,
    extract_joint_pareto,
    nominal_hardware,
    port_inputs,
    run_hybrid_32pt_parity,
    sample_hardware_box,
    solve_hybrid_point_python,
    typical_scales_from,
)
from biofax_agent.sim.interval_enclosure import run_root_enclosure

FLUX_TOL = 1e-6  # relative width of the certified metabolic flux interval handed to the prover


@dataclass
class GateLevel:
    level: int
    name: str
    passed: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"level": self.level, "name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class HybridGateOutcome:
    status: str  # PASS | INFEASIBLE | INCONCLUSIVE
    levels: list[GateLevel] = field(default_factory=list)
    ir: HybridSystemIR | None = None
    parity: HybridParityReceipt | None = None
    nominal: PointResult | None = None
    nominal_constraints: list[dict[str, Any]] = field(default_factory=list)
    design_hardware: dict[str, float] = field(default_factory=dict)
    design_values: dict[str, float] = field(default_factory=dict)
    design_constraints: list[dict[str, Any]] = field(default_factory=list)
    certificate: HybridInfeasibilityCertificate | None = None
    pareto: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    reason_code: str = ""  # typed fail-closed reason: NO_OBJECTIVE | INCONCLUSIVE_MULTISTABLE | ... ("" = none)
    enclosure: HybridRootEnclosureReceipt | None = None  # Level 3b receipt (sealed 0x49); None for an acyclic system
    chassis_guard: dict[str, Any] | None = None  # G15: what was marked NOT_APPLICABLE for a chassis without a growth model


# -------------------------------------------------------------------------------------------------- level 1
def check_level1(contract: HybridCouplingContract) -> tuple[HybridCouplingContract | None, GateLevel]:
    if contract.domain not in ALLOWLISTED_HYBRID_DOMAINS:
        return None, GateLevel(1, "static", False, f"domain {contract.domain} is not allow-listed")
    if not contract.objectives:  # G4: nothing to rank or size against; the gate and the Pareto sweep both need an objective
        return None, GateLevel(1, "static", False, "NO_OBJECTIVE: the hybrid contract declares no objective, so no coupled design can be ranked or certified")
    try:
        verified = verify_contract_q7(contract)
    except HybridUnitMismatchError as exc:
        return None, GateLevel(1, "static", False, f"{exc.code}: {exc.detail}")
    except ValueError as exc:
        return None, GateLevel(1, "static", False, str(exc))
    n_eq = len(verified.equations)
    return verified, GateLevel(
        1, "static", True,
        f"domain allow-listed; {len(verified.port_bridges)} port bridge(s) and {n_eq} equation(s) close in exact Q^7; "
        f"{len(verified.hardware_vars)} hardware variable(s) with non-degenerate boxes",
    )


# ------------------------------------------------------------------------------------------ interval fallback
Interval = tuple[float, float]


def _imul(a: Interval, b: Interval) -> Interval:
    p = [a[0] * b[0], a[0] * b[1], a[1] * b[0], a[1] * b[1]]
    return min(p), max(p)


def interval_eval(node: dict[str, Any], env: dict[str, Interval]) -> Interval:
    """Sound (monotone / corner) interval evaluation of the closed AST op set; raises ValueError where undefined."""
    op = node["op"]
    if op == "const":
        v = float(node["value"])
        return v, v
    if op == "var":
        return env[node["name"]]
    kids = [interval_eval(k, env) for k in node["args"]]
    if op == "add":
        return sum(k[0] for k in kids), sum(k[1] for k in kids)
    if op == "sub":
        return kids[0][0] - kids[1][1], kids[0][1] - kids[1][0]
    if op == "mul":
        acc = kids[0]
        for k in kids[1:]:
            acc = _imul(acc, k)
        return acc
    if op == "div":
        lo, hi = kids[1]
        if lo <= 0.0 <= hi:
            raise ValueError("interval division by an interval containing zero")
        return _imul(kids[0], (1.0 / hi, 1.0 / lo))
    if op == "neg":
        return -kids[0][1], -kids[0][0]
    if op == "abs":
        lo, hi = kids[0]
        return (0.0 if lo <= 0.0 <= hi else min(abs(lo), abs(hi))), max(abs(lo), abs(hi))
    if op == "min":
        return min(k[0] for k in kids), min(k[1] for k in kids)
    if op == "max":
        return max(k[0] for k in kids), max(k[1] for k in kids)
    if op == "exp":
        return math.exp(kids[0][0]), math.exp(kids[0][1])
    if op == "ln":
        if kids[0][0] <= 0.0:
            raise ValueError("ln of a non-positive interval")
        return math.log(kids[0][0]), math.log(kids[0][1])
    if op == "sqrt":
        if kids[0][0] < 0.0:
            raise ValueError("sqrt of a negative interval")
        return math.sqrt(kids[0][0]), math.sqrt(kids[0][1])
    if op == "asinh":
        return math.asinh(kids[0][0]), math.asinh(kids[0][1])
    if op == "pow":
        e = float(node["args"][1]["value"])
        lo, hi = kids[0]
        if e == int(e) and int(e) % 2 == 0:
            vals = [lo ** e, hi ** e]
            return (0.0 if lo <= 0.0 <= hi else min(vals)), max(vals)
        if lo <= 0.0 and e < 0.0:
            raise ValueError("negative power of an interval containing zero")
        vals = [math.pow(lo, e), math.pow(hi, e)]
        return min(vals), max(vals)
    raise ValueError(f"unsupported op {op}")


def _widen(iv: Interval, rel: float = 1e-9) -> Interval:
    pad = rel * max(abs(iv[0]), abs(iv[1]), 1e-300)
    return iv[0] - pad, iv[1] + pad


def prove_by_intervals(ir: HybridSystemIR, port_iv: dict[str, Interval]) -> HybridInfeasibilityCertificate | None:
    """Acyclic systems only: if any constraint's metric interval lies entirely on the wrong side of its threshold over the whole
    hardware box and the whole certified flux interval, that constraint alone is a sound infeasibility proof."""
    if ir.n_cyclic_sccs:
        return None
    env: dict[str, Interval] = dict(port_iv)
    for p in ir.empirical_priors:
        env[p.name] = (p.lo, p.hi)
    for h in ir.hardware_vars:
        env[h.name] = (h.lo, h.hi)
    try:
        for b in ir.port_bridges:
            env[b.target_engineering_var] = _widen(interval_eval(bridge_equation(b).expr_ast, env))
        for blk in ir.scc_blocks:
            for n in blk.nodes:
                eq = next(e for e in ir.equations if e.target_var == n)
                env[n] = _widen(interval_eval(eq.expr_ast, env))
    except (ValueError, KeyError, OverflowError):
        return None
    for c in ir.constraints:
        lo, hi = env[c.metric_var]
        violated = lo > c.threshold if c.comparator == "<=" else hi < c.threshold
        if violated:
            eq_by = {e.target_var: e for e in ir.equations}
            cone = sorted(ast_free_vars_closure(c.metric_var, eq_by, ir))
            return HybridInfeasibilityCertificate(
                origin=InfeasibilityOrigin.COUPLED_INTERFACE_INFEASIBLE if any(p in cone for p in port_iv) else InfeasibilityOrigin.PROCESS_INFEASIBLE,
                method="INTERVAL_BND", mus_labels=[f"constraint:{c.constraint_id}", *[f"var:{v}" for v in cone]],
                mus_expressions=[f"{c.metric_var} {c.comparator} {c.threshold:g}  but  {c.metric_var} in [{lo:.6g}, {hi:.6g}] over the whole box"],
                detail=f"interval bound: {c.metric_var} stays in [{lo:.6g}, {hi:.6g}] over the hardware box and certified flux interval, "
                       f"violating {c.metric_var} {c.comparator} {c.threshold:g}",
            )
    return None


def ast_free_vars_closure(var: str, eq_by: dict[str, Any], ir: HybridSystemIR) -> set[str]:
    out: set[str] = set()
    todo = [var]
    bridge_t = {b.target_engineering_var: b for b in ir.port_bridges}
    while todo:
        v = todo.pop()
        if v in out:
            continue
        out.add(v)
        if v in eq_by:
            todo.extend(ast_free_vars(eq_by[v].expr_ast))
        elif v in bridge_t:
            todo.append(bridge_t[v].source_model_port)
    return out


# ----------------------------------------------------------------------------------------------- Z3 prover
def _z3_system(ir: HybridSystemIR, port_iv: dict[str, Interval], with_ports_bounded: bool, constraint_filter: Any = None) -> tuple[list[str], list[dict[str, Any]]]:
    names: list[str] = sorted(
        {*(b.source_model_port for b in ir.port_bridges), *(b.target_engineering_var for b in ir.port_bridges),
         *(h.name for h in ir.hardware_vars), *(p.name for p in ir.empirical_priors), *(e.target_var for e in ir.equations)}
    )
    items: list[dict[str, Any]] = []
    for port, (lo, hi) in sorted(port_iv.items()):
        items.append({"label": f"model:{port}_certified_interval", "kind": "range", "var": port,
                      "lo": lo if with_ports_bounded else 0.0, "hi": hi if with_ports_bounded else 1e18})
    for p in ir.empirical_priors:  # refutations hold for EVERY prior value in its declared range, so they never need sign-off
        items.append({"label": f"prior_range:{p.name}", "kind": "range", "var": p.name, "lo": p.lo, "hi": p.hi})
    for h in ir.hardware_vars:
        items.append({"label": f"hardware_box:{h.name}", "kind": "range", "var": h.name, "lo": h.lo, "hi": h.hi})
    for b in ir.port_bridges:
        items.append({"label": f"bridge:{b.bridge_id}", "kind": "eq", "lhs_var": b.target_engineering_var, "rhs": bridge_equation(b).expr_ast})
    for e in ir.equations:
        if e.form == "RESIDUAL":
            items.append({"label": f"equation:{e.target_var}", "kind": "zero", "ast": e.expr_ast})
        else:
            items.append({"label": f"equation:{e.target_var}", "kind": "eq", "lhs_var": e.target_var, "rhs": e.expr_ast})
    for c in ir.constraints:
        if constraint_filter is None or constraint_filter(c):
            items.append({"label": f"constraint:{c.constraint_id}", "kind": "cmp", "ast": {"op": "var", "name": c.metric_var},
                          "comparator": c.comparator, "threshold": c.threshold})
    return names, items


def _label_text(ir: HybridSystemIR, label: str) -> str:
    kind, _, name = label.partition(":")
    if kind == "constraint":
        c = next(x for x in ir.constraints if x.constraint_id == name)
        return f"{c.metric_var} {c.comparator} {c.threshold:g} [{c.unit}] ({c.origin})"
    if kind == "equation":
        e = next(x for x in ir.equations if x.target_var == name)
        return f"{e.target_var} = {ast_to_str(e.expr_ast)}"
    if kind == "bridge":
        b = next(x for x in ir.port_bridges if x.bridge_id == name)
        return f"{b.target_engineering_var} = {ast_to_str(bridge_equation(b).expr_ast)}"
    if kind == "hardware_box":
        h = next(x for x in ir.hardware_vars if x.name == name)
        return f"{h.name} in [{h.lo:g}, {h.hi:g}] {h.unit}"
    if kind == "prior_range":
        p = next(x for x in ir.empirical_priors if x.name == name)
        return f"{p.name} in [{p.lo:g}, {p.hi:g}] {p.unit} (declared range of an empirical prior)"
    if kind == "model":
        return f"{name.replace('_certified_interval', '')} within the certified metabolic flux interval"
    return label.replace(":", " ").replace("_", " ")


def prove_hybrid_infeasibility(ir: HybridSystemIR, v_prod: float, mu: float) -> tuple[HybridInfeasibilityCertificate | None, str, dict[str, float] | None]:
    """Decide the coupled system at the certified metabolic point. Returns (certificate | None, detail, SAT witness | None).

    Origin attribution runs three checks: (a) metabolic interval alone, (b) hardware + process with the load left free,
    (c) the union. UNSAT of (c) with (a) and (b) individually SAT is `COUPLED_INTERFACE_INFEASIBLE`.
    """
    ports = port_inputs(ir, v_prod, mu)
    width = {k: FLUX_TOL * max(1.0, abs(v)) for k, v in ports.items()}
    port_iv: dict[str, Interval] = {k: (max(0.0, v - width[k]) if k == "v_prod" else v, v) for k, v in ports.items()}

    def call(with_ports: bool, cfilter: Any = None) -> dict[str, Any]:
        names, items = _z3_system(ir, port_iv, with_ports, cfilter)
        return run_hybrid_mus(names, items)

    res_model = call(True, lambda c: c.origin == "MODEL")
    if res_model.get("status") == "UNSAT":
        return _cert(ir, InfeasibilityOrigin.MODEL_INFEASIBLE, res_model, "the certified metabolic interval contradicts its own model constraints"), "MODEL_INFEASIBLE", None
    res_proc = call(False)
    if res_proc.get("status") == "UNSAT":
        return _cert(ir, InfeasibilityOrigin.PROCESS_INFEASIBLE, res_proc, "the hardware box and process constraints are contradictory even with the metabolic load left free"), "PROCESS_INFEASIBLE", None
    res_all = call(True)
    st = res_all.get("status")
    if st == "UNSAT":
        if res_model.get("status") != "SAT" or res_proc.get("status") != "SAT":
            return None, f"origin attribution inconclusive (model={res_model.get('status')}, process={res_proc.get('status')})", None
        return _cert(
            ir, InfeasibilityOrigin.COUPLED_INTERFACE_INFEASIBLE, res_all,
            "the certified metabolic flux interval and the hardware / process constraints are each satisfiable alone but have no common point",
        ), "COUPLED_INTERFACE_INFEASIBLE", None
    if st == "SAT":
        return None, "feasible only for other values of the empirical priors (see the Z3 witness); not infeasible, not certifiable", dict(res_all.get("witness") or {})
    if st == "UNENCODABLE":
        iv = prove_by_intervals(ir, port_iv)
        if iv is not None:
            return iv, "COUPLED_INTERFACE_INFEASIBLE (interval bound)", None
        return None, f"{res_all.get('detail', 'unencodable')}; no sound interval bound either", None
    return None, f"Z3 {st}: {res_all.get('detail') or res_all.get('error') or ''}".strip(), None



def _cert(ir: HybridSystemIR, origin: InfeasibilityOrigin, res: dict[str, Any], why: str) -> HybridInfeasibilityCertificate:
    labels = list(res.get("mus_labels", []))
    return HybridInfeasibilityCertificate(
        origin=origin, method="Z3_QF_NRA_MUS", mus_labels=labels, mus_expressions=[_label_text(ir, lb) for lb in labels],
        detail=f"Z3 QF_NRA minimal unsatisfiable subset of {len(labels)} clause(s): {why}.",
    )


# ------------------------------------------------------------------------------------------------- orchestrator
def run_hybrid_consistency_gates(
    contract: HybridCouplingContract,
    bioir_seal: str | None,
    v_prod: float,
    mu: float,
    metabolic_points: list[dict[str, float]] | None = None,
    n_sweep: int = 256,
    has_growth_model: bool = True,
) -> HybridGateOutcome:
    """Levels 1-4 at the certified operating point (mu_min, peak product flux). Never raises for numerical failure.

    `has_growth_model=False` (cell-free chassis, or a pack with no sealed GAM) marks every growth-rate-dependent element NOT_APPLICABLE
    (G15) instead of "proving" a spurious wash-out infeasibility from mu = 0.
    """
    out = HybridGateOutcome(status="INCONCLUSIVE")
    contract, out.chassis_guard = apply_chassis_guard(contract, has_growth_model)
    verified, l1 = check_level1(contract)
    out.levels.append(l1)
    if verified is None:
        if l1.detail.startswith("NO_OBJECTIVE"):
            out.reason_code = "NO_OBJECTIVE"
            out.reason = f"INCONCLUSIVE_UNVERIFIED: {l1.detail}"
        else:
            out.reason = l1.detail
        return out
    if out.chassis_guard is not None:
        l1.detail += (
            f"; chassis has no growth model: NOT_APPLICABLE {', '.join(out.chassis_guard['not_applicable_constraints']) or 'growth-rate terms'} "
            f"(mu = 0 by construction)"
        )
    try:
        ir = wire_hybrid_system(verified, bioir_seal)
    except (ValueError, HybridUnitMismatchError) as exc:
        out.levels.append(GateLevel(2, "topology", False, str(exc)))
        out.reason = str(exc)
        return out
    out.ir = ir
    ports = port_inputs(ir, v_prod, mu)
    nominal = solve_hybrid_point_python(ir, build_inputs(ir, ports))
    out.nominal = nominal
    if nominal.status != "OK":
        out.levels.append(GateLevel(2, "topology", False, f"nominal operating point did not converge ({nominal.failure})"))
        out.reason = f"INCONCLUSIVE_UNVERIFIED: nominal operating point failed closed ({nominal.failure})"
        return out
    typical = typical_scales_from(ir, nominal.values)  # G7: declared typical magnitudes of the tear unknowns (scale-aware FD step + start)
    out.nominal_constraints = evaluate_constraints(ir, nominal.values)
    out.levels.append(GateLevel(
        2, "topology", True,
        f"{len(ir.scc_blocks)} block(s), {ir.n_cyclic_sccs} cyclic SCC(s)"
        + (f" torn at {', '.join(ir.tear_variables)}" if ir.tear_variables else "")
        + f"; nominal point converged (max residual {nominal.max_residual:.1e})",
    ))
    try:
        parity = run_hybrid_32pt_parity(ir, ports, typical_scales=typical)
    except Exception as exc:  # noqa: BLE001 - NativeRuntimeUnavailable and any runtime failure end closed
        out.levels.append(GateLevel(3, "differential parity", False, f"runtime unavailable: {exc}"))
        out.reason = f"INCONCLUSIVE_UNVERIFIED: Rust differential parity could not run ({exc})"
        return out
    out.parity = parity
    out.levels.append(GateLevel(
        3, "differential parity", parity.passed,
        f"{parity.n_points}/{parity.n_points} points, status match {parity.status_match}, max rel err {parity.max_rel_err:.2e} (tol {parity.tolerance:g})",
    ))
    if not parity.passed:
        out.reason = "INCONCLUSIVE_UNVERIFIED: Rust and Python disagree on the coupled solve"
        return out

    # Level 3b (G5 / G12): the Newton solve found *a* root; certify how many the declared state box holds and whether each is stable
    if ir.n_cyclic_sccs > 0:
        try:
            enclosure = run_root_enclosure(ir, ports, typical)
        except Exception as exc:  # noqa: BLE001 - NativeRuntimeUnavailable and any runtime failure end closed
            out.levels.append(GateLevel(3, "root enclosure", False, f"interval enclosure could not run: {exc}"))
            out.reason_code = "ENCLOSURE_UNAVAILABLE"
            out.reason = f"INCONCLUSIVE_UNVERIFIED: interval root enclosure could not run ({exc})"
            return out
        out.enclosure = enclosure
        if enclosure is not None:
            unique = enclosure.status == "UNIQUE_ROOT"
            out.levels.append(GateLevel(
                3, "root enclosure", unique,
                f"{enclosure.status}: {enclosure.detail}; {enclosure.n_points} point(s), {enclosure.n_cyclic_blocks} cyclic block(s), "
                f"stability {enclosure.stability}, Krawczyk budget {enclosure.max_boxes} boxes, Rust==Python {enclosure.python_rust_agree}",
            ))
            if not unique:
                if enclosure.status == "MISMATCH":
                    out.reason_code = "ENCLOSURE_PARITY"
                    out.reason = "INCONCLUSIVE_UNVERIFIED: the Python mirror and the Rust runtime disagree on the root enclosure"
                else:
                    out.reason_code = "INCONCLUSIVE_MULTISTABLE"
                    out.reason = f"INCONCLUSIVE_MULTISTABLE: {enclosure.detail}; a coupled loop that is not certified to have exactly one root is never passed"
                return out

    # Level 4: feasibility sweep at the certified operating point
    feasible: list[tuple[dict[str, float], PointResult, list[dict[str, Any]]]] = []
    for hw in sample_hardware_box(ir, n_sweep, 42):
        r = solve_hybrid_point_python(ir, build_inputs(ir, ports, hw), typical_scales=typical)
        if r.status != "OK":
            continue
        cons = evaluate_constraints(ir, r.values)
        if all(c["satisfied"] for c in cons):
            feasible.append((hw, r, cons))
    if feasible:
        nominal_hw = nominal_hardware(ir)
        span = {h.name: (h.hi - h.lo) or 1.0 for h in ir.hardware_vars}
        feasible.sort(key=lambda t: sum(((t[0][k] - nominal_hw[k]) / span[k]) ** 2 for k in nominal_hw))
        hw, r, cons = feasible[0]
        out.design_hardware, out.design_values, out.design_constraints = hw, r.values, cons
        pts = metabolic_points or [{"v_prod": v_prod, "mu": mu}]
        out.pareto = extract_joint_pareto(ir, pts)
        out.levels.append(GateLevel(
            4, "feasibility", True,
            f"{len(feasible)}/{n_sweep} sampled hardware points satisfy all {len(ir.constraints)} constraint(s); "
            f"{len(out.pareto['points'])} joint Pareto point(s)",
        ))
        out.status = "PASS"
        return out
    cert, detail, witness = prove_hybrid_infeasibility(ir, v_prod, mu)
    if cert is not None:
        out.certificate = cert
        out.levels.append(GateLevel(4, "feasibility", False, f"{cert.origin.value}: {cert.detail}"))
        out.status = "INFEASIBLE"
        out.reason = cert.origin.value
        return out
    if witness is not None:
        hw = {h.name: witness[h.name] for h in ir.hardware_vars if h.name in witness}
        r = solve_hybrid_point_python(ir, build_inputs(ir, ports, hw), typical_scales=typical)
        cons = evaluate_constraints(ir, r.values) if r.status == "OK" else []
        if r.status == "OK" and all(c["satisfied"] for c in cons):
            out.design_hardware, out.design_values, out.design_constraints = hw, r.values, cons
            out.pareto = extract_joint_pareto(ir, metabolic_points or [{"v_prod": v_prod, "mu": mu}])
            out.levels.append(GateLevel(4, "feasibility", True, "Z3 witness confirmed by the Python oracle"))
            out.status = "PASS"
            return out
    out.levels.append(GateLevel(4, "feasibility", False, f"no feasible point found and no proof available: {detail}"))
    out.reason = f"INCONCLUSIVE_UNVERIFIED: {detail}"
    return out


__all__ = [
    "GateLevel", "HybridGateOutcome", "check_level1", "run_hybrid_consistency_gates", "prove_hybrid_infeasibility",
    "prove_by_intervals", "interval_eval", "HybridSolverError", "HYBRID_SI_UNIT_REGISTRY",
]
