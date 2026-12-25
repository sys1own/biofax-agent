"""Portable total-function math evaluator (stdlib only; imports NOTHING from `biofax_agent`).

Exactly like `sim_core.py`, this one file is (a) the in-app evaluator behind the hybrid `eval_ast_safe` and (b) emitted verbatim
into every standalone `sim_python.zip` (as `biofax_portable_math.py`). The Rust (`hybrid_eval.rs`) and C++20 (`biofax_math.hpp`)
targets re-implement these semantics op for op and are held to this file by differential parity.

Every function here is *total*: a result is either a finite float or a typed `MathEvalError`; `NaN` / `Inf` never escape.
Error codes: DivisionByZero, DomainViolation, Overflow, NonFinite, PrecisionCollapse, UnsupportedOperator.
"""

from __future__ import annotations

import math
from typing import Any

BRANCH_POINT = -0.36787944117144233  # nearest f64 to -1/e
BRANCH_PROXIMITY_TOL = 1e-6
LAMBERT_ABS_TOL = 1e-13
LAMBERT_REL_TOL = 1e-12
LAMBERT_MAX_ITER = 64
CANCELLATION_LIMIT = 1e10
MAX_DEPTH = 64
THIELE_TAYLOR_BELOW = 0.1  # the spec's 1e-4 leaves a 4e-8 relative error in the closed form at the switch point (measured with Arb)
THIELE_ASYMPTOTIC_ABOVE = 20.0
ESCALATABLE = ("Overflow", "PrecisionCollapse")

# op -> (arity_min, arity_max); a verbatim copy of `schemas.math_ops.MATH_OP_REGISTRY` (a test pins the two together).
OP_ARITY: dict[str, tuple[int, int]] = {
    "const": (0, 0), "var": (0, 0), "add": (2, 64), "sub": (2, 2), "mul": (2, 64), "div": (2, 2), "pow": (2, 2), "neg": (1, 1),
    "exp": (1, 1), "ln": (1, 1), "sqrt": (1, 1), "asinh": (1, 1), "abs": (1, 1), "min": (2, 64), "max": (2, 64),
    "expm1": (1, 1), "log1p": (1, 1), "hypot": (2, 2), "logsumexp": (2, 64), "acosh": (1, 1), "atanh": (1, 1),
    "erf": (1, 1), "erfc": (1, 1), "thiele_eta": (1, 1), "lambert_w0": (1, 1),
}


class MathEvalError(ValueError):
    """A typed, total-function failure: `code` is one of the six taxonomy codes; `escalatable` marks Arb-retryable ones."""

    def __init__(self, code: str, op: str, detail: str, escalatable: bool | None = None) -> None:
        self.code = code
        self.op = op
        self.detail = detail
        self.escalatable = (code in ESCALATABLE) if escalatable is None else bool(escalatable)
        super().__init__(f"{code} in op '{op}': {detail}")


def _fin(op: str, x: float) -> float:
    if x != x:
        raise MathEvalError("NonFinite", op, "result is NaN")
    if x in (math.inf, -math.inf):
        raise MathEvalError("Overflow", op, "result overflows a finite double")
    return x


def _num(op: str, x: float) -> float:
    return _fin(op, float(x))


# ------------------------------------------------------------------------------------------------ primitives
def thiele_eta(phi: float) -> float:
    """Thiele-modulus effectiveness factor eta(phi) = 3/phi * (coth(phi) - 1/phi) of a slab/sphere, even in phi.

    |phi| < 0.1  : 8th-order Taylor 1 - p^2/15 + 2p^4/315 - p^6/1575 + 2p^8/31185 (no 0/0 cancellation; <= 7e-16 relative error)
    |phi| > 20   : exact-to-e^-40 asymptote 3/|phi| - 3/phi^2 (no sinh/cosh overflow)
    otherwise    : 3/|phi| * (1/tanh|phi| - 1/|phi|)
    """
    a = abs(phi)
    if a < THIELE_TAYLOR_BELOW:
        p2 = a * a
        p4 = p2 * p2
        p6 = p4 * p2
        p8 = p4 * p4
        return 1.0 - p2 / 15.0 + 2.0 * p4 / 315.0 - p6 / 1575.0 + 2.0 * p8 / 31185.0
    if a > THIELE_ASYMPTOTIC_ABOVE:
        return 3.0 / a - 3.0 / (a * a)
    return 3.0 / a * (1.0 / math.tanh(a) - 1.0 / a)


