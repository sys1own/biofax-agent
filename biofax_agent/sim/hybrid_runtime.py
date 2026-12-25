"""Coupled process-engineering runtime (Layer 3): Python reference oracle, Rust differential parity, joint Pareto.

The Python oracle mirrors `hybrid_eval.rs` / `scc_solver.rs` operation for operation (same Jacobian stencil, same
Deuflhard damping rule, same Type-II Anderson fallback), so a 32-point Rust-vs-Python comparison is a real differential
test of two independent implementations of one specification.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from biofax_agent.composition.hybrid_wiring import (
    AstEvalError,
    eval_ast_safe,
    runtime_blocks,
    runtime_equations,
)
from biofax_agent.schemas.errors import HybridSolverError
from biofax_agent.schemas.hybrid import CouplingMode, HybridParityReceipt, HybridSystemIR
from biofax_agent.sim.native_runtime import native_status, solve_hybrid_batch_native

RESIDUAL_TOL = 1e-12
TOL_ACYCLIC = 1e-8
TOL_CYCLIC = 1e-6
N_PARITY_POINTS = 32


# --------------------------------------------------------------------------------------------- solver (port)
class SolveFailure(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class SolveReport:
    x: list[float]
    residual_inf: float
    newton_iters: int = 0
    anderson_iters: int = 0
    used_anderson: bool = False


@dataclass(frozen=True)
class NewtonParams:
    max_newton_iters: int = 60
    residual_tol: float = RESIDUAL_TOL
    lambda_min: float = 1e-6
    cond_max: float = 1e12
    anderson_depth: int = 6
    anderson_max_iters: int = 200
    anderson_beta: float = 0.5


def _norm_inf(v: list[float]) -> float:
    m = 0.0
    for x in v:
        if x != x:
            return math.nan
        m = max(m, abs(x))
    return m


def _norm2(v: list[float]) -> float:
    s = 0.0
    for x in v:
        s += x * x
    return math.sqrt(s)


class _Lu:
    def __init__(self, a: list[float], n: int, piv: list[int]) -> None:
        self.a, self.n, self.piv = a, n, piv

    @staticmethod
    def factor(a_in: list[float], n: int) -> _Lu | None:
        a = list(a_in)
        piv = list(range(n))
        scale = 0.0
        for x in a:
            scale = max(scale, abs(x))
        if not math.isfinite(scale) or scale == 0.0:
            return None
        for k in range(n):
            p, best = k, abs(a[k * n + k])
            for i in range(k + 1, n):
                v = abs(a[i * n + k])
                if v > best:
                    best, p = v, i
            if best <= scale * 1e-14:
                return None
            if p != k:
                for j in range(n):
                    a[k * n + j], a[p * n + j] = a[p * n + j], a[k * n + j]
                piv[k], piv[p] = piv[p], piv[k]
            d = a[k * n + k]
            for i in range(k + 1, n):
                f = a[i * n + k] / d
                a[i * n + k] = f
                for j in range(k + 1, n):
                    a[i * n + j] -= f * a[k * n + j]
        return _Lu(a, n, piv)

    def solve(self, b: list[float]) -> list[float]:
        n = self.n
        x = [b[p] for p in self.piv]
        for i in range(n):
            for j in range(i):
                x[i] -= self.a[i * n + j] * x[j]
        for i in range(n - 1, -1, -1):
            for j in range(i + 1, n):
                x[i] -= self.a[i * n + j] * x[j]
            x[i] /= self.a[i * n + i]
        return x

    def cond1(self, a_orig: list[float]) -> float:
        n = self.n
        anorm = 0.0
        for j in range(n):
            s = 0.0
            for i in range(n):
                s += abs(a_orig[i * n + j])
            anorm = max(anorm, s)
        inorm = 0.0
        for j in range(n):
            e = [0.0] * n
            e[j] = 1.0
            col = self.solve(e)
            t = 0.0
            for x in col:
                t += abs(x)
            inorm = max(inorm, t)
        return anorm * inorm


RUIZ_SWEEPS = 5  # deterministic Ruiz equilibration sweeps (mirrored exactly by `scc_solver::ruiz_equilibrate`)
FD_STEP = 6.055454452393343e-6  # eps^(1/3): central-difference step relative to max(|x_j|, typical_scale_j)


def _typical(typical: list[float] | None, j: int) -> float:
    t = typical[j] if typical is not None and j < len(typical) else 1.0
    return t if math.isfinite(t) and t > 0.0 else 1.0


def _fd_jacobian(f: Any, x: list[float], fx: list[float], typical: list[float] | None = None) -> list[float]:
    """Central-difference Jacobian with h_j = eps^(1/3) * max(|x_j|, typical_scale_j); the default typical scale 1 is the legacy stencil."""
    n, m = len(x), len(fx)
    jac = [0.0] * (m * n)
    xp = list(x)
    for j in range(n):
        h = FD_STEP * max(abs(x[j]), _typical(typical, j))
        xp[j] = x[j] + h
        fp = f(xp)
        xp[j] = x[j] - h
        fm = f(xp)
        xp[j] = x[j]
        for i in range(m):
            jac[i * n + j] = (fp[i] - fm[i]) / (2.0 * h)
    return jac


def ruiz_equilibrate(jac: list[float], m: int, n: int) -> tuple[list[float], list[float], list[float]]:
    """Diagonal Ruiz equilibration: returns (dr, dc, Js) with Js = diag(1/dr) J diag(1/dc), rows and columns of unit infinity norm.

    Simultaneous row/column infinity-norm scaling by their square roots, `RUIZ_SWEEPS` times (G7). Deterministic and operation-for-
    operation identical to the Rust implementation. A zero row/column keeps scale 1 (the LU then reports the singular Jacobian).
    """
    dr, dc = [1.0] * m, [1.0] * n
    js = list(jac)
    for _ in range(RUIZ_SWEEPS):
        rs, cs = [1.0] * m, [1.0] * n
        for i in range(m):
            mx = 0.0
            for j in range(n):
                mx = max(mx, abs(js[i * n + j]))
            if mx > 0.0:
                rs[i] = math.sqrt(mx)
        for j in range(n):
            mx = 0.0
            for i in range(m):
                mx = max(mx, abs(js[i * n + j]))
            if mx > 0.0:
                cs[j] = math.sqrt(mx)
        for i in range(m):
            for j in range(n):
                js[i * n + j] = js[i * n + j] / (rs[i] * cs[j])
        for i in range(m):
            dr[i] *= rs[i]
        for j in range(n):
            dc[j] *= cs[j]
    return dr, dc, js


def _scaled_residual_max(fx: list[float], dr: list[float]) -> float:
    """max_i |f_i| / dr_i, +inf if any entry is NaN."""
    m = 0.0
    for v, d in zip(fx, dr):
        if v != v:
            return math.inf
        m = max(m, abs(v) / d)
    return m


def _scaled_residual_ok(fx: list[float], dr: list[float], tol: float) -> bool:
    """Equilibrated convergence test: max_i |f_i| / dr_i <= tol (dr_i is the natural magnitude of equation i, so this is unit-free)."""
    return _scaled_residual_max(fx, dr) <= tol


def _deuflhard_newton(f: Any, x0: list[float], p: NewtonParams, typical: list[float] | None = None) -> SolveReport:
    """Deuflhard damped Newton on the Ruiz-equilibrated system (G7): the Jacobian is scaled to Js = Dr^-1 J Dc^-1 *before* the
    conditioning check and the LU, the step is y = Js^-1 (-Dr^-1 f), dx = Dc^-1 y, and the monotonicity test uses the scaled norms."""
    n = len(x0)
    x = list(x0)
    fx = f(x)
    lam = 1.0
    last_dr: list[float] | None = None
    for k in range(p.max_newton_iters):
        r = _norm_inf(fx)
        if not math.isfinite(r):
            raise SolveFailure("NON_FINITE")
        if r == 0.0:
            return SolveReport(x, r, newton_iters=k)
        jac = _fd_jacobian(f, x, fx, typical)
        if any(not math.isfinite(v) for v in jac):
            raise SolveFailure("NON_FINITE")
        dr, dc, js = ruiz_equilibrate(jac, n, n)
        last_dr = dr
        lu = _Lu.factor(js, n)
        if lu is None:
            raise SolveFailure("SINGULAR_JACOBIAN")
        cond = lu.cond1(js)
        if not math.isfinite(cond) or cond > p.cond_max:
            raise SolveFailure("ILL_CONDITIONED")
        if _scaled_residual_ok(fx, dr, p.residual_tol):
            # One polishing Newton step (G7), mirrored op for op in scc_solver.rs; kept only if it does not increase the residual.
            yp = lu.solve([-v / d for v, d in zip(fx, dr)])
            xp = [a + yy / c for a, yy, c in zip(x, yp, dc)]
            fp = f(xp)
            if all(math.isfinite(v) for v in fp) and _scaled_residual_max(fp, dr) <= _scaled_residual_max(fx, dr):
                return SolveReport(xp, _norm_inf(fp), newton_iters=k + 1)
            return SolveReport(x, r, newton_iters=k)
        y = lu.solve([-v / d for v, d in zip(fx, dr)])
        yn = _norm2(y)
        if not math.isfinite(yn):
            raise SolveFailure("NON_FINITE")
        if yn == 0.0:
            raise SolveFailure("LINE_SEARCH_FAILED")
        dx = [yy / c for yy, c in zip(y, dc)]
        lam = min(lam * 4.0, 1.0)
        while True:
            xt = [a + lam * d for a, d in zip(x, dx)]
            ft = f(xt)
            rt = _norm_inf(ft)
            if math.isfinite(rt):
                dbar = lu.solve([-v / d for v, d in zip(ft, dr)])
                theta = _norm2(dbar) / yn
                if theta < 1.0 - lam / 4.0 or _scaled_residual_ok(ft, dr, p.residual_tol):
                    x, fx = xt, ft
                    break
            lam *= 0.5
            if lam < p.lambda_min:
                raise SolveFailure("LINE_SEARCH_FAILED")
    r = _norm_inf(fx)
    if last_dr is not None and _scaled_residual_ok(fx, last_dr, p.residual_tol):
        return SolveReport(x, r, newton_iters=p.max_newton_iters)
    raise SolveFailure("MAX_ITERS")


def _anderson(f: Any, x0: list[float], p: NewtonParams) -> SolveReport:
    n = len(x0)
    x = list(x0)
    xs: list[list[float]] = []
    gs: list[list[float]] = []
    for k in range(p.anderson_max_iters):
        res = f(x)
        rn = _norm_inf(res)
        if not math.isfinite(rn):
            raise SolveFailure("NON_FINITE")
        if rn <= p.residual_tol:
            return SolveReport(x, rn, anderson_iters=k, used_anderson=True)
        xs.append(list(x))
        gs.append(list(res))
        if len(xs) > p.anderson_depth + 1:
            xs.pop(0)
            gs.pop(0)
        mk = len(xs) - 1
        nxt = [x[i] + p.anderson_beta * res[i] for i in range(n)]
        if mk > 0:
            df = [[gs[j + 1][i] - gs[j][i] for i in range(n)] for j in range(mk)]
            dxs = [[xs[j + 1][i] - xs[j][i] for i in range(n)] for j in range(mk)]
            ata = [0.0] * (mk * mk)
            atb = [0.0] * mk
            for a in range(mk):
                for b in range(mk):
                    s = 0.0
                    for i in range(n):
                        s += df[a][i] * df[b][i]
                    ata[a * mk + b] = s
                ata[a * mk + a] *= 1.0 + 1e-10
                t = 0.0
                for i in range(n):
                    t += df[a][i] * res[i]
                atb[a] = t
            lu = _Lu.factor(ata, mk)
            if lu is not None:
                gamma = lu.solve(atb)
                for i in range(n):
                    xa, fa = x[i], res[i]
                    for j in range(mk):
                        xa -= gamma[j] * dxs[j][i]
                        fa -= gamma[j] * df[j][i]
                    nxt[i] = xa + p.anderson_beta * fa
        x = nxt
    res = f(x)
    rn = _norm_inf(res)
    if math.isfinite(rn) and rn <= p.residual_tol:
        return SolveReport(x, rn, anderson_iters=p.anderson_max_iters, used_anderson=True)
    raise SolveFailure("MAX_ITERS")


def solve_scc(f: Any, x0: list[float], p: NewtonParams | None = None, typical: list[float] | None = None) -> SolveReport:
    """Newton first; any failure falls back to Anderson; if both fail the Newton failure is reported."""
    p = p or NewtonParams()
    try:
        return _deuflhard_newton(f, x0, p, typical)
    except SolveFailure as newton_failure:
        try:
            return _anderson(f, x0, p)
        except SolveFailure:
            raise newton_failure from None


# ---------------------------------------------------------------------------------------------- point solve
@dataclass
class PointResult:
    status: str  # "OK" | "FAILED"
    values: dict[str, float] = field(default_factory=dict)
    failure: str | None = None
    max_residual: float = math.nan
    newton_iters: int = 0
    anderson_iters: int = 0
    used_anderson: bool = False


def _eq_residual(eq: dict[str, Any], env: dict[str, float]) -> float:
    try:
        v = eval_ast_safe(eq["expr"], env)
    except AstEvalError:
        return math.nan
    return v if eq["form"] == "RESIDUAL" else env.get(eq["target"], math.nan) - v


def solve_hybrid_point_python(
    ir: HybridSystemIR, inputs: dict[str, float], residual_tol: float = RESIDUAL_TOL, typical_scales: dict[str, float] | None = None
) -> PointResult:
    """Reference solve of one operating point (never raises for numerical failure: returns status FAILED with a code).

    `typical_scales` (tear variable -> declared typical magnitude) sets the scale-aware finite-difference step (G7)."""
    eqs = {e["target"]: e for e in runtime_equations(ir, typical_scales)}
    env = dict(inputs)
    max_res, newton, anderson, used = 0.0, 0, 0, False
    try:
        for blk in runtime_blocks(ir):
            nodes = blk["nodes"]
            if not blk["cyclic"] and len(nodes) == 1 and eqs[nodes[0]]["form"] != "RESIDUAL":
                eq = eqs[nodes[0]]
                try:
                    env[eq["target"]] = eval_ast_safe(eq["expr"], env)
                except AstEvalError as exc:
                    return PointResult("FAILED", failure=f"EVAL_ERROR: {eq['target']} ({exc})")
                continue
            tear, order = (blk["tear"], blk["order"]) if blk["tear"] else (list(nodes), [])
            guess = [env[n] if n in env else float(eqs[n].get("guess") or 1.0) for n in tear]

            def f(x: list[float], tear: list[str] = tear, order: list[str] = order) -> list[float]:
                e = dict(env)
                for k, n in enumerate(tear):
                    e[n] = x[k]
                for n in order:
                    try:
                        e[n] = eval_ast_safe(eqs[n]["expr"], e)
                    except AstEvalError:
                        return [math.nan] * len(tear)
                return [_eq_residual(eqs[n], e) for n in tear]

            typical = [float(eqs[n].get("typical_scale") or 1.0) for n in tear]
            rep = solve_scc(f, guess, NewtonParams(residual_tol=residual_tol), typical)
            for k, n in enumerate(tear):
                env[n] = rep.x[k]
            for n in order:
                env[n] = eval_ast_safe(eqs[n]["expr"], env)
            max_res = max(max_res, rep.residual_inf)
            newton += rep.newton_iters
            anderson += rep.anderson_iters
            used = used or rep.used_anderson
    except SolveFailure as sf:
        return PointResult("FAILED", failure=sf.code)
    except AstEvalError as exc:
        return PointResult("FAILED", failure=f"EVAL_ERROR: {exc}")
    if any(not math.isfinite(v) for v in env.values()):
        return PointResult("FAILED", failure="NON_FINITE")
    return PointResult("OK", env, None, max_res, newton, anderson, used)


def native_request(
    ir: HybridSystemIR, points: list[dict[str, float]], residual_tol: float = RESIDUAL_TOL, typical_scales: dict[str, float] | None = None
) -> dict[str, Any]:
    return {
        "equations": runtime_equations(ir, typical_scales), "blocks": runtime_blocks(ir), "points": [{"inputs": p} for p in points],
        "residual_tol": residual_tol,
    }


def typical_scales_from(ir: HybridSystemIR, values: dict[str, float]) -> dict[str, float]:
    """Declared typical magnitudes of the tear variables = |value| at the nominal (hardware / prior default) operating point."""
    out: dict[str, float] = {}
    for t in ir.tear_variables:
        v = values.get(t)
        if v is not None and math.isfinite(v) and v != 0.0:
            out[t] = abs(float(v))
    return out


def solve_hybrid_batch_rust(ir: HybridSystemIR, points: list[dict[str, float]], typical_scales: dict[str, float] | None = None) -> list[PointResult]:
    out = solve_hybrid_batch_native(native_request(ir, points, RESIDUAL_TOL, typical_scales))
    res: list[PointResult] = []
    for r in out["results"]:
        mr = r.get("max_residual")
        res.append(PointResult(r["status"], {k: float(v) for k, v in (r.get("values") or {}).items()}, r.get("failure"),
                               math.nan if mr is None else float(mr), int(r.get("newton_iters", 0)), int(r.get("anderson_iters", 0)),
                               bool(r.get("used_anderson", False))))
    return res


# ------------------------------------------------------------------------------------------ inputs & sampling
def port_inputs(ir: HybridSystemIR, v_prod: float, mu: float) -> dict[str, float]:
    """Metabolic port values keyed by the bridges' `source_model_port` (v_prod in mmol/gDW/h, mu in 1/h)."""
    avail = {"v_prod": float(v_prod), "mu": float(mu)}
    out: dict[str, float] = {}
    for b in ir.port_bridges:
        if b.source_model_port not in avail:
            raise HybridSolverError(f"bridge '{b.bridge_id}' reads unknown metabolic port '{b.source_model_port}'", "UNKNOWN_PORT")
        out[b.source_model_port] = avail[b.source_model_port]
    return out


