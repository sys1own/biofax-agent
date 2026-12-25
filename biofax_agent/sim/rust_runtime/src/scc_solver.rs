//! Coupled algebraic SCC closure: affine-invariant damped Newton (Deuflhard) with a Type-II Anderson fallback.
//!
//! Ported (pure `std` `f64`, no new dependencies) from the reference `artifax_sim_runtime::scc_solver`. Both solvers
//! are deterministic (central-difference Jacobians with a fixed relative step, fixed iteration order) and *fail
//! closed*: any solve that does not reach `residual_tol` returns a typed `SolveFailure`, never a best guess.
//!
//! Newton runs on the **Ruiz-equilibrated** Jacobian `Js = diag(1/dr) J diag(1/dc)` (five deterministic sweeps): the conditioning
//! check, the LU, the damped step and Deuflhard's monotonicity test all use the scaled system, so the same physical loop expressed
//! in different units gives the same verdict and the same solution (audit G7). Finite-difference steps are
//! `h_j = eps^(1/3) * max(|x_j|, typical_scale_j)`. `hybrid_runtime.py` mirrors this operation for operation.

#[derive(Clone, Copy, Debug)]
pub struct NewtonParams {
    pub max_newton_iters: usize,
    pub residual_tol: f64,
    pub lambda_min: f64,
    pub cond_max: f64,
    pub anderson_depth: usize,
    pub anderson_max_iters: usize,
    pub anderson_beta: f64,
}