def _lambert_initial(z: float) -> float:
    if z < -0.3:  # Puiseux series at the branch point
        p = math.sqrt(max(0.0, 2.0 * (math.e * z + 1.0)))
        return -1.0 + p - p * p / 3.0 + 11.0 / 72.0 * p * p * p
    if z < 3.0:
        l1 = math.log1p(z)
        return l1 * (1.0 - math.log1p(l1) / (2.0 + l1))
    l1 = math.log(z)
    l2 = math.log(l1)
    return l1 - l2 + l2 / l1


def lambert_w0(z: float) -> float:
    """Principal Lambert W by Halley iteration, *always* followed by the forward-residual check |w e^w - z| <= abs + rel*|z|."""
    if z < BRANCH_POINT:
        raise MathEvalError("DomainViolation", "lambert_w0", f"z={z!r} < -1/e: W0 is not real")
    if abs(z - BRANCH_POINT) <= BRANCH_PROXIMITY_TOL:
        raise MathEvalError("PrecisionCollapse", "lambert_w0", "z is within 1e-6 of the branch point -1/e (dW/dz is singular)", escalatable=True)
    if z == 0.0:
        return 0.0
    w = _lambert_initial(z)
    for _ in range(LAMBERT_MAX_ITER):
        ew = math.exp(w)
        f = w * ew - z
        wp1 = w + 1.0
        den = ew * wp1 - (w + 2.0) * f / (2.0 * wp1)
        if den == 0.0 or den != den:
            raise MathEvalError("PrecisionCollapse", "lambert_w0", "Halley denominator vanished", escalatable=True)
        dw = f / den
        w = w - dw
        if w != w or w in (math.inf, -math.inf):
            raise MathEvalError("PrecisionCollapse", "lambert_w0", "Halley iterate left the finite range", escalatable=True)
        if abs(dw) <= 1e-15 * abs(w):
            break
    resid = abs(w * math.exp(w) - z)
    if not resid <= LAMBERT_ABS_TOL + LAMBERT_REL_TOL * abs(z):
        raise MathEvalError("PrecisionCollapse", "lambert_w0", f"forward residual {resid:.3e} exceeds tolerance (verify-by-inversion failed)", escalatable=True)
    return w


def logsumexp(xs: list[float]) -> float:
    m = max(xs)
    s = 0.0
    for x in xs:
        s += math.exp(x - m)
    return m + math.log(s)


# --------------------------------------------------------------------------------------------- AST evaluator
def _unary(op: str, x: float) -> float:
    try:
        if op == "neg":
            return -x
        if op == "exp":
            return math.exp(x)
        if op == "ln":
            if x <= 0.0:
                raise MathEvalError("DomainViolation", op, f"ln({x!r}) needs x > 0")
            return math.log(x)
        if op == "sqrt":
            if x < 0.0:
                raise MathEvalError("DomainViolation", op, f"sqrt({x!r}) needs x >= 0")
            return math.sqrt(x)
        if op == "asinh":
            return math.asinh(x)
        if op == "abs":
            return abs(x)
        if op == "expm1":
            return math.expm1(x)
        if op == "log1p":
            if x <= -1.0:
                raise MathEvalError("DomainViolation", op, f"log1p({x!r}) needs x > -1")
            return math.log1p(x)
        if op == "acosh":
            if x < 1.0:
                raise MathEvalError("DomainViolation", op, f"acosh({x!r}) needs x >= 1")
            return math.acosh(x)
        if op == "atanh":
            if not -1.0 < x < 1.0:
                raise MathEvalError("DomainViolation", op, f"atanh({x!r}) needs |x| < 1")
            return math.atanh(x)
        if op == "erf":
            return math.erf(x)
        if op == "erfc":
            return math.erfc(x)
        if op == "thiele_eta":
            return thiele_eta(x)
        if op == "lambert_w0":
            return lambert_w0(x)
    except OverflowError as exc:
        raise MathEvalError("Overflow", op, str(exc)) from exc
    except ValueError as exc:
        if isinstance(exc, MathEvalError):
            raise
        raise MathEvalError("DomainViolation", op, str(exc)) from exc
    raise MathEvalError("UnsupportedOperator", op, f"unsupported operator '{op}'")


def _pow(x: float, y: float) -> float:
    if x < 0.0 and y != math.floor(y):
        raise MathEvalError("DomainViolation", "pow", f"negative base {x!r} needs an integer exponent (got {y!r})")
    if x == 0.0:
        if y < 0.0:
            raise MathEvalError("DivisionByZero", "pow", "0 raised to a negative exponent")
        if y == 0.0:
            raise MathEvalError("DomainViolation", "pow", "0^0 is undefined")
    try:
        return math.pow(x, y)
    except OverflowError as exc:
        raise MathEvalError("Overflow", "pow", str(exc)) from exc
    except ValueError as exc:
        raise MathEvalError("DomainViolation", "pow", str(exc)) from exc


