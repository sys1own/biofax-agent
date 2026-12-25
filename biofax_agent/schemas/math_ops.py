"""Layer 0 frozen contracts for the stratified math-resilience layer.

One single-source operator registry (`MATH_OP_REGISTRY`, 25 operators) drives arity checking, exact Q^7 unit typing, domain
predicates and lowering tiers for every consumer (the Python / Rust / C++20 evaluators, the preflight scope gate, the
capabilities endpoint). The evaluators are *total functions*: every failure is a typed `MathDomainError` carrying a
`MathErrorCode`; no `NaN` / `Inf` ever propagates and nothing panics.

Escalation tiers (a strict ladder, each strictly more expensive and only entered on a typed trigger):

* A1  f64 evaluation with closed-form hardened primitives (`expm1`, `log1p`, `erf`, `thiele_eta`, ...).
* A2  verify-by-inversion for implicit operators (`lambert_w0`): a deterministic forward-residual check always follows the solve.
* A3  an isolated arbitrary-precision ball oracle (`sandbox/arb_worker.py`, `64 -> 256 -> 1024` bits), fail-closed.
* A4  an operator outside the registry is a *formulation* witness (`UnsupportedMathWitness`), never a scientific refutation.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from biofax_agent.storage.sealing import SealTag, seal_jcs

MAX_AST_DEPTH = 64
MAX_NARY_ARGS = 64
BRANCH_POINT_F64 = -0.36787944117144233  # the f64 nearest -1/e (the branch point of the principal Lambert W branch)
ESCALATION_CONDITION_NUMBER = 1e10  # cancellation condition number above which f64 is not trusted (A1 -> A3)

ARB_REASON_CODES = (
    "ARB_PRECISION_EXHAUSTED",
    "ARB_WORKER_UNAVAILABLE",
    "ARB_TIMEOUT",
    "ARB_WORKER_ERROR",
    "ARB_UNSUPPORTED_OP",
    "ARB_DOMAIN_VIOLATION",
    "ARB_RESIDUAL_VIOLATED",
    "ARB_NOT_REPRESENTABLE",
)
ARB_PRECISION_LADDER = (64, 256, 1024)


# ------------------------------------------------------------------------------------------------ error taxonomy
class MathErrorCode(str, Enum):
    """Total-function error taxonomy shared verbatim by the Python, Rust (`MathEvalErrorCode`) and C++20 evaluators."""

    DIVISION_BY_ZERO = "DivisionByZero"
    DOMAIN_VIOLATION = "DomainViolation"
    OVERFLOW = "Overflow"
    NON_FINITE = "NonFinite"
    PRECISION_COLLAPSE = "PrecisionCollapse"
    UNSUPPORTED_OPERATOR = "UnsupportedOperator"


ESCALATABLE_CODES = frozenset({MathErrorCode.OVERFLOW, MathErrorCode.PRECISION_COLLAPSE})


class AstEvalError(ValueError):
    """An AST node is malformed, unbound, outside the closed op set, or produced a non-finite value."""


class MathDomainError(AstEvalError):
    """A typed evaluation failure. `escalatable` errors may be retried in the isolated Arb ball oracle (A3)."""

    def __init__(self, code: MathErrorCode | str, op: str, detail: str, escalatable: bool | None = None) -> None:
        self.code = MathErrorCode(code)
        self.op = op
        self.detail = detail
        self.escalatable = (self.code in ESCALATABLE_CODES) if escalatable is None else bool(escalatable)
        super().__init__(f"{self.code.value} in op '{op}': {detail}")


class MathEscalationInconclusive(MathDomainError):
    """The Arb oracle could not certify a value (precision exhausted, worker unavailable, timeout): INCONCLUSIVE_UNVERIFIED."""

    def __init__(self, op: str, detail: str, reason_code: str) -> None:
        super().__init__(MathErrorCode.PRECISION_COLLAPSE, op, f"{reason_code}: {detail}", escalatable=False)
        self.reason_code = reason_code
        self.verdict = "INCONCLUSIVE_UNVERIFIED"


# ------------------------------------------------------------------------------------------------ operator registry
class UnitRule(str, Enum):
    CONST_OR_VAR = "CONST_OR_VAR"
    HOMOGENEOUS_INPUTS = "HOMOGENEOUS_INPUTS"
    MULTIPLICATIVE = "MULTIPLICATIVE"
    DIVISIVE = "DIVISIVE"
    POWER_RULE = "POWER_RULE"
    UNARY_PRESERVE = "UNARY_PRESERVE"
    DIMENSIONLESS_INPUTS = "DIMENSIONLESS_INPUTS"
    SQRT_RULE = "SQRT_RULE"


class Monotonicity(str, Enum):
    INCREASING = "INCREASING"
    DECREASING = "DECREASING"
    UNIMODAL = "UNIMODAL"
    BALL_ONLY = "BALL_ONLY"


class LoweringTier(str, Enum):
    EXACT_SMT = "EXACT_SMT"
    INTERVAL_BALL = "INTERVAL_BALL"
    VERIFY_BY_INVERSION = "VERIFY_BY_INVERSION"


class MathOpSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    arity_min: int
    arity_max: int
    unit_rule: UnitRule
    domain_predicate: str
    monotonicity: Monotonicity
    lowering_tier: LoweringTier
    new: bool = False


def _op(name: str, lo: int, hi: int, rule: UnitRule, dom: str, mono: Monotonicity, tier: LoweringTier, new: bool = False) -> tuple[str, MathOpSpec]:
    return name, MathOpSpec(name=name, arity_min=lo, arity_max=hi, unit_rule=rule, domain_predicate=dom, monotonicity=mono, lowering_tier=tier, new=new)


_U, _H, _D = UnitRule.UNARY_PRESERVE, UnitRule.HOMOGENEOUS_INPUTS, UnitRule.DIMENSIONLESS_INPUTS
_INC, _DEC, _UNI, _BALL = Monotonicity.INCREASING, Monotonicity.DECREASING, Monotonicity.UNIMODAL, Monotonicity.BALL_ONLY
_SMT, _IVL, _INV = LoweringTier.EXACT_SMT, LoweringTier.INTERVAL_BALL, LoweringTier.VERIFY_BY_INVERSION
_N = MAX_NARY_ARGS

MATH_OP_REGISTRY: dict[str, MathOpSpec] = dict(
    [
        # --- the 15 operators of the closed hybrid op set (hardened: every failure is typed)
        _op("const", 0, 0, UnitRule.CONST_OR_VAR, "finite real literal", _INC, _SMT),
        _op("var", 0, 0, UnitRule.CONST_OR_VAR, "bound finite real variable", _INC, _SMT),
        _op("add", 2, _N, _H, "finite operands; finite sum", _INC, _SMT),
        _op("sub", 2, 2, _H, "finite operands; finite diff", _BALL, _SMT),
        _op("mul", 2, _N, UnitRule.MULTIPLICATIVE, "finite operands; finite product", _BALL, _SMT),
        _op("div", 2, 2, UnitRule.DIVISIVE, "denom != 0; finite quotient", _BALL, _SMT),
        _op("pow", 2, 2, UnitRule.POWER_RULE, "base < 0 => integer exp; base == 0 => exp > 0", _BALL, _IVL),
        _op("neg", 1, 1, _U, "finite real", _DEC, _SMT),
        _op("exp", 1, 1, _D, "x <= 709.7827", _INC, _IVL),
        _op("ln", 1, 1, _D, "x > 0", _INC, _IVL),
        _op("sqrt", 1, 1, UnitRule.SQRT_RULE, "x >= 0", _INC, _IVL),
        _op("asinh", 1, 1, _D, "finite real", _INC, _IVL),
        _op("abs", 1, 1, _U, "finite real", _UNI, _SMT),
        _op("min", 2, _N, _H, "finite operands", _INC, _SMT),
        _op("max", 2, _N, _H, "finite operands", _INC, _SMT),
        # --- the 10 new numerically-hardened primitives
        _op("expm1", 1, 1, _D, "x <= 709.7827", _INC, _IVL, True),
        _op("log1p", 1, 1, _D, "x > -1", _INC, _IVL, True),
        _op("hypot", 2, 2, _H, "finite operands; finite sqrt(x^2+y^2)", _UNI, _IVL, True),
        _op("logsumexp", 2, _N, _D, "max-shifted m + ln(sum(exp(x_i - m)))", _INC, _IVL, True),
        _op("acosh", 1, 1, _D, "x >= 1", _INC, _IVL, True),
        _op("atanh", 1, 1, _D, "|x| < 1", _INC, _IVL, True),
        _op("erf", 1, 1, _D, "finite real", _INC, _IVL, True),
        _op("erfc", 1, 1, _D, "finite real", _DEC, _IVL, True),
        _op("thiele_eta", 1, 1, _D, "finite phi; Taylor (|phi| < 1e-4) / asymptotic (|phi| > 20) branches", _UNI, _IVL, True),
        _op("lambert_w0", 1, 1, _D, "z >= -1/e (-0.36787944117144233)", _INC, _INV, True),
    ]
)
NEW_PRIMITIVES: tuple[str, ...] = tuple(n for n, s in MATH_OP_REGISTRY.items() if s.new)
LEAF_OPS = ("const", "var")


# ------------------------------------------------------------------------------------- A2: verify-by-inversion
class ImplicitInversionSpec(BaseModel):
    """An implicit operator is only trusted after its *forward* residual is checked (|forward(w) - z| <= abs_tol + rel_tol*|z|)."""

    model_config = ConfigDict(frozen=True)

    op: str
    forward_residual_desc: str
    abs_tol: float
    rel_tol: float
    branch_point: float | None = None
    branch_proximity_tol: float = 0.0
    escalates_to_arb: bool = True
    max_iterations: int = 64


LAMBERT_W0_INVERSION_SPEC = ImplicitInversionSpec(
    op="lambert_w0",
    forward_residual_desc="w * exp(w) - z == 0 with w >= -1",
    abs_tol=1e-13,
    rel_tol=1e-12,
    branch_point=BRANCH_POINT_F64,
    branch_proximity_tol=1e-6,
    escalates_to_arb=True,
    max_iterations=64,
)


# --------------------------------------------------------------------------------- A4: formulation (not science)
class UnsupportedMathWitness(BaseModel):
    """Tag 0x26: the expression is outside the registry. A *formulation* defect: it must never enter the refutation ledger."""

    model_config = ConfigDict(frozen=True)

    cert_type: Literal["UNSUPPORTED_MATH_WITNESS"] = "UNSUPPORTED_MATH_WITNESS"
    expression_path: str
    op: str
    reason_code: Literal["UNKNOWN_OPERATOR", "ARITY_MISMATCH", "MALFORMED_NODE", "AST_TOO_DEEP"]
    arity: int | None = None
    detail: str = ""

    def seal(self) -> str:
        return seal_jcs(SealTag.UNSUPPORTED_MATH_WITNESS, self)


def check_ast_supported(node: Any, expression_path: str = "$", depth: int = 0) -> UnsupportedMathWitness | None:
    """Zero-cost structural check of an AST against `MATH_OP_REGISTRY`: the first defect as a witness, else None."""
    if depth > MAX_AST_DEPTH:
        return UnsupportedMathWitness(expression_path=expression_path, op="<deep>", reason_code="AST_TOO_DEEP", detail=f"AST nested deeper than {MAX_AST_DEPTH}")
    if not isinstance(node, dict) or not isinstance(node.get("op"), str):
        return UnsupportedMathWitness(expression_path=expression_path, op="<node>", reason_code="MALFORMED_NODE", detail="AST node must be an object with a string `op`")
    op = node["op"]
    spec = MATH_OP_REGISTRY.get(op)
    if spec is None:
        return UnsupportedMathWitness(
            expression_path=expression_path, op=op[:64], reason_code="UNKNOWN_OPERATOR",
            detail=f"operator '{op[:64]}' is not in the math registry ({', '.join(MATH_OP_REGISTRY)})",
        )
    if op == "const":
        val = node.get("value")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return UnsupportedMathWitness(expression_path=expression_path, op=op, reason_code="MALFORMED_NODE", detail="const needs a numeric `value`")
        return None
    if op == "var":
        if not isinstance(node.get("name"), str) or not node["name"]:
            return UnsupportedMathWitness(expression_path=expression_path, op=op, reason_code="MALFORMED_NODE", detail="var needs a non-empty `name`")
        return None
    args = node.get("args")
    if not isinstance(args, list):
        return UnsupportedMathWitness(expression_path=expression_path, op=op, reason_code="MALFORMED_NODE", detail=f"op '{op}' needs an `args` list")
    if not (spec.arity_min <= len(args) <= spec.arity_max):
        return UnsupportedMathWitness(
            expression_path=expression_path, op=op, reason_code="ARITY_MISMATCH", arity=len(args),
            detail=f"op '{op}' needs {spec.arity_min}..{spec.arity_max} args, got {len(args)}",
        )
    for i, kid in enumerate(args):
        w = check_ast_supported(kid, f"{expression_path}.{op}[{i}]", depth + 1)
        if w is not None:
            return w
    return None


# -------------------------------------------------------------------------------------- A3: Arb ball oracle I/O
class ArbEvalRequest(BaseModel):
    """A request to certify an AST value / sign / residual inclusion with arbitrary-precision ball arithmetic."""

    model_config = ConfigDict(frozen=True)

    ast: dict[str, Any]
    env: dict[str, float] = Field(default_factory=dict)
    mode: Literal["sign", "residual_inclusion", "value"] = "value"
    abs_tol: float = 1e-13
    rel_tol: float = 1e-12
    ladder: tuple[int, ...] = ARB_PRECISION_LADDER

    @field_validator("ladder")
    @classmethod
    def _ladder_ok(cls, v: tuple[int, ...]) -> tuple[int, ...]:
        if not v or any(b < 2 or b > 4096 for b in v) or any(b2 <= b1 for b1, b2 in zip(v, v[1:])):
            raise ValueError("ladder must be a non-empty strictly increasing tuple of precisions in [2, 4096] bits")
        return v

    def digest(self) -> str:
        return seal_jcs(SealTag.ARB_BALL_RECEIPT, {"request": self.model_dump(mode="json")})


class ArbEvalResult(BaseModel):
    """Tag 0x25: the sealed outcome. Anything not certified is `INCONCLUSIVE_UNVERIFIED` with a typed reason code (fail closed)."""

    model_config = ConfigDict(frozen=True)

    status: Literal["CERTIFIED", "INCONCLUSIVE_UNVERIFIED"]
    reason_code: str | None = None
    mode: str = "value"
    precision_bits: int | None = None
    mid_f64: float | None = None
    rad_f64: float | None = None
    mid_decimal: str | None = None
    contains_zero: bool | None = None
    ladder_trace: tuple[dict[str, Any], ...] = ()
    flint_version: str | None = None
    request_digest: str = ""
    receipt_seal: str | None = None

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.ARB_BALL_RECEIPT, self.model_dump(mode="json", exclude={"receipt_seal"}))

    def sealed(self) -> ArbEvalResult:
        return self.model_copy(update={"receipt_seal": self.compute_seal()})
