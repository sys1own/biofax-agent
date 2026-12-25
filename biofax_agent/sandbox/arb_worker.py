"""Layer-1 ball-arithmetic oracle (A3): certified evaluation of a registry AST with `python-flint` `arb`.

Invoked only on an *escalatable* f64 failure (Overflow / PrecisionCollapse / branch-point proximity / residual failure), so a
normal f64 run spends zero milliseconds here. The parent (`arb_certify`) runs this module through `run_isolated_worker` with a scrubbed
environment, RLIMIT_CPU 10 s, RLIMIT_AS 2048 MB, RLIMIT_NOFILE 128, a fresh session and a 15 s wall clock after which the whole process
group is SIGKILLed. Every non-certified outcome is `INCONCLUSIVE_UNVERIFIED` with a typed reason code and the receipt is sealed
under `SealTag.ARB_BALL_RECEIPT` (0x25) by the parent -- the worker's own seal is never trusted.

Precision ladder: 64 -> 256 -> 1024 bits. A rung that cannot decide (ball straddles a branch, a denominator ball contains zero,
an enclosure is not tight enough) escalates; a *definite* domain violation does not.
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any

from biofax_agent.sandbox.limits import ResourceLimits
from biofax_agent.sandbox.runner import run_isolated_worker
from biofax_agent.schemas.errors import SandboxTimeoutError
from biofax_agent.schemas.math_ops import MATH_OP_REGISTRY, ArbEvalRequest, ArbEvalResult

ARB_LIMITS = ResourceLimits(cpu_seconds=10, wall_seconds=15.0, memory_mb=2048, max_open_files=128, address_space_mb=2048)
MAX_DEPTH = 64
VALUE_REL_TOL = 2.0**-52  # a "value" enclosure is certified once its radius is below one f64 ulp of the midpoint
VALUE_ZERO_FLOOR = 1e-300


class _Collapse(Exception):
    """The ball at this precision cannot decide: escalate to the next rung."""


class _Definite(Exception):
    """A definite (precision-independent) failure: `reason` is one of the typed ARB reason codes."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _load_flint() -> Any:
    import flint  # noqa: PLC0415  (optional dependency: a missing wheel fails closed to ARB_WORKER_UNAVAILABLE)

    return flint


# --------------------------------------------------------------------------------------------------------- ball evaluator
def _finite(x: Any) -> Any:
    if not x.is_finite():
        raise _Collapse("non-finite ball")
    return x


def _pos(x: Any, what: str, *, strict: bool = True) -> None:
    """Require x > 0 (strict) or >= 0. A ball certainly outside is a domain violation; a straddling ball collapses."""
    certainly_bad = (x <= 0) if strict else (x < 0)
    if certainly_bad:
        raise _Definite("ARB_DOMAIN_VIOLATION", f"{what}: argument outside the domain")
    certainly_ok = (x > 0) if strict else (x >= 0)
    if not certainly_ok:
        raise _Collapse(f"{what}: ball straddles the domain boundary")


def _ball(flint: Any, node: Any, env: dict[str, float], depth: int = 0) -> Any:
    arb = flint.arb
    if depth > MAX_DEPTH:
        raise _Definite("ARB_UNSUPPORTED_OP", f"AST nested deeper than {MAX_DEPTH}")
    if not isinstance(node, dict) or not isinstance(node.get("op"), str):
        raise _Definite("ARB_UNSUPPORTED_OP", "AST node must be an object with a string `op`")
    op = node["op"]
    spec = MATH_OP_REGISTRY.get(op)
    if spec is None:
        raise _Definite("ARB_UNSUPPORTED_OP", f"unsupported operator '{op[:64]}'")
    if op == "const":
        v = node.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise _Definite("ARB_UNSUPPORTED_OP", "const needs a finite numeric `value`")
        return arb(float(v))
    if op == "var":
        name = node.get("name")
        if not isinstance(name, str) or name not in env:
            raise _Definite("ARB_DOMAIN_VIOLATION", f"unbound variable {name!r}")
        return arb(float(env[name]))
    args = node.get("args")
    lo, hi = spec.arity_min, spec.arity_max
    if not isinstance(args, list) or not (lo <= len(args) <= hi):
        raise _Definite("ARB_UNSUPPORTED_OP", f"op '{op}' needs {lo}..{hi} args")
    xs = [_ball(flint, k, env, depth + 1) for k in args]
    for x in xs:
        _finite(x)
    return _finite(_apply(flint, op, xs))