def _cancellation(op: str, a: float, b: float, r: float) -> None:
    """Condition number (|a|+|b|)/|r| of an addition: > 1e10 means >10 significant digits were destroyed (escalatable)."""
    if a == 0.0 or b == 0.0:
        return
    if r == 0.0 or (abs(a) + abs(b)) / abs(r) > CANCELLATION_LIMIT:
        raise MathEvalError("PrecisionCollapse", op, f"catastrophic cancellation ({a!r} {'+' if op == 'add' else '-'} {b!r})", escalatable=True)


def eval_math_ast(node: Any, env: dict[str, float], check_cancellation: bool = False, _depth: int = 0) -> float:
    """Total, closed-form evaluation of a JSON AST over the 25-operator registry. Typed failure, never NaN/Inf, never a panic."""
    if _depth > MAX_DEPTH:
        raise MathEvalError("UnsupportedOperator", "<deep>", f"AST nested deeper than {MAX_DEPTH}")
    if not isinstance(node, dict) or not isinstance(node.get("op"), str):
        raise MathEvalError("UnsupportedOperator", "<node>", "AST node must be an object with a string `op`")
    op = node["op"]
    ar = OP_ARITY.get(op)
    if ar is None:
        raise MathEvalError("UnsupportedOperator", op[:64], f"unsupported operator '{op[:64]}'")
    if op == "const":
        v = node.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise MathEvalError("UnsupportedOperator", op, "const needs a numeric `value`")
        return _num(op, v)
    if op == "var":
        name = node.get("name")
        if not isinstance(name, str) or not name:
            raise MathEvalError("UnsupportedOperator", op, "var needs a non-empty `name`")
        if name not in env:
            raise MathEvalError("DomainViolation", op, f"unbound variable '{name}'")
        return _num(op, env[name])
    args = node.get("args")
    if not isinstance(args, list) or not (ar[0] <= len(args) <= ar[1]):
        raise MathEvalError("UnsupportedOperator", op, f"op '{op}' needs {ar[0]}..{ar[1]} args, got {len(args) if isinstance(args, list) else 'none'}")
    vals = [eval_math_ast(k, env, check_cancellation, _depth + 1) for k in args]
    if op in ("add", "mul", "min", "max"):
        acc = vals[0]
        for y in vals[1:]:
            if op == "add":
                r = _fin(op, acc + y)
                if check_cancellation:
                    _cancellation(op, acc, y, r)
                acc = r
            elif op == "mul":
                acc = _fin(op, acc * y)
            elif op == "min":
                acc = min(acc, y)
            else:
                acc = max(acc, y)
        return acc
    if op == "sub":
        r = _fin(op, vals[0] - vals[1])
        if check_cancellation:
            _cancellation(op, vals[0], -vals[1], r)
        return r
    if op == "div":
        if vals[1] == 0.0:
            raise MathEvalError("DivisionByZero", op, "division by zero")
        return _fin(op, vals[0] / vals[1])
    if op == "pow":
        return _fin(op, _pow(vals[0], vals[1]))
    if op == "hypot":
        return _fin(op, math.hypot(vals[0], vals[1]))
    if op == "logsumexp":
        return _fin(op, logsumexp(vals))
    return _fin(op, _unary(op, vals[0]))


def math_eval_request(args: Any) -> dict[str, Any]:
    """The standalone `math_eval` function body: {"ast": ..., "env": {...}} -> {"status": "OK", "value": x} | {"status": "ERROR", ...}.

    A malformed request (non-object args / env, non-finite env value) is a `ValueError` the caller maps to BAD_ARGUMENT;
    a mathematical failure is a *result* (the evaluator is a total function), never an exception.
    """
    if not isinstance(args, dict) or "ast" not in args:
        raise ValueError("math_eval needs args.ast (a JSON AST object)")
    env = args.get("env", {})
    if not isinstance(env, dict):
        raise ValueError("math_eval args.env must be an object {name: number}")
    clean: dict[str, float] = {}
    for k, v in env.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"math_eval env['{k}'] must be a finite number")
        clean[str(k)] = float(v)
    try:
        return {"status": "OK", "value": eval_math_ast(args["ast"], clean)}
    except MathEvalError as exc:
        return {"status": "ERROR", "error": {"code": exc.code, "op": exc.op, "detail": exc.detail, "escalatable": exc.escalatable}}
