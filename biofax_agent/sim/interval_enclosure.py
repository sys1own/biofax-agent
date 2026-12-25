"""Outward-rounded interval Krawczyk root enclosure of the cyclic hybrid SCC blocks (Layer 3; G5 / G12).

The Python mirror of `rust_runtime/src/fixed_point_krawczyk.rs`, operation for operation: the same closed AST subset
(`const var add sub mul div neg pow exp ln sqrt asinh abs min max`), the same forward-mode interval AD Jacobian, the same
Krawczyk operator `K(Z) = m - C F(m) + (I - C J(Z))(Z - m)`, the same deterministic LIFO branch-and-prune with an explicit
box budget, the same interval Routh-Hurwitz / Gershgorin stability test. A point Newton solve proves that *a* root exists; this
module answers how many roots the declared state box contains and whether each one is stable.

Outward rounding is by `math.nextafter`: `+ - * /` and `sqrt` are correctly rounded in IEEE-754 so one ulp of widening is a
proof; `exp`, `ln` and `asinh` come from the platform libm (faithful, not correctly rounded) and are widened by `LIBM_ULPS`
ulp, a documented engineering margin. Any operator outside the subset, a division by an interval containing 0, `ln` / `sqrt` of
a non-positive range and an overflow never yield a guess: the box is bisected and, if it can never be decided, it is counted
`unresolved` and the gate fails closed (`INCONCLUSIVE_MULTISTABLE`).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from biofax_agent.composition.hybrid_wiring import runtime_blocks, runtime_equations
from biofax_agent.schemas.hybrid import CouplingMode, HybridDomain, HybridRootEnclosureReceipt, HybridSystemIR
from biofax_agent.sim.hybrid_runtime import (
    N_PARITY_POINTS,
    build_inputs,
    sample_hardware_box,
    solve_hybrid_point_python,
    typical_scales_from,
)
from biofax_agent.sim.native_runtime import native_status, solve_hybrid_enclosure_native

LIBM_ULPS = 4
DEFAULT_MAX_BOXES = 256
SPLIT_FRACTION = 0.4142135623730951  # sqrt(2) - 1: never splits exactly at a symmetric root
MIN_REL_WIDTH = 1e-13
STATE_BOX_FACTOR = 1e3  # the declared state box of a tear variable is [-B, B], B = 1e3 * max(|z*|, typical scale)
MAX_DEPTH = 64


def next_up(x: float) -> float:
    return math.nextafter(x, math.inf)


def next_down(x: float) -> float:
    return math.nextafter(x, -math.inf)


def _down_n(x: float, n: int) -> float:
    for _ in range(n):
        x = next_down(x)
    return x


def _up_n(x: float, n: int) -> float:
    for _ in range(n):
        x = next_up(x)
    return x


def _exp(x: float) -> float:
    try:
        return math.exp(x)
    except OverflowError:
        return math.inf


class EncErr(Exception):
    """`unsupported`: the operator can never be enclosed. Otherwise this box failed (bisect it)."""

    def __init__(self, msg: str, unsupported: bool = False) -> None:
        super().__init__(msg)
        self.msg = msg
        self.unsupported = unsupported


@dataclass(frozen=True)
class Iv:
    lo: float
    hi: float

    @staticmethod
    def point(x: float) -> Iv:
        return Iv(x, x)

    def is_bad(self) -> bool:
        return (
            self.lo != self.lo or self.hi != self.hi or math.isinf(self.lo) or math.isinf(self.hi) or self.lo > self.hi
        )

    def width(self) -> float:
        return next_up(self.hi - self.lo)

    def contains(self, x: float) -> bool:
        return self.lo <= x <= self.hi

    def mag(self) -> float:
        return max(abs(self.lo), abs(self.hi))

    def add(self, o: Iv) -> Iv:
        return Iv(next_down(self.lo + o.lo), next_up(self.hi + o.hi))

    def sub(self, o: Iv) -> Iv:
        return Iv(next_down(self.lo - o.hi), next_up(self.hi - o.lo))

    def neg(self) -> Iv:
        return Iv(-self.hi, -self.lo)

    def mul(self, o: Iv) -> Iv:
        p = [self.lo * o.lo, self.lo * o.hi, self.hi * o.lo, self.hi * o.hi]
        if any(v != v for v in p):
            return Iv(math.nan, math.nan)
        lo, hi = min(p), max(p)
        if lo == 0.0 and hi == 0.0:
            return Iv(0.0, 0.0)
        return Iv(next_down(lo), next_up(hi))

    def div(self, o: Iv) -> Iv | None:
        if o.lo <= 0.0 <= o.hi:
            return None
        return self.mul(Iv(next_down(1.0 / o.hi), next_up(1.0 / o.lo)))

    def sqr(self) -> Iv:
        a, b = self.lo * self.lo, self.hi * self.hi
        if self.lo >= 0.0:
            return Iv(max(next_down(a), 0.0), next_up(b))
        if self.hi <= 0.0:
            return Iv(max(next_down(b), 0.0), next_up(a))
        return Iv(0.0, next_up(max(a, b)))

    def powi(self, n: int) -> Iv | None:
        if n == 0:
            return Iv(1.0, 1.0)
        if n < 0:
            p = self.powi(-n)
            return None if p is None else Iv(1.0, 1.0).div(p)
        if n == 1:
            return self
        half = self.powi(n // 2)
        if half is None:
            return None
        return half.sqr() if n % 2 == 0 else half.sqr().mul(self)

    def exp(self) -> Iv:
        return Iv(max(_down_n(_exp(self.lo), LIBM_ULPS), 0.0), _up_n(_exp(self.hi), LIBM_ULPS))

    def ln(self) -> Iv | None:
        if not self.lo > 0.0:
            return None
        return Iv(_down_n(math.log(self.lo), LIBM_ULPS), _up_n(math.log(self.hi), LIBM_ULPS))

    def sqrt(self) -> Iv | None:
        if not self.lo >= 0.0:
            return None
        return Iv(max(next_down(math.sqrt(self.lo)), 0.0), next_up(math.sqrt(self.hi)))

    def asinh(self) -> Iv:
        return Iv(_down_n(math.asinh(self.lo), LIBM_ULPS), _up_n(math.asinh(self.hi), LIBM_ULPS))

    def abs(self) -> Iv:
        if self.lo >= 0.0:
            return self
        if self.hi <= 0.0:
            return self.neg()
        return Iv(0.0, self.mag())

    def hull(self, o: Iv) -> Iv:
        return Iv(min(self.lo, o.lo), max(self.hi, o.hi))

    def intersect(self, o: Iv) -> Iv | None:
        lo, hi = max(self.lo, o.lo), min(self.hi, o.hi)
        return Iv(lo, hi) if lo <= hi else None

    def in_interior(self, o: Iv) -> bool:
        return self.lo > o.lo and self.hi < o.hi


# ----------------------------------------------------------------------------------- forward-mode interval AD
@dataclass
class Dual:
    v: Iv
    g: list[Iv]

    def lift(self, v: Iv, d: Iv, op: str) -> Dual:
        return Dual(_chk(v, op), [_chk(d.mul(x), op) for x in self.g])

    def is_const_point(self) -> bool:
        return self.v.lo == self.v.hi and all(d.lo == 0.0 and d.hi == 0.0 for d in self.g)


def _chk(v: Iv, op: str) -> Iv:
    if v.is_bad():
        raise EncErr(f"{op}: non-finite or inverted interval")
    return v


def _konst(x: float, n: int) -> Dual:
    return Dual(Iv.point(x), [Iv.point(0.0)] * n)


def _d_add(a: Dual, b: Dual) -> Dual:
    return Dual(_chk(a.v.add(b.v), "add"), [_chk(x.add(y), "add") for x, y in zip(a.g, b.g, strict=True)])


def _d_sub(a: Dual, b: Dual) -> Dual:
    return Dual(_chk(a.v.sub(b.v), "sub"), [_chk(x.sub(y), "sub") for x, y in zip(a.g, b.g, strict=True)])


def _d_mul(a: Dual, b: Dual) -> Dual:
    return Dual(
        _chk(a.v.mul(b.v), "mul"),
        [_chk(x.mul(b.v).add(a.v.mul(y)), "mul") for x, y in zip(a.g, b.g, strict=True)],
    )


def _d_div(a: Dual, b: Dual) -> Dual:
    q = a.v.div(b.v)
    if q is None:
        raise EncErr("div: divisor interval contains 0")
    b2 = b.v.sqr()
    g: list[Iv] = []
    for x, y in zip(a.g, b.g, strict=True):
        r = x.mul(b.v).sub(a.v.mul(y)).div(b2)
        if r is None:
            raise EncErr("div: divisor interval contains 0")
        g.append(_chk(r, "div"))
    return Dual(_chk(q, "div"), g)


def _d_neg(a: Dual) -> Dual:
    return Dual(a.v.neg(), [x.neg() for x in a.g])


def _d_exp(a: Dual) -> Dual:
    e = _chk(a.v.exp(), "exp")
    return a.lift(e, e, "exp")


def _d_ln(a: Dual) -> Dual:
    ln = a.v.ln()
    if ln is None:
        raise EncErr("ln: argument interval not strictly positive")
    inv = Iv.point(1.0).div(a.v)
    if inv is None:
        raise EncErr("ln")
    return a.lift(ln, inv, "ln")


def _d_pow(a: Dual, y: Dual) -> Dual:
    if y.is_const_point() and y.v.lo == math.floor(y.v.lo) and abs(y.v.lo) <= 64.0:
        n = int(y.v.lo)
        v = a.v.powi(n)
        p = a.v.powi(n - 1)
        if v is None or p is None:
            raise EncErr("pow: negative power of an interval containing 0")
        return a.lift(v, p.mul(Iv.point(float(n))), "pow")
    return _d_exp(_d_mul(y, _d_ln(a)))  # x^y = exp(y ln x): needs x > 0 on the whole box


def _eval_dual(node: Any, dyn: dict[str, Dual], base: dict[str, float], n: int, depth: int = 0) -> Dual:
    if depth > MAX_DEPTH:
        raise EncErr("AST nested too deep", True)
    if not isinstance(node, dict) or not isinstance(node.get("op"), str):
        raise EncErr("AST node needs a string op", True)
    op = node["op"]
    if op == "const":
        v = node.get("value")
        if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
            raise EncErr("const needs a finite numeric value", True)
        return _konst(float(v), n)
    if op == "var":
        name = node.get("name")
        if not isinstance(name, str) or not name:
            raise EncErr("var needs a name", True)
        if name in dyn:
            d = dyn[name]
            return Dual(d.v, list(d.g))
        v = base.get(name)
        if v is None or not math.isfinite(v):
            raise EncErr(f"unbound variable '{name}'", True)
        return _konst(float(v), n)
    args = node.get("args")
    if not isinstance(args, list):
        raise EncErr(f"op '{op}' needs args", True)
    vals = [_eval_dual(a, dyn, base, n, depth + 1) for a in args]

    def need(lo: int, hi: int) -> None:
        if not lo <= len(vals) <= hi:
            raise EncErr(f"op '{op}' arity", True)

    if op in ("add", "mul"):
        need(2, 64)
        acc = vals[0]
        for y in vals[1:]:
            acc = _d_add(acc, y) if op == "add" else _d_mul(acc, y)
        return acc
    if op in ("min", "max"):
        need(2, 64)
        acc = vals[0]
        for y in vals[1:]:
            a, b = acc.v, y.v
            pick_a = a.hi <= b.lo if op == "min" else a.lo >= b.hi
            pick_b = b.hi <= a.lo if op == "min" else b.lo >= a.hi
            if pick_a:
                continue
            if pick_b:
                acc = y
                continue
            v = Iv(min(a.lo, b.lo), min(a.hi, b.hi)) if op == "min" else Iv(max(a.lo, b.lo), max(a.hi, b.hi))
            acc = Dual(v, [p.hull(q) for p, q in zip(acc.g, y.g, strict=True)])
        return acc
    if op == "sub":
        need(2, 2)
        return _d_sub(vals[0], vals[1])
    if op == "div":
        need(2, 2)
        return _d_div(vals[0], vals[1])
    if op == "pow":
        need(2, 2)
        return _d_pow(vals[0], vals[1])
    if op == "neg":
        need(1, 1)
        return _d_neg(vals[0])
    if op == "exp":
        need(1, 1)
        return _d_exp(vals[0])
    if op == "ln":
        need(1, 1)
        return _d_ln(vals[0])
    if op == "sqrt":
        need(1, 1)
        a = vals[0]
        r = a.v.sqrt()
        if r is None or not a.v.lo > 0.0:
            raise EncErr("sqrt: argument interval not strictly positive")
        d = Iv.point(0.5).div(r)
        if d is None:
            raise EncErr("sqrt")
        return a.lift(r, d, "sqrt")
    if op == "asinh":
        need(1, 1)
        a = vals[0]
        root = Iv.point(1.0).add(a.v.sqr()).sqrt()
        d = None if root is None else Iv.point(1.0).div(root)
        if d is None:
            raise EncErr("asinh")
        return a.lift(a.v.asinh(), d, "asinh")
    if op == "abs":
        need(1, 1)
        a = vals[0]
        d = Iv(1.0, 1.0) if a.v.lo >= 0.0 else Iv(-1.0, -1.0) if a.v.hi <= 0.0 else Iv(-1.0, 1.0)
        return a.lift(a.v.abs(), d, "abs")
    raise EncErr(f"operator '{op}' has no interval enclosure", True)


# ----------------------------------------------------------------------------------------------- residual system
@dataclass
class BlockSystem:
    eqs: dict[str, dict[str, Any]]
    tear: list[str]
    order: list[str]
    base: dict[str, float]

    def residual(self, z: list[Iv]) -> list[Dual]:
        n = len(self.tear)
        dyn: dict[str, Dual] = {}
        for k, name in enumerate(self.tear):
            g = [Iv.point(0.0)] * n
            g[k] = Iv.point(1.0)
            dyn[name] = Dual(z[k], g)
        for name in self.order:
            eq = self.eqs.get(name)
            if eq is None:
                raise EncErr(f"no equation for `{name}`", True)
            dyn[eq["target"]] = _eval_dual(eq["expr"], dyn, self.base, n)
        out: list[Dual] = []
        for name in self.tear:
            eq = self.eqs.get(name)
            if eq is None:
                raise EncErr(f"no equation for `{name}`", True)
            rhs = _eval_dual(eq["expr"], dyn, self.base, n)
            out.append(rhs if eq.get("form") == "RESIDUAL" else _d_sub(dyn[name], rhs))
        return out


# --------------------------------------------------------------------------------------- interval Hurwitz stability
STABLE, UNSTABLE, UNKNOWN = "CertifiedStable", "CertifiedUnstable", "Unknown"


def interval_hurwitz(a: list[Iv], n: int) -> str:
    """Eigenvalue half-plane of *every* matrix in the interval matrix `a` (row-major n x n); `Unknown` is the fail-closed answer."""
    if n == 0 or len(a) != n * n or any(x.is_bad() for x in a):
        return UNKNOWN
    if n == 1:
        return STABLE if a[0].hi < 0.0 else UNSTABLE if a[0].lo > 0.0 else UNKNOWN
    if n == 2:
        tr = a[0].add(a[3])
        det = a[0].mul(a[3]).sub(a[1].mul(a[2]))
        if tr.hi < 0.0 and det.lo > 0.0:
            return STABLE
        if tr.lo > 0.0 or det.hi < 0.0:
            return UNSTABLE
        return UNKNOWN
    all_left = all_right = True
    for i in range(n):
        r = 0.0
        for j in range(n):
            if j != i:
                r = next_up(r + a[i * n + j].mag())
        all_left = all_left and next_up(a[i * n + i].hi + r) < 0.0
        all_right = all_right and next_down(a[i * n + i].lo - r) > 0.0
    return STABLE if all_left else UNSTABLE if all_right else UNKNOWN


# --------------------------------------------------------------------------------------------------- Krawczyk
def _invert(m: list[float], n: int) -> list[float] | None:
    a = [0.0] * (n * 2 * n)
    for i in range(n):
        for j in range(n):
            a[i * 2 * n + j] = m[i * n + j]
        a[i * 2 * n + n + i] = 1.0
    w = 2 * n
    for c in range(n):
        p = c
        for r in range(c + 1, n):
            if abs(a[r * w + c]) > abs(a[p * w + c]):
                p = r
        if not abs(a[p * w + c]) > 1e-300 or not math.isfinite(a[p * w + c]):
            return None
        if p != c:
            for k in range(w):
                a[p * w + k], a[c * w + k] = a[c * w + k], a[p * w + k]
        piv = a[c * w + c]
        for k in range(w):
            a[c * w + k] /= piv
        for r in range(n):
            if r != c:
                f = a[r * w + c]
                if f != 0.0:
                    for k in range(w):
                        a[r * w + k] -= f * a[c * w + k]
    out = [a[i * w + n + j] for i in range(n) for j in range(n)]
    return out if all(math.isfinite(v) for v in out) else None


def _midpoint(b: Iv) -> float:
    return min(max(b.lo / 2.0 + b.hi / 2.0, b.lo), b.hi)


def _krawczyk_step(sys: BlockSystem, z: list[Iv]) -> tuple[str, Any]:
    """('discard', None) | ('unique', box) | ('refine', box) | ('undecided', reason). Raises EncErr(unsupported=True) when hopeless."""
    n = len(z)
    fz = sys.residual(z)
    if any(not d.v.contains(0.0) for d in fz):
        return "discard", None
    m = [_midpoint(b) for b in z]
    try:
        fm = sys.residual([Iv.point(x) for x in m])
    except EncErr as e:
        if e.unsupported:
            raise
        return "undecided", f"F(m): {e.msg}"
    jmid = [fz[i].g[j].lo / 2.0 + fz[i].g[j].hi / 2.0 for i in range(n) for j in range(n)]
    c = _invert(jmid, n)
    if c is None:
        return "undecided", "midpoint Jacobian is singular"
    k: list[Iv] = []
    for i in range(n):
        cf = Iv.point(0.0)
        for ll in range(n):
            cf = cf.add(Iv.point(c[i * n + ll]).mul(fm[ll].v))
        acc = Iv.point(m[i]).sub(cf)
        for j in range(n):
            cj = Iv.point(0.0)
            for ll in range(n):
                cj = cj.add(Iv.point(c[i * n + ll]).mul(fz[ll].g[j]))
            mij = Iv.point(1.0 if i == j else 0.0).sub(cj)
            acc = acc.add(mij.mul(z[j].sub(Iv.point(m[j]))))
        if acc.is_bad():
            return "undecided", "Krawczyk image is not finite"
        k.append(acc)
    inter: list[Iv] = []
    for i in range(n):
        x = k[i].intersect(z[i])
        if x is None:
            return "discard", None
        inter.append(x)
    if all(k[i].in_interior(z[i]) for i in range(n)):
        return "unique", inter
    return "refine", inter


def _rel_widths(z: list[Iv], z0: list[Iv]) -> list[float]:
    return [a.width() / b.width() if b.width() > 0.0 else 0.0 for a, b in zip(z, z0, strict=True)]


def krawczyk_enclose(sys: BlockSystem, z0: list[Iv], max_boxes: int = DEFAULT_MAX_BOXES) -> dict[str, Any]:
    """Deterministic Krawczyk branch-and-prune over `z0`; never evaluates more than `max_boxes` boxes. Returns the RootEnclosureSet."""
    n = len(z0)
    stack: list[list[Iv]] = [list(z0)]
    roots: list[list[Iv]] = []
    unresolved = processed = 0
    reason: list[str | None] = [None]

    def note(m: str) -> None:
        if reason[0] is None:
            reason[0] = m

    def bisect(z: list[Iv], why: str) -> None:
        nonlocal unresolved
        w = _rel_widths(z, z0)
        j = 0
        for k in range(1, len(w)):
            if w[k] > w[j]:
                j = k
        if not w or w[j] <= MIN_REL_WIDTH:
            unresolved += 1
            note(f"a box reached the resolution floor undecided ({why})")
            return
        mid = min(max(z[j].lo + SPLIT_FRACTION * (z[j].hi - z[j].lo), z[j].lo), z[j].hi)
        if not (z[j].lo < mid < z[j].hi):
            unresolved += 1
            note(f"a box cannot be bisected further ({why})")
            return
        upper, lower = list(z), list(z)
        upper[j] = Iv(mid, upper[j].hi)
        lower[j] = Iv(lower[j].lo, mid)
        stack.append(upper)
        stack.append(lower)  # popped first: lower half first

    while stack:
        z = stack.pop()
        if processed >= max_boxes:
            unresolved += 1 + len(stack)
            stack.clear()
            note(f"box budget {max_boxes} exhausted")
            break
        processed += 1
        try:
            kind, val = _krawczyk_step(sys, z)
        except EncErr as e:
            if e.unsupported:
                unresolved += 1 + len(stack)
                stack.clear()
                note(e.msg)
                break
            kind, val = "undecided", e.msg
        if kind == "discard":
            continue
        if kind == "unique":
            cur = val
            for _ in range(24):
                try:
                    k2, nxt = _krawczyk_step(sys, cur)
                except EncErr:
                    break
                if k2 not in ("unique", "refine"):
                    break
                shrunk = any(nxt[i].width() < 0.99 * cur[i].width() for i in range(n))
                cur = nxt
                if not shrunk:
                    break
            roots.append(cur)
        elif kind == "refine":
            mc = max(_rel_widths(val, z0), default=0.0)
            mz = max(_rel_widths(z, z0), default=0.0)
            if mc < 0.5 * mz:
                stack.append(val)
            else:
                bisect(val, "no contraction")
        else:
            bisect(z, val)
    roots.sort(key=lambda b: [x.lo for x in b])
    root_stability: list[str] = []
    for r in roots:
        try:
            f = sys.residual(r)
            a = [f[i].g[j].neg() for i in range(n) for j in range(n)]  # relaxation z' = -F(z)
            root_stability.append(interval_hurwitz(a, n))
        except EncErr:
            root_stability.append(UNKNOWN)
    if not root_stability:
        stability = UNKNOWN
    elif all(s == STABLE for s in root_stability):
        stability = STABLE
    elif all(s == UNSTABLE for s in root_stability):
        stability = UNSTABLE
    else:
        stability = UNKNOWN
    return {
        "roots": [[[x.lo, x.hi] for x in b] for b in roots], "unique_flags": [True] * len(roots), "unresolved_boxes": unresolved,
        "stability": stability, "root_stability": root_stability, "boxes_processed": processed, "max_boxes": max_boxes,
        "incomplete_reason": reason[0],
    }


# ------------------------------------------------------------------------------------------------------ driver
def state_box(tear: list[str], values: dict[str, float], typical: dict[str, float]) -> dict[str, list[float]]:
    """The declared state box of each tear variable: symmetric, `STATE_BOX_FACTOR` x its magnitude (converged value / typical scale)."""
    out: dict[str, list[float]] = {}
    for t in tear:
        scale = max(abs(values.get(t, 0.0)), typical.get(t, 0.0))
        if not (math.isfinite(scale) and scale > 0.0):
            scale = 1.0
        b = STATE_BOX_FACTOR * scale
        out[t] = [-b, b]
    return out


def enclose_block_python(eqs: dict[str, dict[str, Any]], blk: dict[str, Any], base: dict[str, float], box: dict[str, list[float]], max_boxes: int) -> dict[str, Any]:
    tear, order = (list(blk["tear"]), list(blk["order"])) if blk["tear"] else (list(blk["nodes"]), [])
    sysm = BlockSystem(eqs, tear, order, base)
    return krawczyk_enclose(sysm, [Iv(box[t][0], box[t][1]) for t in tear], max_boxes)


def tol_in(value: float, typical: float) -> float:
    """Slack when asking whether the Newton root lies inside its certified enclosure (the Newton tolerance, not a proof margin)."""
    return 1e-9 * max(abs(value), typical, 1e-300)


def _overlap(a: list[list[float]], b: list[list[float]]) -> bool:
    return all(max(x[0], y[0]) <= min(x[1], y[1]) for x, y in zip(a, b, strict=True))


def _agree(py: dict[str, Any], rs: dict[str, Any]) -> bool:
    if len(py["roots"]) != len(rs["roots"]) or py["unresolved_boxes"] != rs["unresolved_boxes"] or py["stability"] != rs["stability"]:
        return False
    return all(_overlap(a, b) for a, b in zip(py["roots"], rs["roots"], strict=True))


def run_root_enclosure(
    ir: HybridSystemIR, ports: dict[str, float], typical: dict[str, float] | None = None, max_boxes: int = DEFAULT_MAX_BOXES,
    n_points: int = N_PARITY_POINTS, seed: int = 42,
) -> HybridRootEnclosureReceipt | None:
    """Level 3b: enclose the roots of every cyclic SCC at the nominal point and the deterministic hardware points.

    Returns `None` when the IR has no cyclic SCC (nothing to enclose). Never raises for numerical failure: the receipt status is
    `UNIQUE_ROOT` only if every enclosed point had exactly one root, no undecided box, a matching Rust result and a Newton root
    inside the enclosure; `MULTISTABLE` / `UNRESOLVED` / `MISMATCH` otherwise. Raises `NativeRuntimeUnavailable` without the runtime.
    """
    cyc = [b for b in runtime_blocks(ir) if b["cyclic"]]
    if not cyc:
        return None
    st = native_status()
    if not st["available"]:
        from biofax_agent.sim.native_runtime import NativeRuntimeUnavailable

        raise NativeRuntimeUnavailable(str(st.get("detail", "Rust runtime unavailable")))
    typical = typical or {}
    eqs_list = runtime_equations(ir, typical)
    eqs = {e["target"]: e for e in eqs_list}
    solved: list[dict[str, float]] = []
    unsolved = 0
    for hw in sample_hardware_box(ir, n_points, seed):
        res = solve_hybrid_point_python(ir, build_inputs(ir, ports, hw), typical_scales=typical)
        if res.status == "OK":
            solved.append(res.values)
        else:
            unsolved += 1
    per_point: list[dict[str, Any]] = []
    nominal: list[dict[str, Any]] = []
    max_roots = unres = 0
    agree = True
    newton_inside = True
    roots_stab: list[str] = []
    for bi, blk in enumerate(cyc):
        tear = list(blk["tear"]) if blk["tear"] else list(blk["nodes"])
        boxes = [state_box(tear, v, typical or typical_scales_from(ir, v)) for v in solved]
        py = [enclose_block_python(eqs, blk, v, bx, max_boxes) for v, bx in zip(solved, boxes, strict=True)]
        rs = solve_hybrid_enclosure_native({
            "equations": eqs_list, "block": blk, "max_boxes": max_boxes,
            "points": [{"env": v, "state_box": bx} for v, bx in zip(solved, boxes, strict=True)],
        })["results"]
        for pi, (p, r, v, bx) in enumerate(zip(py, rs, solved, boxes, strict=True)):
            same = _agree(p, r)
            agree = agree and same
            n_roots = len(p["roots"])
            max_roots = max(max_roots, n_roots, len(r["roots"]))
            unres += max(p["unresolved_boxes"], r["unresolved_boxes"])
            if n_roots == 1:
                inside = all(
                    p["roots"][0][k][0] - tol_in(v[t], typical.get(t, 0.0)) <= v[t] <= p["roots"][0][k][1] + tol_in(v[t], typical.get(t, 0.0))
                    for k, t in enumerate(tear)
                )
                newton_inside = newton_inside and inside
            roots_stab.extend(p["root_stability"])
            per_point.append({
                "point": pi, "block": bi, "n_roots": n_roots, "unresolved_boxes": p["unresolved_boxes"], "stability": p["stability"],
                "rust_agrees": same,
            })
            if pi == 0:
                nominal.append({
                    "block": bi, "tear": tear, "state_box": bx, "roots": p["roots"], "unique_flags": p["unique_flags"],
                    "unresolved_boxes": p["unresolved_boxes"], "stability": p["stability"], "root_stability": p["root_stability"],
                    "boxes_processed": p["boxes_processed"], "incomplete_reason": p["incomplete_reason"],
                })
    if not solved:
        status, detail = "UNRESOLVED", "no operating point converged, so no root could be enclosed"
    elif not agree:
        status, detail = "MISMATCH", "the Python mirror and the Rust runtime disagree on the enclosure"
    elif unres > 0:
        status, detail = "UNRESOLVED", f"{unres} state-box region(s) could not be decided (budget {max_boxes} boxes per point)"
    elif max_roots > 1:
        status, detail = "MULTISTABLE", f"up to {max_roots} distinct roots lie inside the declared state box"
    elif not newton_inside:
        status, detail = "UNRESOLVED", "the Newton solution is not inside the certified unique-root enclosure"
    elif max_roots == 0:
        status, detail = "UNRESOLVED", "no root was enclosed inside the declared state box"
    else:
        status, detail = "UNIQUE_ROOT", "exactly one root in the declared state box at every enclosed point"
    if not roots_stab:
        stability = UNKNOWN
    elif all(s == STABLE for s in roots_stab):
        stability = STABLE
    elif all(s == UNSTABLE for s in roots_stab):
        stability = UNSTABLE
    else:
        stability = UNKNOWN
    return HybridRootEnclosureReceipt(
        domain=HybridDomain(ir.domain), coupling_mode=CouplingMode(ir.coupling_mode), status=status, n_points=len(solved),  # type: ignore[arg-type]
        n_points_unsolved=unsolved, n_cyclic_blocks=len(cyc), max_roots=max_roots, unresolved_boxes=unres,
        stability=stability, max_boxes=max_boxes, state_box_factor=STATE_BOX_FACTOR, python_rust_agree=agree,  # type: ignore[arg-type]
        runtime_version=str(st.get("version", "")), detail=detail, nominal=nominal, per_point=per_point,
    ).sealed()


__all__ = [
    "Iv", "BlockSystem", "krawczyk_enclose", "interval_hurwitz", "run_root_enclosure", "enclose_block_python", "state_box",
    "next_up", "next_down", "STATE_BOX_FACTOR", "DEFAULT_MAX_BOXES",
]
