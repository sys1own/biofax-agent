"""Hybrid coupled-modeling wiring (Layer 3): exact Q^7 port bridges, a safe JSON-AST evaluator, Tarjan/Kahn wiring.

* Dimensional closure is checked in the frozen exact-rational Q^7 algebra (`BioUnit`, imported read-only): a bridge or an
  equation whose dimensions do not close fails with `HybridUnitMismatchError` (`E_HYBRID_UNIT_MISMATCH`).
* Equations are *data*: a JSON AST over the closed 25-operator `MATH_OP_REGISTRY` (single source, `schemas/math_ops.py`). There is
  no `eval`/`exec`/`sympify` anywhere. Evaluation is a total function (typed `MathDomainError`, never NaN/Inf, never a panic);
  with `escalate_to_arb=True` an *escalatable* failure (overflow, catastrophic cancellation, branch-point proximity, failed
  verify-by-inversion) is retried once in the isolated arbitrary-precision ball oracle and fails closed when it cannot certify.
* The dependency graph over equation targets is condensed with Tarjan SCC + Kahn layering; every cyclic block is torn at
  a greedy feedback vertex set so a Newton/Anderson solve iterates only on the tear variables.
* Five canonical templates (one per allow-listed `HybridDomain`) carry the engineering equations, the hardware box, the
  empirical priors that need explicit sign-off, and the process / interface constraints.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from biofax_agent.composition.tarjan_scc import find_sccs
from biofax_agent.hypo_verify.ir.unit_algebra import UNIT_REGISTRY, BioUnit
from biofax_agent.schemas.errors import (
    HybridConstantOverrideError,
    HybridPortCollisionError,
    HybridScaleMismatchError,
    HybridUnitMismatchError,
    PreflightRefusalError,
)
from biofax_agent.schemas.hybrid import (
    ALLOWLISTED_HYBRID_DOMAINS,
    CouplingMode,
    HybridConstraintSpec,
    HybridCouplingContract,
    HybridDomain,
    HybridEquationSpec,
    HybridObjectiveSpec,
    HybridSccBlock,
    HybridSystemIR,
    HybridVarSpec,
    PortBridgeSpec,
)
from biofax_agent.schemas.math_ops import (
    MATH_OP_REGISTRY,
    MAX_AST_DEPTH,
    ArbEvalRequest,
    AstEvalError,
    MathDomainError,
    MathEscalationInconclusive,
    UnitRule,
)
from biofax_agent.sim import portable_math

# --------------------------------------------------------------------------------------------- Q^7 unit registry
_DIM_ORDER = ("M", "L", "T", "I", "Th", "N", "J")


def _u(**e: int | Fraction) -> BioUnit:
    return BioUnit(tuple(Fraction(e.get(k, 0)) for k in _DIM_ORDER))  # type: ignore[arg-type]


@dataclass(frozen=True)
class HybridUnit:
    """A registered unit: exact rational Q^7 dimension plus the exact positive rational multiplier to coherent SI base units.

    `dim` is what the frozen core's Q^7 algebra can check; `scale` is what it cannot (mmol/gDW/h and mol/kg/s share a dimension but
    differ by exactly 1/3600), so a bridge's numeric multipliers are closed against it in exact rationals (`verify_port_bridge_q7`).
    """

    dim: BioUnit
    scale: Fraction = Fraction(1)


_SCALED: dict[str, Fraction] = {  # every unit not listed here is already coherent SI (scale 1)
    "mmol_gdw_inv_h_inv": Fraction(1, 3600),  # (1e-3 mol) / (1e-3 kg) / (3600 s) = (1/3600) mol kg^-1 s^-1
    "h_inv": Fraction(1, 3600),
    "mol_L_inv": Fraction(1000),  # 1 mol/L = 1000 mol/m^3
    "kJ_mol_inv": Fraction(1000),  # 1 kJ/mol = 1000 J/mol
    "mV": Fraction(1, 1000),
}

_DIM_ONLY: dict[str, BioUnit] = {
    **UNIT_REGISTRY,
    "h_inv": _u(T=-1),
    "s": _u(T=1),
    "s_inv": _u(T=-1),
    "kg": _u(M=1),
    "m": _u(L=1),
    "m2": _u(L=2),
    "m3": _u(L=3),
    "m_inv": _u(L=-1),
    "mol": _u(N=1),
    "A": _u(I=1),
    "A_m_inv2": _u(L=-2, I=1),
    "A_kg_inv": _u(M=-1, I=1),
    "A_m3_mol_inv": _u(L=3, I=1, N=-1),
    "V": _u(M=1, L=2, T=-3, I=-1),
    "ohm_m2": _u(M=1, L=4, T=-3, I=-2),
    "C_mol_inv": _u(T=1, I=1, N=-1),
    "J_mol_inv": _u(M=1, L=2, T=-2, N=-1),
    "J_mol_inv_K_inv": _u(M=1, L=2, T=-2, N=-1, Th=-1),
    "W": _u(M=1, L=2, T=-3),
    "W_m_inv2": _u(M=1, T=-3),
    "W_m_inv3": _u(M=1, L=-1, T=-3),
    "W_m_inv2_K_inv": _u(M=1, T=-3, Th=-1),
    "Pa": _u(M=1, L=-1, T=-2),
    "Pa_s": _u(M=1, L=-1, T=-1),
    "kg_m_inv3": _u(M=1, L=-3),
    "kg_m_inv2": _u(M=1, L=-2),
    "m2_kg_inv": _u(M=-1, L=2),
    "mol_kg_inv_s_inv": _u(M=-1, T=-1, N=1),
    "mol_m_inv3": _u(L=-3, N=1),
    "mol_m_inv3_s_inv": _u(L=-3, T=-1, N=1),
    "mol_m_inv2_s_inv": _u(L=-2, T=-1, N=1),
    "mol_s_inv": _u(T=-1, N=1),
    "m3_s_inv": _u(L=3, T=-1),
    "mol_inv": _u(N=-1),
    "C": _u(T=1, I=1),
    "J_K_inv": _u(M=1, L=2, T=-2, Th=-1),
    "J_s": _u(M=1, L=2, T=-1),
}

HYBRID_SI_UNIT_REGISTRY: dict[str, HybridUnit] = {k: HybridUnit(v, _SCALED.get(k, Fraction(1))) for k, v in _DIM_ONLY.items()}



# ------------------------------------------------------------------------ exact SI-2019 constants (immutable)
@dataclass(frozen=True)
class ExactConstant:
    """An SI-2019 *defined* constant: an exact rational, never a fitted or user-supplied value (`exact_si`)."""

    name: str
    value: Fraction
    unit: str
    exact_si: bool = True


_N_A = Fraction(602214076) * 10**15  # 6.02214076e23 mol^-1 (exact by definition of the mole)
_E_CH = Fraction(1602176634, 10**28)  # 1.602176634e-19 C (exact)
_K_B = Fraction(1380649, 10**29)  # 1.380649e-23 J K^-1 (exact)
_H_PLANCK = Fraction(662607015, 10**42)  # 6.62607015e-34 J s (exact)

EXACT_SI_CONSTANTS: dict[str, ExactConstant] = {
    c.name: c
    for c in (
        ExactConstant("avogadro", _N_A, "mol_inv"),
        ExactConstant("elementary_charge", _E_CH, "C"),
        ExactConstant("boltzmann", _K_B, "J_K_inv"),
        ExactConstant("planck", _H_PLANCK, "J_s"),
        ExactConstant("faraday", _N_A * _E_CH, "C_mol_inv"),  # F = N_A e = 96485.33212331... C mol^-1
        ExactConstant("gas_constant", _N_A * _K_B, "J_mol_inv_K_inv"),  # R = N_A k_B = 8.31446261815324... J mol^-1 K^-1
    )
}
R_GAS = float(EXACT_SI_CONSTANTS["gas_constant"].value)  # J mol^-1 K^-1 (exact SI-2019)
FARADAY = float(EXACT_SI_CONSTANTS["faraday"].value)  # C mol^-1 (exact SI-2019)
MMOL_GDW_H_TO_MOL_KG_S = 1.0 / 3600.0  # (1e-3 mol)/(1e-3 kg)/(3600 s)
FLOAT_REL_TOL = Fraction(1, 10**12)  # a float multiplier stands for a rational: accepted within 1e-12 relative (>> 2^-52)


def unit_dim(name: str) -> BioUnit:
    return unit_spec(name).dim


def unit_spec(name: str) -> HybridUnit:
    try:
        return HYBRID_SI_UNIT_REGISTRY[name]
    except KeyError as exc:
        raise HybridUnitMismatchError(f"unit '{name}' is not in the Q^7 hybrid unit registry") from exc


def unit_scale(name: str) -> Fraction:
    return unit_spec(name).scale


def _fmt_dim(u: BioUnit) -> str:
    parts = [f"{n}^{e}" for n, e in zip(_DIM_ORDER, u.exps) if e != 0]
    return "[" + (" ".join(parts) or "1") + "]"


# ------------------------------------------------------------------------------------------------- AST helpers
AST_OPS = tuple(MATH_OP_REGISTRY)  # the closed op set is the registry: one source of truth for arity, units and domains


def C(value: float, unit: str = "dimensionless") -> dict[str, Any]:
    return {"op": "const", "value": float(value), "unit": unit}


def V(name: str) -> dict[str, Any]:
    return {"op": "var", "name": name}


def _op(name: str, *args: dict[str, Any]) -> dict[str, Any]:
    return {"op": name, "args": list(args)}


def add(*a: dict[str, Any]) -> dict[str, Any]:
    return _op("add", *a)


def sub(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    return _op("sub", a, b)


def mul(*a: dict[str, Any]) -> dict[str, Any]:
    return _op("mul", *a)


def div(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    return _op("div", a, b)


def pw(a: dict[str, Any], e: float) -> dict[str, Any]:
    return _op("pow", a, C(e))


def neg(a: dict[str, Any]) -> dict[str, Any]:
    return _op("neg", a)


def exp_(a: dict[str, Any]) -> dict[str, Any]:
    return _op("exp", a)


def asinh_(a: dict[str, Any]) -> dict[str, Any]:
    return _op("asinh", a)


def unary_op(name: str, a: dict[str, Any]) -> dict[str, Any]:
    """Any one-argument registry operator (`erf`, `thiele_eta`, `lambert_w0`, ...) as an AST node."""
    return _op(name, a)


def _children(node: dict[str, Any]) -> list[dict[str, Any]]:
    args = node.get("args")
    if not isinstance(args, list) or not all(isinstance(a, dict) for a in args):
        raise AstEvalError(f"op '{node.get('op')}' needs an `args` list of AST nodes")
    return args


def ast_validate(node: Any, depth: int = 0) -> None:
    """Structural validation of an AST (closed op set, arity, bounded depth). Raises AstEvalError."""
    if depth > MAX_AST_DEPTH or not isinstance(node, dict):
        raise AstEvalError("AST is not an object or is nested too deeply")
    op = node.get("op")
    if op == "const":
        val = node.get("value")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise AstEvalError("const node needs a finite numeric `value`")
        return
    if op == "var":
        if not isinstance(node.get("name"), str) or not node["name"]:
            raise AstEvalError("var node needs a non-empty `name`")
        return
    spec = MATH_OP_REGISTRY.get(op) if isinstance(op, str) else None
    if spec is None:
        raise AstEvalError(f"unsupported AST op {op!r}; allowed: {', '.join(AST_OPS)}")
    kids = _children(node)
    if not (spec.arity_min <= len(kids) <= spec.arity_max):
        raise AstEvalError(f"op '{op}' needs {spec.arity_min}..{spec.arity_max} args, got {len(kids)}")
    for k in kids:
        ast_validate(k, depth + 1)


def ast_free_vars(node: dict[str, Any]) -> set[str]:
    if node.get("op") == "var":
        return {str(node["name"])}
    out: set[str] = set()
    if node.get("op") != "const":
        for k in _children(node):
            out |= ast_free_vars(k)
    return out


def _escalate_to_arb(node: dict[str, Any], env: dict[str, float], err: MathDomainError) -> float:
    """A3: re-evaluate the *whole* AST with certified ball arithmetic after an escalatable f64 failure. Fails closed."""
    try:
        from biofax_agent.sandbox.arb_worker import arb_certify
    except ImportError as exc:  # the optional oracle is not packaged: INCONCLUSIVE_UNVERIFIED, never a guess
        raise MathEscalationInconclusive(err.op, "the Arb oracle module is unavailable", "ARB_WORKER_UNAVAILABLE") from exc
    res = arb_certify(ArbEvalRequest(ast=node, env={k: float(v) for k, v in env.items()}, mode="value"))
    if res.status == "CERTIFIED" and res.mid_f64 is not None and math.isfinite(res.mid_f64):
        return float(res.mid_f64)
    raise MathEscalationInconclusive(err.op, f"f64 failed ({err.code.value}: {err.detail}); ball oracle {res.status}", res.reason_code or "ARB_PRECISION_EXHAUSTED")


def eval_ast_safe(node: dict[str, Any], env: dict[str, float], escalate_to_arb: bool = False) -> float:
    """Total, closed-form evaluation of a JSON AST (A1/A2). Mirrors `hybrid_eval::eval_math_ast` in Rust op for op.

    Default: plain f64 semantics (typed `MathDomainError` on any failure). With `escalate_to_arb=True` catastrophic cancellation
    (condition number > 1e10) is also detected, and an *escalatable* failure is certified once in the isolated Arb ball oracle
    (A3); an untriggered evaluation never spawns a subprocess (0 ms Arb overhead).
    """
    try:
        return portable_math.eval_math_ast(node, env, check_cancellation=escalate_to_arb)
    except portable_math.MathEvalError as exc:
        err = MathDomainError(exc.code, exc.op, exc.detail, escalatable=exc.escalatable)
        if escalate_to_arb and err.escalatable:
            return _escalate_to_arb(node, env, err)
        raise err from exc


def ast_to_str(node: dict[str, Any]) -> str:
    """Compact infix rendering used in sealed proof text (never parsed back)."""
    op = node.get("op")
    if op == "const":
        return f"{float(node['value']):g}"
    if op == "var":
        return str(node["name"])
    kids = [ast_to_str(k) for k in _children(node)]
    sym = {"add": " + ", "sub": " - ", "mul": " * ", "div": " / "}
    if op in sym:
        return "(" + sym[op].join(kids) + ")"
    if op == "pow":
        return f"({kids[0]})^({kids[1]})"
    return f"{op}(" + ", ".join(kids) + ")"


def _exact_exponent(value: float) -> Fraction:
    frac = Fraction(value).limit_denominator(1000)
    if float(frac) != value:
        raise HybridUnitMismatchError(f"pow exponent {value!r} is not an exact small rational; dimensions cannot be tracked")
    return frac


def ast_dim(node: dict[str, Any], dims: dict[str, BioUnit]) -> BioUnit:
    """Exact Q^7 dimension of an AST under `dims` (variable -> dimension), driven by the registry's unit rules.

    Raises HybridUnitMismatchError on any mismatch (`E_HYBRID_UNIT_MISMATCH`)."""
    op = node.get("op")
    spec = MATH_OP_REGISTRY.get(op) if isinstance(op, str) else None
    if spec is None:
        raise HybridUnitMismatchError(f"unsupported AST op {op!r}")
    rule = spec.unit_rule
    if op == "const":
        return unit_dim(str(node.get("unit", "dimensionless")))
    if op == "var":
        name = str(node["name"])
        if name not in dims:
            raise HybridUnitMismatchError(f"variable '{name}' has no declared unit")
        return dims[name]
    kids = _children(node)
    one = unit_dim("dimensionless")
    if rule == UnitRule.HOMOGENEOUS_INPUTS:  # add / sub / min / max / hypot
        ds = [ast_dim(k, dims) for k in kids]
        for d in ds[1:]:
            if d != ds[0]:
                raise HybridUnitMismatchError(f"'{op}' mixes incompatible dimensions {_fmt_dim(ds[0])} and {_fmt_dim(d)}")
        return ds[0]
    if rule == UnitRule.MULTIPLICATIVE:
        d = one
        for k in kids:
            d = d * ast_dim(k, dims)
        return d
    if rule == UnitRule.DIVISIVE:
        return ast_dim(kids[0], dims) / ast_dim(kids[1], dims)
    if rule == UnitRule.UNARY_PRESERVE:  # neg / abs
        return ast_dim(kids[0], dims)
    if rule == UnitRule.POWER_RULE:
        base = ast_dim(kids[0], dims)
        exp_dim = ast_dim(kids[1], dims)
        if exp_dim != one:
            raise HybridUnitMismatchError(f"'pow' needs a dimensionless exponent, got {_fmt_dim(exp_dim)}")
        if base == one:
            return one  # a dimensionless base keeps the result dimensionless for any (dimensionless) exponent expression
        if kids[1].get("op") != "const":
            raise HybridUnitMismatchError("pow of a dimensional base needs a constant exponent so the result dimension is exact")
        e = _exact_exponent(float(kids[1]["value"]))
        return BioUnit(tuple(x * e for x in base.exps))  # type: ignore[arg-type]
    if rule == UnitRule.SQRT_RULE:
        base = ast_dim(kids[0], dims)
        return BioUnit(tuple(x / 2 for x in base.exps))  # type: ignore[arg-type]
    if rule == UnitRule.DIMENSIONLESS_INPUTS:  # exp / ln / asinh / expm1 / log1p / logsumexp / acosh / atanh / erf / erfc / thiele_eta / lambert_w0
        for k in kids:
            d = ast_dim(k, dims)
            if d != one:
                raise HybridUnitMismatchError(f"'{op}' needs a dimensionless argument, got {_fmt_dim(d)}")
        return one
    raise HybridUnitMismatchError(f"unsupported AST op {op!r}")


# ------------------------------------------------------------------------------------------ port bridge (Q^7)
def verify_port_bridge_q7(bridge: PortBridgeSpec) -> PortBridgeSpec:
    """dim(source) * prod(dim(factor_k)) must equal dim(target) exactly; returns a copy marked VERIFIED_Q7, else fails closed."""
    src, tgt = unit_dim(bridge.source_unit), unit_dim(bridge.target_unit)
    dim_out = src
    for name, mult, unit in bridge.conversion_factors:
        if not math.isfinite(mult) or mult == 0.0:
            raise HybridUnitMismatchError(f"conversion factor '{name}' must be finite and non-zero (got {mult!r})", bridge.bridge_id)
        dim_out = dim_out * unit_dim(unit)
    if not math.isfinite(bridge.offset):
        raise HybridUnitMismatchError("bridge offset must be finite", bridge.bridge_id)
    if dim_out != tgt:
        raise HybridUnitMismatchError(
            f"bridge '{bridge.bridge_id}': {bridge.source_unit} {_fmt_dim(src)} "
            f"x factors -> {_fmt_dim(dim_out)} does not equal target {bridge.target_unit} {_fmt_dim(tgt)}",
            bridge.bridge_id,
        )
    _verify_exact_constants(bridge)
    _verify_scale_closure(bridge)
    return bridge.model_copy(update={"proof_status": "VERIFIED_Q7"})


def _rel_close(value: Fraction, expected: Fraction) -> bool:
    return abs(value - expected) <= FLOAT_REL_TOL * abs(expected)


def _verify_exact_constants(bridge: PortBridgeSpec) -> None:
    """A factor carrying the name of an SI-2019 exact constant must *be* that constant (`faraday = 1.0` is refused)."""
    for name, mult, unit in bridge.conversion_factors:
        const = EXACT_SI_CONSTANTS.get(name)
        if const is None:
            continue
        if unit != const.unit or not _rel_close(Fraction(mult), const.value):
            raise HybridConstantOverrideError(
                f"bridge '{bridge.bridge_id}': factor '{name}' = {mult!r} [{unit}] is not the exact SI-2019 constant "
                f"{float(const.value)!r} [{const.unit}]; defined constants cannot be overridden",
                bridge.bridge_id,
            )


_MAX_PURE_NUMBER_FACTORS = 16


def _verify_scale_closure(bridge: PortBridgeSpec) -> None:
    """Exact-rational *scale* closure: dimensions alone cannot tell x3600 from /3600.

    Runtime semantics are `target = source * prod(m_k)`. Physically `SI(target) = SI(source) * prod(SI of the physical factors)`,
    so the unit-conversion part of the multipliers must equal `scale_src / scale_tgt * prod(scale of every dimensional factor)`
    (all in exact rationals). A factor with a unit other than `dimensionless` is a physical quantity (its scale enters the right
    side); `dimensionless` factors are either pure physical counts (e.g. 2 electrons) or the unit-conversion itself, so some subset of
    them must multiply to the required conversion exactly; the rest are the counts. No subset => `E_HYBRID_SCALE_MISMATCH`."""
    required = unit_scale(bridge.source_unit) / unit_scale(bridge.target_unit)
    pure: list[Fraction] = []
    for _name, mult, unit in bridge.conversion_factors:
        if unit == "dimensionless":
            pure.append(Fraction(mult))
        else:
            required *= unit_scale(unit)
    if len(pure) > _MAX_PURE_NUMBER_FACTORS:
        raise HybridScaleMismatchError(
            f"bridge '{bridge.bridge_id}': more than {_MAX_PURE_NUMBER_FACTORS} dimensionless factors; cannot close the unit scale", bridge.bridge_id
        )
    for mask in range(1 << len(pure)):
        prod = Fraction(1)
        for i, m in enumerate(pure):
            if mask >> i & 1:
                prod *= m
        if _rel_close(prod, required):
            return
    raise HybridScaleMismatchError(
        f"bridge '{bridge.bridge_id}': {bridge.source_unit} (x{unit_scale(bridge.source_unit)}) -> {bridge.target_unit} "
        f"(x{unit_scale(bridge.target_unit)}) closes in dimension but not in scale: the unit-conversion multipliers must multiply to "
        f"exactly {required} (= {float(required):.12g}); declared dimensionless factors "
        f"{[f'{n}={m!r}' for n, m, u in bridge.conversion_factors if u == 'dimensionless']} contain no such product "
        f"(a x3600 where /3600 is meant fails here)",
        bridge.bridge_id,
    )


def bridge_factor(bridge: PortBridgeSpec) -> float:
    f = 1.0
    for _name, mult, _unit in bridge.conversion_factors:
        f *= float(mult)
    return f


def bridge_equation(bridge: PortBridgeSpec) -> HybridEquationSpec:
    """A bridge as an explicit equation `target = source * prod(multipliers) + offset` (evaluated by Python *and* Rust)."""
    terms = [V(bridge.source_model_port)] + [C(m, u) for _n, m, u in bridge.conversion_factors]
    body = mul(*terms) if len(terms) > 1 else terms[0]
    if bridge.offset != 0.0:
        body = add(body, C(bridge.offset, bridge.target_unit))
    return HybridEquationSpec(
        eq_id=f"bridge::{bridge.bridge_id}", target_var=bridge.target_engineering_var, target_unit=bridge.target_unit,
        expr_ast=body, form="EXPLICIT", domain_equation_label=f"port bridge {bridge.source_model_port} -> {bridge.target_engineering_var}",
    )


# ------------------------------------------------------------------------------------------ chassis guard (G15)
GROWTH_PORT = "mu"  # the specific growth rate port: only a chassis with a sealed growth model (GAM) can export it


def apply_chassis_guard(contract: HybridCouplingContract, has_growth_model: bool) -> tuple[HybridCouplingContract, dict[str, Any] | None]:
    """Remove every growth-rate-dependent element when the chassis has no growth model (cell-free, or a pack without GAM).

    A chassis that does not grow exports mu = 0 by construction, so a wash-out margin `mu - D >= 0` is not "infeasible": it is
    *not applicable* (nothing can wash out). The guard drops each bridge reading the `mu` port and, transitively, every equation,
    constraint and objective whose value depends on it, and returns a record of exactly what was marked NOT_APPLICABLE so the
    verdict stays auditable. Growing chassis (and contracts without a `mu` bridge) are returned unchanged.
    """
    if has_growth_model:
        return contract, None
    dead_bridges = [b for b in contract.port_bridges if b.source_model_port == GROWTH_PORT]
    if not dead_bridges:
        return contract, None
    dead_vars = {b.target_engineering_var for b in dead_bridges}
    dead_eqs: list[HybridEquationSpec] = []
    changed = True
    while changed:  # transitive closure over the equation dependency graph
        changed = False
        for eq in contract.equations:
            if eq.target_var not in dead_vars and ast_free_vars(eq.expr_ast) & dead_vars:
                dead_vars.add(eq.target_var)
                dead_eqs.append(eq)
                changed = True
    dead_cons = [c for c in contract.constraints if c.metric_var in dead_vars]
    dead_objs = [o for o in contract.objectives if o.metric_var in dead_vars]
    kept = contract.model_copy(update={
        "port_bridges": tuple(b for b in contract.port_bridges if b not in dead_bridges),
        "equations": tuple(e for e in contract.equations if e not in dead_eqs),
        "constraints": tuple(c for c in contract.constraints if c not in dead_cons),
        "objectives": tuple(o for o in contract.objectives if o not in dead_objs),
        "contract_seal": None,
    })
    kept = kept.sealed()
    record = {
        "status": "NOT_APPLICABLE", "reason": "chassis has no sealed growth model (mu = 0 by construction): wash-out margins do not apply",
        "port": GROWTH_PORT, "removed_bridges": [b.bridge_id for b in dead_bridges], "removed_equations": [e.target_var for e in dead_eqs],
        "not_applicable_constraints": [c.constraint_id for c in dead_cons], "removed_objectives": [o.objective_id for o in dead_objs],
        "guarded_contract_seal": kept.contract_seal,
    }
    return kept, record


# ------------------------------------------------------------------------------------------ dimension context
def contract_dims(contract: HybridCouplingContract | HybridSystemIR, include_ports: bool = True) -> dict[str, BioUnit]:
    dims: dict[str, BioUnit] = {}
    if include_ports:
        for b in contract.port_bridges:
            dims.setdefault(b.source_model_port, unit_dim(b.source_unit))
    for b in contract.port_bridges:
        dims[b.target_engineering_var] = unit_dim(b.target_unit)
    for hv in (*contract.hardware_vars, *contract.empirical_priors):
        dims[hv.name] = unit_dim(hv.unit)
    for eq in contract.equations:
        dims[eq.target_var] = unit_dim(eq.target_unit)
    return dims


def verify_contract_q7(contract: HybridCouplingContract) -> HybridCouplingContract:
    """Verify every bridge and every equation in exact Q^7. Returns the contract with bridges marked VERIFIED_Q7."""
    names: set[str] = set()
    for hv in (*contract.hardware_vars, *contract.empirical_priors):
        unit_dim(hv.unit)
        if not (math.isfinite(hv.lo) and math.isfinite(hv.hi) and hv.lo < hv.hi):
            raise ValueError(f"hardware variable '{hv.name}' needs finite lo < hi")
        if not (hv.lo <= hv.default_value <= hv.hi):
            raise ValueError(f"hardware variable '{hv.name}' default {hv.default_value} is outside [{hv.lo}, {hv.hi}]")
        if hv.name in names:
            raise ValueError(f"duplicate variable name '{hv.name}'")
        names.add(hv.name)
    bridges = tuple(verify_port_bridge_q7(b) for b in contract.port_bridges)
    # G3: a metabolic source port (`v_prod`, `mu`) is *owned* by the certified cell model. Nothing on the engineering side may
    # define, overwrite or shadow it, otherwise the solve silently replaces the certified LP flux (stale port, wrong origin).
    ports = {b.source_model_port for b in bridges}
    for what, clash in (
        ("hardware / prior variable", sorted(ports & names)),
        ("port-bridge target", sorted(ports & {b.target_engineering_var for b in bridges})),
        ("equation target", sorted(ports & {e.target_var for e in contract.equations})),
    ):
        if clash:
            raise HybridPortCollisionError(
                f"{what} '{clash[0]}' collides with the metabolic source port of the same name; the certified cell model owns "
                f"'{clash[0]}' (it would be defined more than once). Rename the engineering variable.",
                bridges[0].bridge_id if bridges else "",
            )
    dims = contract_dims(contract)
    targets: set[str] = {b.target_engineering_var for b in bridges}
    for eq in contract.equations:
        ast_validate(eq.expr_ast)
        if eq.target_var in targets or eq.target_var in names:
            raise ValueError(f"variable '{eq.target_var}' is defined more than once")
        targets.add(eq.target_var)
        d = ast_dim(eq.expr_ast, dims)
        if d != unit_dim(eq.target_unit):
            raise HybridUnitMismatchError(
                f"equation '{eq.eq_id}': right-hand side is {_fmt_dim(d)} but target '{eq.target_var}' is "
                f"{eq.target_unit} {_fmt_dim(unit_dim(eq.target_unit))}"
            )
    known = set(dims)
    for o in contract.objectives:
        if o.metric_var not in known:
            raise ValueError(f"objective '{o.objective_id}' references unknown variable '{o.metric_var}'")
        if unit_dim(o.unit) != dims[o.metric_var]:
            raise HybridUnitMismatchError(f"objective '{o.objective_id}' unit {o.unit} does not match '{o.metric_var}'")
    for c in contract.constraints:
        if c.metric_var not in known:
            raise ValueError(f"constraint '{c.constraint_id}' references unknown variable '{c.metric_var}'")
        if unit_dim(c.unit) != dims[c.metric_var]:
            raise HybridUnitMismatchError(f"constraint '{c.constraint_id}' unit {c.unit} does not match '{c.metric_var}'")
        if not math.isfinite(c.threshold):
            raise ValueError(f"constraint '{c.constraint_id}' threshold must be finite")
    return contract.model_copy(update={"port_bridges": bridges})


# ----------------------------------------------------------------------------------------------- SCC wiring
def _greedy_tear(nodes: list[str], deps: dict[str, set[str]]) -> list[str]:
    """Greedy feedback vertex set: repeatedly tear the node that feeds the most nodes of a cyclic block (ties -> largest name)."""
    tears: list[str] = []
    remaining = set(nodes)
    while True:
        graph = {n: sorted(d for d in deps[n] if d in remaining) for n in remaining}
        cyc = [c for c in find_sccs(graph) if len(c) > 1 or c[0] in graph[c[0]]]
        if not cyc:
            return sorted(tears)
        comp = cyc[0]
        indeg = {n: sum(1 for m in comp if n in deps[m]) for n in comp}
        pick = max(comp, key=lambda n: (indeg[n], n))
        tears.append(pick)
        remaining.discard(pick)


def _topo(nodes: list[str], deps: dict[str, set[str]]) -> list[str]:
    left, order = set(nodes), []
    while left:
        ready = sorted(n for n in left if not (deps[n] & left))
        if not ready:
            raise ValueError("internal: residual cycle after tearing")
        order.append(ready[0])
        left.discard(ready[0])
    return order


def wire_hybrid_system(contract: HybridCouplingContract, bioir_seal: str | None = None) -> HybridSystemIR:
    """Q^7-verify, Tarjan-condense, Kahn-layer and tear the contract; returns the sealed (0x41) `HybridSystemIR`."""
    verified = verify_contract_q7(contract)
    eq_by_target = {e.target_var: e for e in verified.equations}
    inputs = {b.source_model_port for b in verified.port_bridges} | {b.target_engineering_var for b in verified.port_bridges}
    inputs |= {hv.name for hv in (*verified.hardware_vars, *verified.empirical_priors)}
    deps: dict[str, set[str]] = {}
    for t, eq in eq_by_target.items():
        free = ast_free_vars(eq.expr_ast)
        unknown = free - set(eq_by_target) - inputs
        if unknown:
            raise ValueError(f"equation '{eq.eq_id}' uses undefined variable(s): {', '.join(sorted(unknown))}")
        deps[t] = (free & set(eq_by_target))
    graph = {t: sorted(d) for t, d in deps.items()}
    comps = find_sccs(graph)  # dependencies are emitted before their dependents
    comp_of = {n: i for i, comp in enumerate(comps) for n in comp}
    layer: dict[int, int] = {}
    for i, comp in enumerate(comps):  # `comps` is already in dependency order
        ext = {comp_of[d] for n in comp for d in deps[n] if comp_of[d] != i}
        layer[i] = 0 if not ext else 1 + max(layer[j] for j in ext)
    order = sorted(range(len(comps)), key=lambda i: (layer[i], comps[i][0]))
    blocks: list[HybridSccBlock] = []
    tear_vars: list[str] = []
    for bi, i in enumerate(order):
        nodes = comps[i]
        cyclic = len(nodes) > 1 or nodes[0] in deps[nodes[0]]
        tear_edges: tuple[tuple[str, str], ...] = ()
        if cyclic:
            if any(eq_by_target[n].form == "RESIDUAL" for n in nodes):
                tears = sorted(nodes)  # implicit equations cannot be evaluated sequentially: iterate on every node
            else:
                tears = _greedy_tear(nodes, deps)
            tear_vars.extend(tears)
            tear_edges = tuple(sorted((d, t) for t in tears for d in deps[t] if d in nodes))
        blocks.append(
            HybridSccBlock(
                block_id=f"blk_{bi}", kahn_layer=layer[i], nodes=tuple(nodes), is_cyclic_scc=cyclic, tear_edges=tear_edges,
                solver_strategy="DEUFLHARD_NEWTON_ANDERSON" if cyclic else "SEQUENTIAL_EVAL",
            )
        )
    if verified.coupling_mode == CouplingMode.DOWNSTREAM_SIZING and any(b.is_cyclic_scc for b in blocks):
        raise ValueError("DOWNSTREAM_SIZING contracts must be acyclic; use BIDIRECTIONAL_FEEDBACK for a feedback loop")
    if verified.coupling_mode == CouplingMode.BIDIRECTIONAL_FEEDBACK and not any(b.is_cyclic_scc for b in blocks):
        raise ValueError("BIDIRECTIONAL_FEEDBACK contracts need at least one cyclic block (no feedback loop was found)")
    ir = HybridSystemIR(
        bioir_seal=bioir_seal, contract_seal=verified.compute_seal(), domain=verified.domain, coupling_mode=verified.coupling_mode,
        port_bridges=verified.port_bridges, equations=verified.equations, hardware_vars=verified.hardware_vars,
        empirical_priors=verified.empirical_priors, objectives=verified.objectives, constraints=verified.constraints,
        scc_blocks=tuple(blocks), tear_variables=tuple(sorted(tear_vars)),
    )
    return ir.sealed()


def runtime_blocks(ir: HybridSystemIR) -> list[dict[str, Any]]:
    """Blocks in evaluation order, with the tear / sequential-order split the Python oracle and the Rust runtime both consume.

    Bridge equations are acyclic singletons evaluated first; the IR's own blocks follow in Kahn order.
    """
    eq_by_target = {e.target_var: e for e in ir.equations}
    deps = {t: ast_free_vars(e.expr_ast) & set(eq_by_target) for t, e in eq_by_target.items()}
    out: list[dict[str, Any]] = [
        {"nodes": [b.target_engineering_var], "cyclic": False, "tear": [], "order": []} for b in ir.port_bridges
    ]
    for blk in ir.scc_blocks:
        if not blk.is_cyclic_scc:
            out.append({"nodes": list(blk.nodes), "cyclic": False, "tear": [], "order": []})
            continue
        nodes = list(blk.nodes)
        tears = sorted({t for _d, t in blk.tear_edges}) or sorted(nodes)
        rest = [n for n in nodes if n not in tears]
        order = _topo(rest, {n: deps[n] & set(rest) for n in rest})
        out.append({"nodes": nodes, "cyclic": True, "tear": tears, "order": order})
    return out


def runtime_equations(ir: HybridSystemIR, typical_scales: dict[str, float] | None = None) -> list[dict[str, Any]]:
    """Every equation (bridges first) in the JSON shape consumed by both runtimes.

    `typical_scales` (target -> declared typical magnitude) is emitted as `typical_scale` only for the targets that have one: it sets
    the scale-aware finite-difference step *and the initial guess* of the SCC Newton solve in both runtimes (G7); absent means the legacy 1."""
    eqs = [bridge_equation(b) for b in ir.port_bridges] + list(ir.equations)
    out: list[dict[str, Any]] = []
    for e in eqs:
        rec: dict[str, Any] = {"target": e.target_var, "form": e.form, "expr": e.expr_ast, "guess": 1.0}
        ts = (typical_scales or {}).get(e.target_var)
        if ts is not None and math.isfinite(ts) and ts > 0.0:
            rec["typical_scale"] = float(ts)
            rec["guess"] = float(ts)  # unit-invariant start: the nominal magnitude in *this* unit system, not a literal 1.0
        out.append(rec)
    return out


# ------------------------------------------------------------------------------------------ domain templates
_V_PROD_SI = PortBridgeSpec(
    bridge_id="br_v_prod_si", source_model_port="v_prod", source_unit="mmol_gdw_inv_h_inv",
    target_engineering_var="v_prod_mol_kg_s", target_unit="mol_kg_inv_s_inv",
    conversion_factors=(("mmol_gdw_h_to_mol_kg_s", MMOL_GDW_H_TO_MOL_KG_S, "dimensionless"),),
)


def _hv(name: str, unit: str, lo: float, hi: float, default: float, desc: str, prior: bool = False) -> HybridVarSpec:
    return HybridVarSpec(
        name=name, unit=unit, lo=lo, hi=hi, default_value=default, is_empirical_prior=prior,
        prior_source_tier="HYBRID_EMPIRICAL_PRIOR" if prior else "USER_LOCKED", description=desc,
    )


def _eq(target: str, unit: str, ast: dict[str, Any], label: str) -> HybridEquationSpec:
    return HybridEquationSpec(eq_id=f"eq_{target}", target_var=target, target_unit=unit, expr_ast=ast, form="EXPLICIT", domain_equation_label=label)


def _bioreactor() -> HybridCouplingContract:
    return HybridCouplingContract(
        domain=HybridDomain.BIOREACTOR_TRANSPORT, coupling_mode=CouplingMode.DOWNSTREAM_SIZING, port_bridges=(_V_PROD_SI,),
        hardware_vars=(
            _hv("V_reactor_m3", "m3", 0.5, 20.0, 2.0, "working volume"),
            _hv("X_biomass_kg_m3", "kg_m_inv3", 2.0, 50.0, 5.0, "biomass concentration"),
            _hv("C_L_mol_m3", "mol_m_inv3", 0.02, 0.15, 0.06, "dissolved-oxygen setpoint"),
            _hv("dT_cool_K", "K", 3.0, 25.0, 10.0, "culture-to-coolant approach temperature"),
        ),
        empirical_priors=(
            _hv("y_O2_mol_mol", "dimensionless", 1.0, 3.0, 1.5, "mol O2 consumed per mol product-flux equivalent", True),
            _hv("q_O2_J_mol", "J_mol_inv", 4.0e5, 5.0e5, 4.6e5, "metabolic heat released per mol O2", True),
            _hv("U_jacket_W_m2_K", "W_m_inv2_K_inv", 300.0, 1500.0, 800.0, "jacket overall heat-transfer coefficient", True),
            _hv("C_sat_mol_m3", "mol_m_inv3", 0.15, 0.25, 0.21, "oxygen saturation concentration", True),
        ),
        equations=(
            _eq("OUR_mol_m3_s", "mol_m_inv3_s_inv", mul(V("v_prod_mol_kg_s"), V("X_biomass_kg_m3"), V("y_O2_mol_mol")), "oxygen uptake rate = q_p * X * Y_O2"),
            _eq("k_L_a_s_inv", "s_inv", div(V("OUR_mol_m3_s"), sub(V("C_sat_mol_m3"), V("C_L_mol_m3"))), "kLa = OUR / (C* - C_L)"),
            _eq("Q_metabolic_W", "W", mul(V("OUR_mol_m3_s"), V("V_reactor_m3"), V("q_O2_J_mol")), "metabolic heat = OUR * V * q_O2"),
            _eq("A_jacket_m2", "m2", div(V("Q_metabolic_W"), mul(V("U_jacket_W_m2_K"), V("dT_cool_K"))), "jacket area = Q / (U * dT)"),
        ),
        objectives=(
            HybridObjectiveSpec(objective_id="min_A_jacket", metric_var="A_jacket_m2", direction="MINIMIZE", unit="m2"),
            HybridObjectiveSpec(objective_id="min_kLa", metric_var="k_L_a_s_inv", direction="MINIMIZE", unit="s_inv"),
        ),
        constraints=(
            HybridConstraintSpec(constraint_id="kLa_max_s_inv", metric_var="k_L_a_s_inv", comparator="<=", threshold=0.2, unit="s_inv", origin="PROCESS"),
            HybridConstraintSpec(constraint_id="A_jacket_max_m2", metric_var="A_jacket_m2", comparator="<=", threshold=10.0, unit="m2", origin="INTERFACE"),
        ),
    )


def _electrochemical() -> HybridCouplingContract:
    k_rt = div(mul(C(R_GAS, "J_mol_inv_K_inv"), V("T_CELL_K")), mul(C(0.5), C(FARADAY, "C_mol_inv")))
    return HybridCouplingContract(
        domain=HybridDomain.ELECTROCHEMICAL_CELL, coupling_mode=CouplingMode.BIDIRECTIONAL_FEEDBACK,
        port_bridges=(
            _V_PROD_SI,
            PortBridgeSpec(
                bridge_id="br_i_spec", source_model_port="v_prod", source_unit="mmol_gdw_inv_h_inv",
                target_engineering_var="i_spec_A_kg", target_unit="A_kg_inv",
                conversion_factors=(
                    ("faraday", FARADAY, "C_mol_inv"), ("electrons_per_product", 2.0, "dimensionless"),
                    ("mmol_gdw_h_to_mol_kg_s", MMOL_GDW_H_TO_MOL_KG_S, "dimensionless"),
                ),
            ),
        ),
        hardware_vars=(
            _hv("E_APPLIED_V", "V", 0.8, 3.0, 1.6, "applied cell voltage"),
            _hv("T_CELL_K", "K", 290.0, 330.0, 310.0, "cell temperature"),
            _hv("biomass_areal_kg_m2", "kg_m_inv2", 0.005, 0.2, 0.05, "electrode biomass loading"),
        ),
        empirical_priors=(
            _hv("j0_A_m2", "A_m_inv2", 0.01, 10.0, 0.5, "exchange current density", True),
            _hv("R_ohm_m2", "ohm_m2", 0.002, 0.2, 0.02, "area-specific ohmic resistance", True),
        ),
        equations=(
            _eq("j_base_A_m2", "A_m_inv2", mul(V("i_spec_A_kg"), V("biomass_areal_kg_m2")), "metabolic electron supply per electrode area"),
            _eq("eta_V", "V", mul(k_rt, asinh_(div(V("j_cell_A_m2"), mul(C(2.0), V("j0_A_m2"))))), "Butler-Volmer overpotential (inverse form)"),
            _eq("j_cell_A_m2", "A_m_inv2", div(sub(sub(V("E_APPLIED_V"), C(1.0, "V")), V("eta_V")), V("R_ohm_m2")), "ohmic balance: E = E_rev + eta + j*R"),
            _eq("V_cell_V", "V", add(C(1.0, "V"), V("eta_V"), mul(V("j_cell_A_m2"), V("R_ohm_m2"))), "cell voltage = E_rev + eta + j*R"),
            _eq("E_spec_J_mol", "J_mol_inv", mul(C(2.0), C(FARADAY, "C_mol_inv"), V("V_cell_V")), "specific electrical energy = z F V"),
            _eq("j_margin_A_m2", "A_m_inv2", sub(V("j_base_A_m2"), V("j_cell_A_m2")), "supply margin = j_base - j_cell"),
        ),
        objectives=(
            HybridObjectiveSpec(objective_id="max_j_cell", metric_var="j_cell_A_m2", direction="MAXIMIZE", unit="A_m_inv2"),
            HybridObjectiveSpec(objective_id="min_E_spec", metric_var="E_spec_J_mol", direction="MINIMIZE", unit="J_mol_inv"),
        ),
        constraints=(
            HybridConstraintSpec(constraint_id="V_cell_max_V", metric_var="V_cell_V", comparator="<=", threshold=2.2, unit="V", origin="PROCESS"),
            HybridConstraintSpec(constraint_id="j_supply_margin_min", metric_var="j_margin_A_m2", comparator=">=", threshold=0.0, unit="A_m_inv2", origin="INTERFACE"),
        ),
    )


def _photoreactor() -> HybridCouplingContract:
    return HybridCouplingContract(
        domain=HybridDomain.PHOTOREACTOR_OPTICS, coupling_mode=CouplingMode.DOWNSTREAM_SIZING, port_bridges=(_V_PROD_SI,),
        hardware_vars=(
            _hv("L_depth_m", "m", 0.01, 0.3, 0.02, "optical path (culture depth)"),
            _hv("X_biomass_kg_m3", "kg_m_inv3", 0.5, 30.0, 2.0, "biomass concentration"),
        ),
        empirical_priors=(
            _hv("eps_ext_m2_kg", "m2_kg_inv", 5.0, 80.0, 25.0, "specific light extinction coefficient", True),
            _hv("n_photon_mol_mol", "dimensionless", 4.0, 20.0, 8.0, "photons required per mol product", True),
            _hv("eta_led", "dimensionless", 0.2, 0.6, 0.4, "LED wall-plug efficiency", True),
        ),
        equations=(
            _eq("r_prod_mol_m3_s", "mol_m_inv3_s_inv", mul(V("v_prod_mol_kg_s"), V("X_biomass_kg_m3")), "volumetric production rate"),
            _eq("tau_opt", "dimensionless", mul(V("eps_ext_m2_kg"), V("X_biomass_kg_m3"), V("L_depth_m")), "optical depth (Beer-Lambert)"),
            _eq("f_abs", "dimensionless", sub(C(1.0), exp_(neg(V("tau_opt")))), "absorbed fraction = 1 - exp(-tau)"),
            _eq("PFD_demand_mol_m2_s", "mol_m_inv2_s_inv", mul(V("r_prod_mol_m3_s"), V("L_depth_m"), V("n_photon_mol_mol")), "photon demand per illuminated area"),
            _eq("PFD_surface_mol_m2_s", "mol_m_inv2_s_inv", div(V("PFD_demand_mol_m2_s"), V("f_abs")), "surface photon flux = demand / absorbed fraction"),
            _eq("P_elec_W_m2", "W_m_inv2", div(mul(V("PFD_surface_mol_m2_s"), C(2.4e5, "J_mol_inv")), V("eta_led")), "electrical lighting power per area"),
        ),
        objectives=(
            HybridObjectiveSpec(objective_id="min_P_elec", metric_var="P_elec_W_m2", direction="MINIMIZE", unit="W_m_inv2"),
            HybridObjectiveSpec(objective_id="max_r_prod", metric_var="r_prod_mol_m3_s", direction="MAXIMIZE", unit="mol_m_inv3_s_inv"),
        ),
        constraints=(
            HybridConstraintSpec(constraint_id="PFD_surface_max", metric_var="PFD_surface_mol_m2_s", comparator="<=", threshold=3.0e-3, unit="mol_m_inv2_s_inv", origin="INTERFACE"),
        ),
    )


def _microfluidic() -> HybridCouplingContract:
    return HybridCouplingContract(
        domain=HybridDomain.MICROFLUIDIC_SENSOR, coupling_mode=CouplingMode.DOWNSTREAM_SIZING, port_bridges=(_V_PROD_SI,),
        hardware_vars=(
            _hv("m_biomass_kg", "kg", 1e-9, 1e-6, 1e-7, "biomass mass in the culture chamber"),
            _hv("Q_flow_m3_s", "m3_s_inv", 1e-11, 1e-8, 1.7e-10, "volumetric flow rate"),
            _hv("h_ch_m", "m", 2e-5, 3e-4, 1e-4, "channel height"),
            _hv("w_ch_m", "m", 1e-4, 2e-3, 5e-4, "channel width"),
            _hv("L_ch_m", "m", 0.005, 0.05, 0.02, "channel length"),
        ),
        empirical_priors=(
            _hv("mu_visc_Pa_s", "Pa_s", 8e-4, 1.5e-3, 1e-3, "medium dynamic viscosity", True),
            _hv("S_sens_A_m3_mol", "A_m3_mol_inv", 1e-8, 1e-5, 5e-7, "amperometric sensor sensitivity", True),
        ),
        equations=(
            _eq("C_out_mol_m3", "mol_m_inv3", div(mul(V("v_prod_mol_kg_s"), V("m_biomass_kg")), V("Q_flow_m3_s")), "analyte concentration at the sensor"),
            _eq("S_signal_A", "A", mul(V("S_sens_A_m3_mol"), V("C_out_mol_m3")), "sensor signal"),
            _eq("dP_Pa", "Pa", div(mul(C(12.0), V("mu_visc_Pa_s"), V("L_ch_m"), V("Q_flow_m3_s")), mul(V("w_ch_m"), pw(V("h_ch_m"), 3.0))), "channel pressure drop (w >> h)"),
            _eq("tau_res_s", "s", div(mul(V("w_ch_m"), V("h_ch_m"), V("L_ch_m")), V("Q_flow_m3_s")), "residence time"),
        ),
        objectives=(
            HybridObjectiveSpec(objective_id="max_signal", metric_var="S_signal_A", direction="MAXIMIZE", unit="A"),
            HybridObjectiveSpec(objective_id="min_response_time", metric_var="tau_res_s", direction="MINIMIZE", unit="s"),
        ),
        constraints=(
            HybridConstraintSpec(constraint_id="dP_max_Pa", metric_var="dP_Pa", comparator="<=", threshold=5.0e4, unit="Pa", origin="PROCESS"),
            HybridConstraintSpec(constraint_id="C_LOD_min_mol_m3", metric_var="C_out_mol_m3", comparator=">=", threshold=1.0e-3, unit="mol_m_inv3", origin="INTERFACE"),
        ),
    )


def _continuous_flow() -> HybridCouplingContract:
    return HybridCouplingContract(
        domain=HybridDomain.CONTINUOUS_FLOW_REACTOR, coupling_mode=CouplingMode.DOWNSTREAM_SIZING,
        port_bridges=(
            _V_PROD_SI,
            PortBridgeSpec(
                bridge_id="br_mu_si", source_model_port="mu", source_unit="h_inv", target_engineering_var="mu_s_inv", target_unit="s_inv",
                conversion_factors=(("per_hour_to_per_s", 1.0 / 3600.0, "dimensionless"),),
            ),
        ),
        hardware_vars=(
            _hv("V_reactor_m3", "m3", 0.01, 50.0, 1.0, "working volume"),
            _hv("D_dilution_s_inv", "s_inv", 1e-5, 4e-4, 5e-5, "dilution rate"),
            _hv("X_biomass_kg_m3", "kg_m_inv3", 1.0, 40.0, 8.0, "steady-state biomass concentration"),
        ),
        empirical_priors=(_hv("f_active", "dimensionless", 0.3, 1.0, 0.8, "viable, producing fraction of the biomass", True),),
        equations=(
            _eq("F_flow_m3_s", "m3_s_inv", mul(V("D_dilution_s_inv"), V("V_reactor_m3")), "feed flow = D * V"),
            _eq("P_prod_mol_s", "mol_s_inv", mul(V("v_prod_mol_kg_s"), V("X_biomass_kg_m3"), V("f_active"), V("V_reactor_m3")), "production rate"),
            _eq("C_prod_mol_m3", "mol_m_inv3", div(V("P_prod_mol_s"), V("F_flow_m3_s")), "outlet concentration = P / F"),
            _eq("STY_mol_m3_s", "mol_m_inv3_s_inv", div(V("P_prod_mol_s"), V("V_reactor_m3")), "space-time yield"),
            _eq("tau_hold_s", "s", div(C(1.0), V("D_dilution_s_inv")), "hydraulic residence time"),
            _eq("washout_margin_s_inv", "s_inv", sub(V("mu_s_inv"), V("D_dilution_s_inv")), "wash-out margin = mu - D"),
        ),
        objectives=(
            HybridObjectiveSpec(objective_id="max_titer", metric_var="C_prod_mol_m3", direction="MAXIMIZE", unit="mol_m_inv3"),
            HybridObjectiveSpec(objective_id="max_throughput", metric_var="F_flow_m3_s", direction="MAXIMIZE", unit="m3_s_inv"),
        ),
        constraints=(
            HybridConstraintSpec(constraint_id="washout_margin_min", metric_var="washout_margin_s_inv", comparator=">=", threshold=0.0, unit="s_inv", origin="INTERFACE"),
            HybridConstraintSpec(constraint_id="C_prod_min_mol_m3", metric_var="C_prod_mol_m3", comparator=">=", threshold=5.0, unit="mol_m_inv3", origin="PROCESS"),
        ),
    )


_TEMPLATES = {
    HybridDomain.BIOREACTOR_TRANSPORT: _bioreactor,
    HybridDomain.ELECTROCHEMICAL_CELL: _electrochemical,
    HybridDomain.PHOTOREACTOR_OPTICS: _photoreactor,
    HybridDomain.MICROFLUIDIC_SENSOR: _microfluidic,
    HybridDomain.CONTINUOUS_FLOW_REACTOR: _continuous_flow,
}

# One-line plain-language blurb, the two hardware variables the UI exposes first, and the constraint its "limit" box edits.
DOMAIN_BLURBS: dict[str, dict[str, Any]] = {
    "ELECTROCHEMICAL_CELL": {"summary": "Electrode current, overpotential and ohmic loss for a bio-electrochemical cell", "vars": ["E_APPLIED_V", "T_CELL_K"], "limit": "V_cell_max_V"},
    "BIOREACTOR_TRANSPORT": {"summary": "Oxygen transfer (kLa) and cooling-jacket area for a stirred bioreactor", "vars": ["V_reactor_m3", "X_biomass_kg_m3"], "limit": "A_jacket_max_m2"},
    "PHOTOREACTOR_OPTICS": {"summary": "Light delivery and lighting power for a light-driven culture", "vars": ["L_depth_m", "X_biomass_kg_m3"], "limit": "PFD_surface_max"},
    "MICROFLUIDIC_SENSOR": {"summary": "Flow, pressure drop and signal for a microfluidic biosensor chip", "vars": ["Q_flow_m3_s", "m_biomass_kg"], "limit": "dP_max_Pa"},
    "CONTINUOUS_FLOW_REACTOR": {"summary": "Dilution rate, titer and wash-out margin of a chemostat-style reactor", "vars": ["D_dilution_s_inv", "V_reactor_m3"], "limit": "washout_margin_min"},
}


def domain_template(domain: HybridDomain | str) -> HybridCouplingContract:
    """The canonical (unsealed, unverified) template for an allow-listed domain; anything else is refused."""
    try:
        d = HybridDomain(domain)
    except ValueError as exc:
        raise ValueError(f"'{domain}' is not an allow-listed hybrid domain ({', '.join(x.value for x in ALLOWLISTED_HYBRID_DOMAINS)})") from exc
    return _TEMPLATES[d]()


def apply_overrides(contract: HybridCouplingContract, overrides: dict[str, Any] | None) -> HybridCouplingContract:
    """Apply user overrides by name: a hardware/prior variable (number = new default, or {lo, hi, default}), a constraint id
    (number = new threshold) or a bridge factor name (number = new multiplier). Unknown names and out-of-box values fail closed."""
    if not overrides:
        return contract
    ov = dict(overrides)
    for key in sorted(ov):  # SI-2019 defined constants are immutable: they are not tunable parameters of any contract
        if key in EXACT_SI_CONSTANTS:
            raise HybridConstantOverrideError(
                f"override '{key}' targets an exact SI-2019 constant ({float(EXACT_SI_CONSTANTS[key].value)!r} "
                f"{EXACT_SI_CONSTANTS[key].unit}); defined constants cannot be overridden"
            )
    hardware, priors, cons, bridges = list(contract.hardware_vars), list(contract.empirical_priors), list(contract.constraints), list(contract.port_bridges)

    def num(key: str, val: Any) -> float:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"override '{key}' must be a finite number")
        return float(val)

    for pool in (hardware, priors):
        for i, hv in enumerate(pool):
            if hv.name in ov:
                raw = ov.pop(hv.name)
                if isinstance(raw, dict):
                    lo, hi, df = num(hv.name, raw.get("lo", hv.lo)), num(hv.name, raw.get("hi", hv.hi)), num(hv.name, raw.get("default", hv.default_value))
                else:
                    lo, hi, df = hv.lo, hv.hi, num(hv.name, raw)
                if not (lo < hi and lo <= df <= hi):
                    raise ValueError(f"override '{hv.name}': need lo < hi and default inside [{lo:g}, {hi:g}] (got default {df:g})")
                pool[i] = hv.model_copy(update={"lo": lo, "hi": hi, "default_value": df})
    for i, c in enumerate(cons):
        if c.constraint_id in ov:
            thr = num(c.constraint_id, ov.pop(c.constraint_id))
            if c.comparator == "<=" and thr <= 0.0:
                # every upper-limit metric in the allow-listed templates is a non-negative physical quantity: a limit at or
                # below zero can never be met, so refuse it up front (zero cost) instead of "proving" infeasibility of nonsense
                raise ValueError(f"override '{c.constraint_id}': an upper limit must be a positive number (got {thr:g})")
            cons[i] = c.model_copy(update={"threshold": thr})
    for i, b in enumerate(bridges):
        fac = list(b.conversion_factors)
        changed = False
        for j, (fname, _m, fu) in enumerate(fac):
            if fname in ov:
                fac[j] = (fname, num(fname, ov.pop(fname)), fu)
                changed = True
        if changed:
            bridges[i] = b.model_copy(update={"conversion_factors": tuple(fac), "proof_status": "UNVERIFIED"})
    if ov:
        raise ValueError(f"unknown hybrid override(s): {', '.join(sorted(ov))}")
    return contract.model_copy(update={
        "hardware_vars": tuple(hardware), "empirical_priors": tuple(priors), "constraints": tuple(cons), "port_bridges": tuple(bridges),
    })


def build_hybrid_contract(
    domain: HybridDomain | str,
    coupling_mode: CouplingMode | str | None = None,
    overrides: dict[str, Any] | None = None,
) -> HybridCouplingContract:
    """Template + overrides, Q^7-verified and sealed (0x40). `coupling_mode` must match the template's loop structure."""
    c = apply_overrides(domain_template(domain), overrides)
    if coupling_mode is not None:
        mode = CouplingMode(coupling_mode)
        if mode != c.coupling_mode:
            raise ValueError(
                f"{c.domain.value} is a {c.coupling_mode.value} domain (its equations "
                f"{'contain a feedback loop' if c.coupling_mode == CouplingMode.BIDIRECTIONAL_FEEDBACK else 'are feed-forward'}); "
                f"coupling_mode={mode.value} does not match"
            )
    return verify_contract_q7(c).sealed()


def contract_from_dict(raw: dict[str, Any]) -> HybridCouplingContract:
    """Parse a user-supplied contract (`--hybrid-spec`, `hybrid_contract`): schema-validated, domain allow-listed, Q^7-verified."""
    from pydantic import ValidationError

    if not isinstance(raw, dict):
        raise ValueError("hybrid contract must be a JSON object")
    dom = raw.get("domain")
    try:
        HybridDomain(dom)
    except ValueError as exc:
        raise PreflightRefusalError(
            "REFUSED_UNSUITABLE",
            f"hybrid domain {dom!r} is outside the allow-list ({', '.join(d.value for d in ALLOWLISTED_HYBRID_DOMAINS)})",
        ) from exc
    try:
        c = HybridCouplingContract.model_validate({k: v for k, v in raw.items() if k != "contract_seal"})
    except ValidationError as exc:
        raise ValueError(f"hybrid contract is malformed: {exc.errors()[0]['loc']}: {exc.errors()[0]['msg']}") from exc
    return verify_contract_q7(c).sealed()