def _apply(flint: Any, op: str, xs: list[Any]) -> Any:  # noqa: C901, PLR0911, PLR0912
    arb = flint.arb
    x = xs[0]
    if op == "add":
        acc = xs[0]
        for y in xs[1:]:
            acc = acc + y
        return acc
    if op == "mul":
        acc = xs[0]
        for y in xs[1:]:
            acc = acc * y
        return acc
    if op == "sub":
        return xs[0] - xs[1]
    if op == "div":
        d = xs[1]
        if d.is_zero():
            raise _Definite("ARB_DOMAIN_VIOLATION", "division by zero")
        if d.contains(0):
            raise _Collapse("denominator ball contains zero")
        return xs[0] / d
    if op == "pow":
        base, ex = xs
        if base.is_zero():
            if ex <= 0:
                raise _Definite("ARB_DOMAIN_VIOLATION", "0 raised to a non-positive power")
            if not ex > 0:
                raise _Collapse("exponent ball straddles 0")
            return arb(0)
        if base < 0 and ex.is_exact() and not ex.is_integer():
            raise _Definite("ARB_DOMAIN_VIOLATION", "negative base with non-integer exponent")
        if base.contains(0) or (base < 0 and not ex.is_integer()):
            raise _Collapse("pow base ball straddles the branch")
        return base**ex
    if op == "neg":
        return -x
    if op == "abs":
        return abs(x)
    if op == "min":
        acc = xs[0]
        for y in xs[1:]:
            acc = acc.min(y)
        return acc
    if op == "max":
        acc = xs[0]
        for y in xs[1:]:
            acc = acc.max(y)
        return acc
    if op == "exp":
        return x.exp()
    if op == "expm1":
        return x.expm1()
    if op == "ln":
        _pos(x, "ln")
        return x.log()
    if op == "log1p":
        _pos(x + 1, "log1p")
        return x.log1p()
    if op == "sqrt":
        _pos(x, "sqrt", strict=False)
        return x.sqrt()
    if op == "asinh":
        return x.asinh()
    if op == "acosh":
        if x < 1:
            raise _Definite("ARB_DOMAIN_VIOLATION", "acosh needs x >= 1")
        if not x >= 1:
            raise _Collapse("acosh: ball straddles 1")
        return x.acosh()
    if op == "atanh":
        if x <= -1 or x >= 1:
            raise _Definite("ARB_DOMAIN_VIOLATION", "atanh needs |x| < 1")
        if not (x > -1 and x < 1):
            raise _Collapse("atanh: ball straddles +-1")
        return x.atanh()
    if op == "hypot":
        return (xs[0] * xs[0] + xs[1] * xs[1]).sqrt()
    if op == "logsumexp":
        m = arb(float(max(float(v.mid()) for v in xs)))
        s = arb(0)
        for v in xs:
            s = s + (v - m).exp()
        return m + s.log()
    if op == "erf":
        return x.erf()
    if op == "erfc":
        return x.erfc()
    if op == "thiele_eta":
        if x.is_zero():
            return arb(1)
        if x.contains(0):
            raise _Collapse("thiele_eta: ball contains 0")
        return 3 * (x * x.coth() - 1) / (x * x)
    if op == "lambert_w0":
        branch = arb(-1) / arb(1).exp()
        if x < branch:
            raise _Definite("ARB_DOMAIN_VIOLATION", "lambert_w0 needs z >= -1/e")
        if not x >= branch:
            raise _Collapse("lambert_w0: ball straddles the branch point -1/e")
        return x.lambertw()
    raise _Definite("ARB_UNSUPPORTED_OP", f"operator '{op}' has no ball semantics")


# --------------------------------------------------------------------------------------------------------------- the ladder
def _f64(x: Any) -> float | None:
    m = x.mid()
    if not m.is_finite():
        return None
    v = float(m)
    return v if math.isfinite(v) else None


def _judge(req: ArbEvalRequest, ball: Any) -> tuple[bool, str | None]:
    """(certified?, reason-if-definitely-failed). A False/None pair means "not tight enough yet": escalate."""
    mode = req.mode
    rad = float(ball.rad())
    mid = float(ball.mid()) if ball.mid().is_finite() else math.inf
    if mode == "value":
        if ball.is_exact():
            return True, None
        return (rad <= VALUE_REL_TOL * abs(mid) or rad <= VALUE_ZERO_FLOOR), None
    if mode == "sign":
        if ball.is_zero():
            return True, None  # exactly zero is itself a certified sign
        return (not ball.contains(0)), None
    # residual_inclusion: the residual ball must lie inside [-abs_tol, +abs_tol]
    if ball.abs_lower() > req.abs_tol:
        return False, "ARB_RESIDUAL_VIOLATED"
    return (ball.abs_upper() <= req.abs_tol), None