def nominal_hardware(ir: HybridSystemIR) -> dict[str, float]:
    return {h.name: h.default_value for h in ir.hardware_vars}


def prior_values(ir: HybridSystemIR) -> dict[str, float]:
    return {p.name: p.default_value for p in ir.empirical_priors}


def build_inputs(ir: HybridSystemIR, ports: dict[str, float], hardware: dict[str, float] | None = None) -> dict[str, float]:
    hw = nominal_hardware(ir)
    hw.update({k: float(v) for k, v in (hardware or {}).items() if k in hw})
    return {**ports, **prior_values(ir), **hw}


def _splitmix64(state: int) -> int:
    z = (state + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return z ^ (z >> 31)


def sample_hardware_box(ir: HybridSystemIR, n: int, seed: int = 42, include_nominal: bool = True) -> list[dict[str, float]]:
    """Deterministic SplitMix64 sample of the hardware hyperbox (log-uniform for wide positive ranges)."""
    pts: list[dict[str, float]] = [nominal_hardware(ir)] if include_nominal else []
    state = seed
    hw = list(ir.hardware_vars)
    while len(pts) < n:
        pt: dict[str, float] = {}
        for h in hw:
            state = _splitmix64(state)
            u = (state >> 11) * (1.0 / (1 << 53))
            if h.lo > 0 and h.hi / h.lo > 100.0:
                pt[h.name] = math.exp(math.log(h.lo) + u * (math.log(h.hi) - math.log(h.lo)))
            else:
                pt[h.name] = h.lo + u * (h.hi - h.lo)
        pts.append(pt)
    return pts[:n]


# ------------------------------------------------------------------------------------------------ parity
def _compare(a: PointResult, b: PointResult) -> tuple[bool, float, float]:
    if a.status != b.status:
        return False, math.inf, math.inf
    if a.status != "OK":
        return True, 0.0, 0.0
    max_rel = max_abs = 0.0
    for k, va in a.values.items():
        if k not in b.values:
            return False, math.inf, math.inf
        vb = b.values[k]
        d = abs(va - vb)
        scale = max(abs(va), abs(vb))
        max_abs = max(max_abs, d)
        if d > 0.0:
            max_rel = max(max_rel, d / scale if scale > 0 else math.inf)
    return True, max_rel, max_abs


def run_hybrid_32pt_parity(
    ir: HybridSystemIR, ports: dict[str, float], seed: int = 42, typical_scales: dict[str, float] | None = None
) -> HybridParityReceipt:
    """32 deterministic hardware points solved by the Python oracle AND the compiled Rust runtime; sealed under 0x42."""
    st = native_status()
    if not st["available"]:
        from biofax_agent.sim.native_runtime import NativeRuntimeUnavailable

        raise NativeRuntimeUnavailable(str(st.get("detail", "Rust runtime unavailable")))
    hws = sample_hardware_box(ir, N_PARITY_POINTS, seed)
    inputs = [build_inputs(ir, ports, hw) for hw in hws]
    rust = solve_hybrid_batch_rust(ir, inputs, typical_scales)
    py = [solve_hybrid_point_python(ir, i, RESIDUAL_TOL, typical_scales) for i in inputs]
    status_match, max_rel, max_abs = True, 0.0, 0.0
    for a, b in zip(py, rust):
        ok, rel, ab = _compare(a, b)
        status_match = status_match and ok
        max_rel, max_abs = max(max_rel, rel), max(max_abs, ab)
    n_ok = sum(1 for p in py if p.status == "OK")
    cyclic = ir.coupling_mode == CouplingMode.BIDIRECTIONAL_FEEDBACK
    tol = TOL_CYCLIC if cyclic else TOL_ACYCLIC
    passed = bool(status_match and max_rel <= tol and n_ok >= N_PARITY_POINTS // 2)
    return HybridParityReceipt(
        domain=ir.domain, coupling_mode=ir.coupling_mode, n_points=N_PARITY_POINTS, status_match=status_match,
        max_rel_err=max_rel if math.isfinite(max_rel) else 1e300, max_abs_err=max_abs if math.isfinite(max_abs) else 1e300,
        tolerance=tol, passed=passed, runtime_version=str(st.get("version", "")),
    ).sealed()


# ---------------------------------------------------------------------------------------- constraints & Pareto
def evaluate_constraints(ir: HybridSystemIR, values: dict[str, float]) -> list[dict[str, Any]]:
    out = []
    for c in ir.constraints:
        v = values.get(c.metric_var)
        ok = v is not None and (v <= c.threshold if c.comparator == "<=" else v >= c.threshold)
        out.append({"constraint_id": c.constraint_id, "metric_var": c.metric_var, "comparator": c.comparator, "threshold": c.threshold,
                    "value": v, "unit": c.unit, "origin": c.origin, "satisfied": bool(ok)})
    return out


def hardware_domain_violations(ir: HybridSystemIR, hardware: dict[str, float]) -> list[str]:
    """Per-variable violation strings for any hardware setpoint outside the certified box [lo, hi] (empty list = in domain)."""
    by = {h.name: h for h in ir.hardware_vars}
    out: list[str] = []
    for k, v in hardware.items():
        h = by.get(k)
        if h is None:
            continue
        if not (h.lo <= float(v) <= h.hi):
            out.append(f"{k}={float(v):g} {h.unit} is outside the certified box [{h.lo:g}, {h.hi:g}]")
    return out


def _objective_vector(ir: HybridSystemIR, values: dict[str, float]) -> list[float]:
    return [(-values[o.metric_var] if o.direction == "MAXIMIZE" else values[o.metric_var]) for o in ir.objectives]


def non_dominated(vectors: list[list[float]]) -> list[int]:
    keep: list[int] = []
    for i, a in enumerate(vectors):
        dominated = False
        for j, b in enumerate(vectors):
            if i != j and all(bk <= ak for ak, bk in zip(a, b)) and any(bk < ak for ak, bk in zip(a, b)):
                dominated = True
                break
        if not dominated and not any(vectors[k] == a for k in keep):
            keep.append(i)
    return keep


def extract_joint_pareto(
    ir: HybridSystemIR, metabolic_points: list[dict[str, float]], n_samples: int = 192, seed: int = 7, max_points: int = 20
) -> dict[str, Any]:
    """Joint metabolic x hardware Pareto frontier: sweep the hardware box at each certified metabolic point (nominal fallback is
    supplied by the caller for growth-free chassis), keep constraint-feasible solves, filter non-dominated by the objectives."""
    if not ir.objectives:  # G4: a Pareto front needs an objective; fail closed with a typed reason, never IndexError
        return {"n_solved": 0, "n_feasible": 0, "points": [], "reason_code": "NO_OBJECTIVE"}
    cand: list[dict[str, Any]] = []
    n_solved = 0
    for mp in metabolic_points:
        ports = port_inputs(ir, mp["v_prod"], mp.get("mu", 0.0))
        for hw in sample_hardware_box(ir, n_samples, seed):
            res = solve_hybrid_point_python(ir, build_inputs(ir, ports, hw))
            if res.status != "OK":
                continue
            n_solved += 1
            cons = evaluate_constraints(ir, res.values)
            if all(c["satisfied"] for c in cons):
                cand.append({"metabolic": {"v_prod": mp["v_prod"], "mu": mp.get("mu", 0.0)}, "hardware": hw, "values": res.values})
    if not cand:
        return {"n_solved": n_solved, "n_feasible": 0, "points": []}
    idx = non_dominated([_objective_vector(ir, c["values"]) for c in cand])
    front = [cand[i] for i in idx]
    first = ir.objectives[0].metric_var
    front.sort(key=lambda c: c["values"][first])
    if len(front) > max_points:
        step = (len(front) - 1) / (max_points - 1)
        front = [front[round(i * step)] for i in range(max_points)]
    pts = [
        {
            "metabolic": c["metabolic"],
            "hardware": {k: float(f"{v:.9g}") for k, v in c["hardware"].items()},
            "objectives": {o.objective_id: float(f"{c['values'][o.metric_var]:.9g}") for o in ir.objectives},
        }
        for c in front
    ]
    return {"n_solved": n_solved, "n_feasible": len(cand), "points": pts}