impl Default for NewtonParams {
    fn default() -> Self {
        NewtonParams {
            max_newton_iters: 60,
            residual_tol: 1e-12,
            lambda_min: 1e-6,
            cond_max: 1e12,
            anderson_depth: 6,
            anderson_max_iters: 200,
            anderson_beta: 0.5,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SolveFailure {
    SingularJacobian,
    IllConditioned,
    NonFinite,
    LineSearchFailed,
    MaxIters,
}

impl SolveFailure {
    pub fn code(&self) -> &'static str {
        match self {
            SolveFailure::SingularJacobian => "SINGULAR_JACOBIAN",
            SolveFailure::IllConditioned => "ILL_CONDITIONED",
            SolveFailure::NonFinite => "NON_FINITE",
            SolveFailure::LineSearchFailed => "LINE_SEARCH_FAILED",
            SolveFailure::MaxIters => "MAX_ITERS",
        }
    }
}

#[derive(Clone, Debug)]
pub struct SolveReport {
    pub x: Vec<f64>,
    pub residual_inf: f64,
    pub newton_iters: usize,
    pub anderson_iters: usize,
    pub used_anderson: bool,
}

pub fn norm_inf(v: &[f64]) -> f64 {
    let mut m = 0.0f64;
    for &x in v {
        if x.is_nan() {
            return f64::NAN;
        }
        let a = x.abs();
        if a > m {
            m = a;
        }
    }
    m
}

fn norm2(v: &[f64]) -> f64 {
    let mut s = 0.0;
    for &x in v {
        s += x * x;
    }
    s.sqrt()
}

/// Dense LU factorisation with partial pivoting (row-major n x n). `None` when a pivot vanishes.
pub struct Lu {
    n: usize,
    a: Vec<f64>,
    piv: Vec<usize>,
}

impl Lu {
    pub fn factor(mut a: Vec<f64>, n: usize) -> Option<Lu> {
        let mut piv: Vec<usize> = (0..n).collect();
        let scale = a.iter().fold(0.0f64, |m, x| m.max(x.abs()));
        if !scale.is_finite() || scale == 0.0 {
            return None;
        }
        for k in 0..n {
            let mut p = k;
            let mut best = a[k * n + k].abs();
            for i in (k + 1)..n {
                let v = a[i * n + k].abs();
                if v > best {
                    best = v;
                    p = i;
                }
            }
            if best <= scale * 1e-14 {
                return None;
            }
            if p != k {
                for j in 0..n {
                    a.swap(k * n + j, p * n + j);
                }
                piv.swap(k, p);
            }
            let d = a[k * n + k];
            for i in (k + 1)..n {
                let f = a[i * n + k] / d;
                a[i * n + k] = f;
                for j in (k + 1)..n {
                    a[i * n + j] -= f * a[k * n + j];
                }
            }
        }
        Some(Lu { n, a, piv })
    }

    pub fn solve(&self, b: &[f64]) -> Vec<f64> {
        let n = self.n;
        let mut x: Vec<f64> = self.piv.iter().map(|&p| b[p]).collect();
        for i in 0..n {
            for j in 0..i {
                x[i] -= self.a[i * n + j] * x[j];
            }
        }
        for i in (0..n).rev() {
            for j in (i + 1)..n {
                x[i] -= self.a[i * n + j] * x[j];
            }
            x[i] /= self.a[i * n + i];
        }
        x
    }

    /// 1-norm condition number from the explicit inverse (the coupled blocks here are tiny).
    pub fn cond1(&self, a_orig: &[f64]) -> f64 {
        let n = self.n;
        let mut anorm = 0.0f64;
        for j in 0..n {
            let mut s = 0.0;
            for i in 0..n {
                s += a_orig[i * n + j].abs();
            }
            anorm = anorm.max(s);
        }
        let mut inorm = 0.0f64;
        for j in 0..n {
            let mut e = vec![0.0; n];
            e[j] = 1.0;
            let col = self.solve(&e);
            inorm = inorm.max(col.iter().map(|x| x.abs()).sum());
        }
        anorm * inorm
    }
}

/// Relative central-difference step (eps^(1/3)).
pub const FD_STEP: f64 = 6.055454452393343e-6;
/// Number of Ruiz equilibration sweeps (fixed: the scaling is part of the deterministic specification).
pub const RUIZ_SWEEPS: usize = 5;

fn typical_at(typical: &[f64], j: usize) -> f64 {
    match typical.get(j) {
        Some(t) if t.is_finite() && *t > 0.0 => *t,
        _ => 1.0,
    }
}

/// Central-difference Jacobian with step h_j = eps^(1/3) * max(|x_j|, typical_scale_j) (deterministic, O(h^2) accurate).
/// A missing / invalid typical scale is 1, the legacy stencil.
pub fn fd_jacobian_scaled<F: FnMut(&[f64]) -> Vec<f64>>(f: &mut F, x: &[f64], fx: &[f64], typical: &[f64]) -> Vec<f64> {
    let n = x.len();
    let m = fx.len();
    let mut jac = vec![0.0; m * n];
    let mut xp = x.to_vec();
    for j in 0..n {
        let h = FD_STEP * x[j].abs().max(typical_at(typical, j));
        xp[j] = x[j] + h;
        let fp = f(&xp);
        xp[j] = x[j] - h;
        let fm = f(&xp);
        xp[j] = x[j];
        for i in 0..m {
            jac[i * n + j] = (fp[i] - fm[i]) / (2.0 * h);
        }
    }
    jac
}

/// Legacy stencil (typical scale 1).
pub fn fd_jacobian<F: FnMut(&[f64]) -> Vec<f64>>(f: &mut F, x: &[f64], fx: &[f64]) -> Vec<f64> {
    fd_jacobian_scaled(f, x, fx, &[])
}

/// Diagonal Ruiz equilibration: `(dr, dc, Js)` with `Js = diag(1/dr) J diag(1/dc)`.
///
/// Each sweep divides every row and column by the square root of its current infinity norm; `RUIZ_SWEEPS` sweeps, fixed order.
/// A zero row / column keeps scale 1 (the LU then reports the singular Jacobian).
pub fn ruiz_equilibrate(jac: &[f64], m: usize, n: usize) -> (Vec<f64>, Vec<f64>, Vec<f64>) {
    let mut dr = vec![1.0f64; m];
    let mut dc = vec![1.0f64; n];
    let mut js = jac.to_vec();
    for _ in 0..RUIZ_SWEEPS {
        let mut rs = vec![1.0f64; m];
        let mut cs = vec![1.0f64; n];
        for i in 0..m {
            let mut mx = 0.0f64;
            for j in 0..n {
                mx = mx.max(js[i * n + j].abs());
            }
            if mx > 0.0 {
                rs[i] = mx.sqrt();
            }
        }
        for j in 0..n {
            let mut mx = 0.0f64;
            for i in 0..m {
                mx = mx.max(js[i * n + j].abs());
            }
            if mx > 0.0 {
                cs[j] = mx.sqrt();
            }
        }
        for i in 0..m {
            for j in 0..n {
                js[i * n + j] /= rs[i] * cs[j];
            }
        }
        for i in 0..m {
            dr[i] *= rs[i];
        }
        for j in 0..n {
            dc[j] *= cs[j];
        }
    }
    (dr, dc, js)
}

/// Equilibrated convergence test: `max_i |f_i| / dr_i <= tol` (`dr_i` is the natural magnitude of equation i: unit-free).
/// This *replaces* the legacy absolute test `max |f_i| <= tol`, which converged a 1e-9-sized unknown at 1e-3 relative error and
/// refused to converge a loop whose equations are measured in large units (the same physics, a different verdict).
fn scaled_residual_ok(fx: &[f64], dr: &[f64], tol: f64) -> bool {
    scaled_residual_max(fx, dr) <= tol
}

/// `max_i |f_i| / dr_i`, `+inf` if any entry is NaN (so a NaN residual is never "ok" and never "smaller").
fn scaled_residual_max(fx: &[f64], dr: &[f64]) -> f64 {
    let mut m = 0.0f64;
    for (v, d) in fx.iter().zip(dr) {
        if v.is_nan() {
            return f64::INFINITY;
        }
        m = m.max(v.abs() / d);
    }
    m
}

/// Deuflhard affine-invariant damped Newton on the Ruiz-equilibrated system (natural-monotonicity test on the simplified correction).
pub fn deuflhard_newton_scaled<F: FnMut(&[f64]) -> Vec<f64>>(
    f: &mut F,
    x0: &[f64],
    p: &NewtonParams,
    typical: &[f64],
) -> Result<SolveReport, SolveFailure> {
    let n = x0.len();
    let mut x = x0.to_vec();
    let mut fx = f(&x);
    let mut lambda: f64 = 1.0;
    let mut last_dr: Option<Vec<f64>> = None;
    for k in 0..p.max_newton_iters {
        let r = norm_inf(&fx);
        if !r.is_finite() {
            return Err(SolveFailure::NonFinite);
        }
        if r == 0.0 {
            return Ok(SolveReport { x, residual_inf: r, newton_iters: k, anderson_iters: 0, used_anderson: false });
        }
        let jac = fd_jacobian_scaled(f, &x, &fx, typical);
        if jac.iter().any(|v| !v.is_finite()) {
            return Err(SolveFailure::NonFinite);
        }
        let (dr, dc, js) = ruiz_equilibrate(&jac, n, n);
        last_dr = Some(dr.clone());
        let lu = match Lu::factor(js.clone(), n) {
            Some(lu) => lu,
            None => return Err(SolveFailure::SingularJacobian),
        };
        let cond = lu.cond1(&js);
        if !cond.is_finite() || cond > p.cond_max {
            return Err(SolveFailure::IllConditioned);
        }
        if scaled_residual_ok(&fx, &dr, p.residual_tol) {
            // One polishing Newton step (G7): the equilibrated residual bounds the *equation* error, not the unknown's relative error,
            // so a unit system whose equations carry large scale factors would otherwise stop ~1e-8 short. Quadratic convergence makes
            // the extra step reach the root to rounding; it is kept only if it does not increase the equilibrated residual.
            let negp: Vec<f64> = fx.iter().zip(&dr).map(|(v, d)| -v / d).collect();
            let yp = lu.solve(&negp);
            let xp: Vec<f64> = x.iter().zip(yp.iter().zip(&dc)).map(|(a, (yy, c))| a + yy / c).collect();
            let fp = f(&xp);
            if fp.iter().all(|v| v.is_finite()) && scaled_residual_max(&fp, &dr) <= scaled_residual_max(&fx, &dr) {
                let rp = norm_inf(&fp);
                return Ok(SolveReport { x: xp, residual_inf: rp, newton_iters: k + 1, anderson_iters: 0, used_anderson: false });
            }
            return Ok(SolveReport { x, residual_inf: r, newton_iters: k, anderson_iters: 0, used_anderson: false });
        }
        let neg: Vec<f64> = fx.iter().zip(&dr).map(|(v, d)| -v / d).collect();
        let y = lu.solve(&neg);
        let yn = norm2(&y);
        if !yn.is_finite() {
            return Err(SolveFailure::NonFinite);
        }
        if yn == 0.0 {
            return Err(SolveFailure::LineSearchFailed);
        }
        let dx: Vec<f64> = y.iter().zip(&dc).map(|(yy, c)| yy / c).collect();
        lambda = (lambda * 4.0).min(1.0);
        loop {
            let xt: Vec<f64> = x.iter().zip(&dx).map(|(a, d)| a + lambda * d).collect();
            let ft = f(&xt);
            let rt = norm_inf(&ft);
            if rt.is_finite() {
                let negt: Vec<f64> = ft.iter().zip(&dr).map(|(v, d)| -v / d).collect();
                let dbar = lu.solve(&negt);
                let theta = norm2(&dbar) / yn;
                if theta < 1.0 - lambda / 4.0 || scaled_residual_ok(&ft, &dr, p.residual_tol) {
                    x = xt;
                    fx = ft;
                    break;
                }
            }
            lambda *= 0.5;
            if lambda < p.lambda_min {
                return Err(SolveFailure::LineSearchFailed);
            }
        }
    }
    let r = norm_inf(&fx);
    let scaled = last_dr.as_ref().map(|dr| scaled_residual_ok(&fx, dr, p.residual_tol)).unwrap_or(false);
    if scaled {
        Ok(SolveReport { x, residual_inf: r, newton_iters: p.max_newton_iters, anderson_iters: 0, used_anderson: false })
    } else {
        Err(SolveFailure::MaxIters)
    }
}

/// Legacy entry point: Newton with typical scale 1 (still equilibrated).
pub fn deuflhard_newton<F: FnMut(&[f64]) -> Vec<f64>>(f: &mut F, x0: &[f64], p: &NewtonParams) -> Result<SolveReport, SolveFailure> {
    deuflhard_newton_scaled(f, x0, p, &[])
}

/// Type-II Anderson acceleration (depth m, mixing beta) on the fixed-point map g(x) = x + R(x).
pub fn anderson<F: FnMut(&[f64]) -> Vec<f64>>(r: &mut F, x0: &[f64], p: &NewtonParams) -> Result<SolveReport, SolveFailure> {
    let n = x0.len();
    let mut x = x0.to_vec();
    let mut xs: Vec<Vec<f64>> = Vec::new();
    let mut gs: Vec<Vec<f64>> = Vec::new();
    for k in 0..p.anderson_max_iters {
        let res = r(&x);
        let rn = norm_inf(&res);
        if !rn.is_finite() {
            return Err(SolveFailure::NonFinite);
        }
        if rn <= p.residual_tol {
            return Ok(SolveReport { x, residual_inf: rn, newton_iters: 0, anderson_iters: k, used_anderson: true });
        }
        xs.push(x.clone());
        gs.push(res.clone());
        if xs.len() > p.anderson_depth + 1 {
            xs.remove(0);
            gs.remove(0);
        }
        let mk = xs.len() - 1;
        let mut next: Vec<f64> = (0..n).map(|i| x[i] + p.anderson_beta * res[i]).collect();
        if mk > 0 {
            let df: Vec<Vec<f64>> = (0..mk).map(|j| (0..n).map(|i| gs[j + 1][i] - gs[j][i]).collect()).collect();
            let dx: Vec<Vec<f64>> = (0..mk).map(|j| (0..n).map(|i| xs[j + 1][i] - xs[j][i]).collect()).collect();
            let mut ata = vec![0.0; mk * mk];
            let mut atb = vec![0.0; mk];
            for a in 0..mk {
                for b in 0..mk {
                    ata[a * mk + b] = (0..n).map(|i| df[a][i] * df[b][i]).sum::<f64>();
                }
                ata[a * mk + a] *= 1.0 + 1e-10;
                atb[a] = (0..n).map(|i| df[a][i] * res[i]).sum::<f64>();
            }
            if let Some(lu) = Lu::factor(ata, mk) {
                let gamma = lu.solve(&atb);
                for i in 0..n {
                    let mut xa = x[i];
                    let mut fa = res[i];
                    for j in 0..mk {
                        xa -= gamma[j] * dx[j][i];
                        fa -= gamma[j] * df[j][i];
                    }
                    next[i] = xa + p.anderson_beta * fa;
                }
            }
        }
        x = next;
    }
    let res = r(&x);
    let rn = norm_inf(&res);
    if rn.is_finite() && rn <= p.residual_tol {
        Ok(SolveReport { x, residual_inf: rn, newton_iters: 0, anderson_iters: p.anderson_max_iters, used_anderson: true })
    } else {
        Err(SolveFailure::MaxIters)
    }
}

/// Newton first; on any failure fall back to Anderson. If both fail, the *Newton* failure is reported (it names the cause).
pub fn solve_scaled<F: FnMut(&[f64]) -> Vec<f64>>(f: &mut F, x0: &[f64], p: &NewtonParams, typical: &[f64]) -> Result<SolveReport, SolveFailure> {
    match deuflhard_newton_scaled(f, x0, p, typical) {
        Ok(r) => Ok(r),
        Err(newton_failure) => match anderson(f, x0, p) {
            Ok(r) => Ok(r),
            Err(_) => Err(newton_failure),
        },
    }
}

/// Newton first; on any failure fall back to Anderson (typical scale 1).
pub fn solve<F: FnMut(&[f64]) -> Vec<f64>>(f: &mut F, x0: &[f64], p: &NewtonParams) -> Result<SolveReport, SolveFailure> {
    solve_scaled(f, x0, p, &[])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn newton_solves_coupled_nonlinear_system() {
        // x^2 + y^2 = 4, x*y = 1
        let mut f = |v: &[f64]| vec![v[0] * v[0] + v[1] * v[1] - 4.0, v[0] * v[1] - 1.0];
        let r = deuflhard_newton(&mut f, &[2.0, 0.3], &NewtonParams::default()).unwrap();
        assert!(r.residual_inf <= 1e-12);
        assert!((r.x[0] * r.x[1] - 1.0).abs() < 1e-11);
    }

    #[test]
    fn anderson_converges_on_contraction() {
        let mut r = |v: &[f64]| vec![v[0].cos() - v[0]];
        let rep = anderson(&mut r, &[0.0], &NewtonParams::default()).unwrap();
        assert!((rep.x[0] - 0.7390851332151607).abs() < 1e-10);
    }

    #[test]
    fn singular_jacobian_fails_closed() {
        let mut f = |v: &[f64]| vec![v[0] + v[1] - 1.0, 2.0 * v[0] + 2.0 * v[1] - 2.0];
        assert_eq!(
            deuflhard_newton(&mut f, &[0.0, 0.0], &NewtonParams::default()).unwrap_err(),
            SolveFailure::SingularJacobian
        );
    }

    #[test]
    fn no_real_root_fails_closed() {
        let mut f = |v: &[f64]| vec![v[0] * v[0] + 1.0];
        assert!(solve(&mut f, &[0.5], &NewtonParams::default()).is_err());
    }

    #[test]
    fn ruiz_makes_rows_and_columns_unit_norm_and_is_deterministic() {
        let jac = vec![1.0, -2.5e12, -1e-9, 1.0];
        let (dr, dc, js) = ruiz_equilibrate(&jac, 2, 2);
        let (dr2, dc2, js2) = ruiz_equilibrate(&jac, 2, 2);
        assert_eq!((&dr, &dc, &js), (&dr2, &dc2, &js2));
        for i in 0..2 {
            let row = js[i * 2].abs().max(js[i * 2 + 1].abs());
            let col = js[i].abs().max(js[2 + i].abs());
            assert!((row - 1.0).abs() < 1e-2 && (col - 1.0).abs() < 1e-2, "{js:?}");
        }
        // Js = diag(1/dr) J diag(1/dc)
        for i in 0..2 {
            for j in 0..2 {
                assert!((js[i * 2 + j] - jac[i * 2 + j] / (dr[i] * dc[j])).abs() <= 1e-12 * js[i * 2 + j].abs().max(1e-300) + 1e-15);
            }
        }
        let lu = Lu::factor(js.clone(), 2).unwrap();
        assert!(lu.cond1(&js) < 1e3, "equilibrated cond {}", lu.cond1(&js));
    }

    #[test]
    fn newton_is_unit_invariant_on_a_badly_scaled_pair() {
        // x in [1e-9], y in [1]: f1 = x - 1.5e-9 (1 - exp(-y)), f2 = y - 3 + 1e9 x ; the same loop rescaled by (sx, sy, r1, r2)
        let solve_scaled_loop = |sx: f64, sy: f64, r1: f64, r2: f64| {
            let mut f = move |v: &[f64]| {
                let (x, y) = (v[0] / sx, v[1] / sy);
                vec![r1 * (x - 1.5e-9 * (1.0 - (-y).exp())), r2 * (y - 3.0 + 1e9 * x)]
            };
            let rep = solve(&mut f, &[sx * 1e-9, sy], &NewtonParams::default()).expect("converges in every unit system");
            (rep.x[0] / sx, rep.x[1] / sy)
        };
        let base = solve_scaled_loop(1.0, 1.0, 1.0, 1.0);
        for (sx, sy, r1, r2) in [(1e4, 1.0, 1.0, 1.0), (1e9, 1e-3, 1e6, 1e-6), (1e-3, 1e3, 1e9, 1.0)] {
            let o = solve_scaled_loop(sx, sy, r1, r2);
            assert!((o.0 - base.0).abs() <= 1e-9 * base.0.abs() && (o.1 - base.1).abs() <= 1e-9 * base.1.abs(), "{o:?} vs {base:?}");
        }
    }
}