def run_ladder(req: ArbEvalRequest, flint: Any | None = None) -> ArbEvalResult:
    """Evaluate `req` on the 64 -> 256 -> 1024 bit ladder; always returns a typed, never-raising result (unsealed)."""
    try:
        fl = flint if flint is not None else _load_flint()
    except Exception:  # noqa: BLE001  (ImportError or a broken wheel)
        return ArbEvalResult(status="INCONCLUSIVE_UNVERIFIED", reason_code="ARB_WORKER_UNAVAILABLE", mode=req.mode)
    version = str(getattr(fl, "__version__", "unknown"))
    trace: list[dict[str, Any]] = []
    saved = fl.ctx.prec
    try:
        for bits in req.ladder:
            fl.ctx.prec = bits
            try:
                ball = _ball(fl, req.ast, req.env)
                ok, bad = _judge(req, ball)
            except _Definite as exc:
                trace.append({"bits": bits, "outcome": exc.reason, "detail": exc.detail[:160]})
                return ArbEvalResult(status="INCONCLUSIVE_UNVERIFIED", reason_code=exc.reason, mode=req.mode, precision_bits=bits,
                                     ladder_trace=tuple(trace), flint_version=version)
            except _Collapse as exc:
                trace.append({"bits": bits, "outcome": "COLLAPSE", "detail": str(exc)[:160]})
                continue
            except (ArithmeticError, ValueError, OverflowError, MemoryError) as exc:
                trace.append({"bits": bits, "outcome": "ARB_WORKER_ERROR", "detail": type(exc).__name__})
                return ArbEvalResult(status="INCONCLUSIVE_UNVERIFIED", reason_code="ARB_WORKER_ERROR", mode=req.mode, precision_bits=bits,
                                     ladder_trace=tuple(trace), flint_version=version)
            rad = float(ball.rad()) if ball.rad().is_finite() else math.inf
            trace.append({"bits": bits, "outcome": "CERTIFIED" if ok else ("RESIDUAL_VIOLATED" if bad else "TOO_WIDE"), "rad": rad})
            if bad:
                return ArbEvalResult(status="INCONCLUSIVE_UNVERIFIED", reason_code=bad, mode=req.mode, precision_bits=bits, rad_f64=rad,
                                     ladder_trace=tuple(trace), flint_version=version)
            if ok:
                mid_f = _f64(ball)
                status, reason = "CERTIFIED", None
                if mid_f is None:
                    status, reason = "INCONCLUSIVE_UNVERIFIED", "ARB_NOT_REPRESENTABLE"
                return ArbEvalResult(
                    status=status, reason_code=reason, mode=req.mode, precision_bits=bits, mid_f64=mid_f,
                    rad_f64=rad if math.isfinite(rad) else None, mid_decimal=ball.mid().str(30, radius=False),
                    contains_zero=bool(ball.contains(0)), ladder_trace=tuple(trace), flint_version=version,
                )
        return ArbEvalResult(status="INCONCLUSIVE_UNVERIFIED", reason_code="ARB_PRECISION_EXHAUSTED", mode=req.mode,
                             precision_bits=req.ladder[-1], ladder_trace=tuple(trace), flint_version=version)
    finally:
        fl.ctx.prec = saved


# ------------------------------------------------------------------------------------------------ parent-side entry point
def arb_certify(req: ArbEvalRequest, limits: ResourceLimits | None = None) -> ArbEvalResult:
    """Certify `req` in the isolated worker. Never raises: any failure is `INCONCLUSIVE_UNVERIFIED` + a typed reason, sealed 0x25."""
    digest = req.digest()

    def _inconclusive(reason: str) -> ArbEvalResult:
        return ArbEvalResult(status="INCONCLUSIVE_UNVERIFIED", reason_code=reason, mode=req.mode, request_digest=digest).sealed()

    try:
        raw = run_isolated_worker("biofax_agent.sandbox.arb_worker", {"request": req.model_dump(mode="json")}, limits or ARB_LIMITS)
    except SandboxTimeoutError:
        return _inconclusive("ARB_TIMEOUT")
    except OSError:
        return _inconclusive("ARB_WORKER_UNAVAILABLE")
    if not isinstance(raw, dict) or raw.get("status") not in ("CERTIFIED", "INCONCLUSIVE_UNVERIFIED"):
        return _inconclusive("ARB_WORKER_ERROR")
    try:
        parsed = ArbEvalResult.model_validate({**raw, "request_digest": digest, "receipt_seal": None})
    except ValueError:
        return _inconclusive("ARB_WORKER_ERROR")
    return parsed.sealed()


def _main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
        req = ArbEvalRequest.model_validate(payload["request"])
    except (ValueError, KeyError, TypeError):
        sys.stderr.write("ARB_WORKER_ERROR: malformed request\n")
        return 2
    sys.stdout.write(json.dumps(run_ladder(req).model_dump(mode="json")))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
