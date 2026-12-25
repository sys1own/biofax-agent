//! Deuflhard damped Newton fixed-point solver + outward-rounded interval Krawczyk root enclosure and interval Hurwitz stability.
//!
//! G5 / G12: for a cyclic hybrid SCC block the point Newton solve only proves that *a* root exists. This module answers the
//! question the gate has to ask: *how many roots does the declared state box contain, and is each one stable?*
//!
//! * `Iv` is a closed interval with **outward rounding** in pure `std`: every `+ - * /` and `sqrt` result is widened by one ulp
//!   (`next_down` / `next_up` are bit-level, so the module needs no `rustc >= 1.83` `f64::next_up`); `exp`, `ln`, `asinh` and
//!   non-integer `pow` come from the platform libm, which is not correctly rounded, so they are widened by `LIBM_ULPS` = 4 ulp.
//!   The 4-ulp margin is a documented engineering bound, not a proof about every libm.
//! * The residual Jacobian over a box is obtained by forward-mode automatic differentiation on the same closed JSON-AST registry
//!   as the evaluator (`const var add sub mul div neg pow exp ln sqrt asinh abs min max`). Any other operator, a division by an
//!   interval containing 0, `ln`/`sqrt` of a non-positive range and an overflow are *typed failures of that box*: the box is bisected
//!   and, if it can never be decided, counted `unresolved` -- never silently dropped.
//! * `krawczyk_enclose` is a deterministic LIFO branch-and-prune with an explicit box budget (`max_boxes`), so it cannot hang. A
//!   box is discarded when `0` is outside `F(Z)` or `K(Z)` misses `Z`; it holds a **unique** root when `K(Z)` lies in the interior of
//!   `Z`; anything else is bisected. Whatever remains when the budget or the resolution floor is hit is `unresolved_boxes`.
//! * `interval_hurwitz` certifies the sign of the real parts of the eigenvalues of `-J(Z)` (the relaxation `z' = -F(z)`): exact
//!   Routh-Hurwitz for n <= 2, Gershgorin discs beyond; `Unknown` is the fail-closed answer.

use crate::hybrid_eval::{BlockIn, EqIn};
use serde_json::Value;
use std::collections::BTreeMap;

pub fn deuflhard_newton_1d<F, DF>(x0: f64, f: F, df: DF, tol: f64, max_iter: usize) -> Option<f64>
where
    F: Fn(f64) -> f64,
    DF: Fn(f64) -> f64,
{
    let mut x = x0;
    for _ in 0..max_iter {
        let fx = f(x);
        if fx.abs() < tol {
            return Some(x);
        }
        let dfx = df(x);
        if dfx.abs() < 1e-15 {
            return None;
        }
        let step = fx / dfx;
        let mut lambda = 1.0;
        while lambda > 1e-4 {
            let xn = x - lambda * step;
            if f(xn).abs() < fx.abs() {
                x = xn;
                break;
            }
            lambda *= 0.5;
        }
        if lambda <= 1e-4 {
            x -= step;
        }
    }
    None
}

// ----------------------------------------------------------------------------------------------- outward rounding
/// Number of ulps by which libm-evaluated transcendental bounds are widened (libm is faithful, not correctly rounded).
pub const LIBM_ULPS: u32 = 4;
/// Fixed deterministic branch-and-prune budget unless the request overrides it.
pub const DEFAULT_MAX_BOXES: usize = 256;
/// Deterministic bisection fraction (sqrt(2) - 1): avoids splitting exactly at a symmetric root.
pub const SPLIT_FRACTION: f64 = 0.414_213_562_373_095_1;

/// Smallest `f64` strictly greater than `x` (bit-level; `+inf` and NaN are fixed points).
pub fn next_up(x: f64) -> f64 {
    if x.is_nan() || x == f64::INFINITY {
        return x;
    }
    if x == 0.0 {
        return f64::from_bits(1);
    }
    let b = x.to_bits();
    f64::from_bits(if x > 0.0 { b + 1 } else { b - 1 })
}

/// Largest `f64` strictly smaller than `x`.
pub fn next_down(x: f64) -> f64 {
    -next_up(-x)
}

fn down_n(mut x: f64, n: u32) -> f64 {
    for _ in 0..n {
        x = next_down(x);
    }
    x
}

fn up_n(mut x: f64, n: u32) -> f64 {
    for _ in 0..n {
        x = next_up(x);
    }
    x
}

/// Closed interval `[lo, hi]`; every arithmetic result is an outward-rounded enclosure of the real result.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Iv {
    pub lo: f64,
    pub hi: f64,
}

impl Iv {
    pub fn point(x: f64) -> Iv {
        Iv { lo: x, hi: x }
    }
    pub fn new(lo: f64, hi: f64) -> Iv {
        Iv { lo, hi }
    }
    fn is_bad(self) -> bool {
        self.lo.is_nan() || self.hi.is_nan() || self.lo.is_infinite() || self.hi.is_infinite() || self.lo > self.hi
    }
    pub fn width(self) -> f64 {
        next_up(self.hi - self.lo)
    }
    pub fn contains(self, x: f64) -> bool {
        self.lo <= x && x <= self.hi
    }
    pub fn mag(self) -> f64 {
        self.lo.abs().max(self.hi.abs())
    }
    pub fn add(self, o: Iv) -> Iv {
        Iv { lo: next_down(self.lo + o.lo), hi: next_up(self.hi + o.hi) }
    }
    pub fn sub(self, o: Iv) -> Iv {
        Iv { lo: next_down(self.lo - o.hi), hi: next_up(self.hi - o.lo) }
    }
    pub fn neg(self) -> Iv {
        Iv { lo: -self.hi, hi: -self.lo }
    }
    pub fn mul(self, o: Iv) -> Iv {
        let p = [self.lo * o.lo, self.lo * o.hi, self.hi * o.lo, self.hi * o.hi];
        if p.iter().any(|v| v.is_nan()) {
            return Iv { lo: f64::NAN, hi: f64::NAN };
        }
        let lo = p.iter().copied().fold(f64::INFINITY, f64::min);
        let hi = p.iter().copied().fold(f64::NEG_INFINITY, f64::max);
        if lo == 0.0 && hi == 0.0 {
            return Iv::point(0.0);
        }
        Iv { lo: next_down(lo), hi: next_up(hi) }
    }
    /// `None` when the divisor interval contains 0.
    pub fn div(self, o: Iv) -> Option<Iv> {
        if o.lo <= 0.0 && o.hi >= 0.0 {
            return None;
        }
        let rec = Iv { lo: next_down(1.0 / o.hi), hi: next_up(1.0 / o.lo) };
        Some(self.mul(rec))
    }
    pub fn sqr(self) -> Iv {
        let (a, b) = (self.lo * self.lo, self.hi * self.hi);
        if self.lo >= 0.0 {
            Iv { lo: next_down(a).max(0.0), hi: next_up(b) }
        } else if self.hi <= 0.0 {
            Iv { lo: next_down(b).max(0.0), hi: next_up(a) }
        } else {
            Iv { lo: 0.0, hi: next_up(a.max(b)) }
        }
    }
    /// Integer power (`n` may be negative; `None` for a negative power of an interval containing 0).
    pub fn powi(self, n: i32) -> Option<Iv> {
        if n == 0 {
            return Some(Iv::point(1.0));
        }
        if n < 0 {
            return Iv::point(1.0).div(self.powi(-n)?);
        }
        if n == 1 {
            return Some(self);
        }
        let half = self.powi(n / 2)?;
        if n % 2 == 0 {
            Some(half.sqr())
        } else {
            Some(half.sqr().mul(self))
        }
    }
    pub fn exp(self) -> Iv {
        Iv { lo: down_n(self.lo.exp(), LIBM_ULPS).max(0.0), hi: up_n(self.hi.exp(), LIBM_ULPS) }
    }
    /// `None` unless the whole interval is positive.
    pub fn ln(self) -> Option<Iv> {
        if !(self.lo > 0.0) {
            return None;
        }
        Some(Iv { lo: down_n(self.lo.ln(), LIBM_ULPS), hi: up_n(self.hi.ln(), LIBM_ULPS) })
    }
    pub fn sqrt(self) -> Option<Iv> {
        if !(self.lo >= 0.0) {
            return None;
        }
        Some(Iv { lo: next_down(self.lo.sqrt()).max(0.0), hi: next_up(self.hi.sqrt()) })
    }
    pub fn asinh(self) -> Iv {
        Iv { lo: down_n(self.lo.asinh(), LIBM_ULPS), hi: up_n(self.hi.asinh(), LIBM_ULPS) }
    }
    pub fn abs(self) -> Iv {
        if self.lo >= 0.0 {
            self
        } else if self.hi <= 0.0 {
            self.neg()
        } else {
            Iv { lo: 0.0, hi: self.mag() }
        }
    }
    pub fn hull(self, o: Iv) -> Iv {
        Iv { lo: self.lo.min(o.lo), hi: self.hi.max(o.hi) }
    }
    pub fn intersect(self, o: Iv) -> Option<Iv> {
        let (lo, hi) = (self.lo.max(o.lo), self.hi.min(o.hi));
        if lo <= hi {
            Some(Iv { lo, hi })
        } else {
            None
        }
    }
    /// `self` lies strictly inside `o`.
    pub fn in_interior(self, o: Iv) -> bool {
        self.lo > o.lo && self.hi < o.hi
    }
}

// ----------------------------------------------------------------------------------- forward-mode interval automatic differentiation
#[derive(Debug, Clone)]
pub struct EncErr {
    /// `true`: the operator can never be enclosed (the whole enclosure is unresolved). `false`: this box failed (bisect it).
    pub unsupported: bool,
    pub msg: String,
}

fn domain<T>(m: impl Into<String>) -> Result<T, EncErr> {
    Err(EncErr { unsupported: false, msg: m.into() })
}

fn unsupported<T>(m: impl Into<String>) -> Result<T, EncErr> {
    Err(EncErr { unsupported: true, msg: m.into() })
}

/// An interval value with an interval gradient with respect to the tear variables.
#[derive(Debug, Clone)]
pub struct Dual {
    pub v: Iv,
    pub g: Vec<Iv>,
}

fn chk(v: Iv, op: &str) -> Result<Iv, EncErr> {
    if v.is_bad() {
        domain(format!("{op}: non-finite or inverted interval"))
    } else {
        Ok(v)
    }
}

impl Dual {
    fn konst(x: f64, n: usize) -> Dual {
        Dual { v: Iv::point(x), g: vec![Iv::point(0.0); n] }
    }
    fn is_const_point(&self) -> bool {
        self.v.lo == self.v.hi && self.g.iter().all(|d| d.lo == 0.0 && d.hi == 0.0)
    }
    fn lift(&self, v: Iv, d: Iv, op: &str) -> Result<Dual, EncErr> {
        let g: Result<Vec<Iv>, EncErr> = self.g.iter().map(|x| chk(d.mul(*x), op)).collect();
        Ok(Dual { v: chk(v, op)?, g: g? })
    }
}

fn d_add(a: &Dual, b: &Dual) -> Result<Dual, EncErr> {
    let g: Result<Vec<Iv>, EncErr> = a.g.iter().zip(&b.g).map(|(x, y)| chk(x.add(*y), "add")).collect();
    Ok(Dual { v: chk(a.v.add(b.v), "add")?, g: g? })
}

fn d_sub(a: &Dual, b: &Dual) -> Result<Dual, EncErr> {
    let g: Result<Vec<Iv>, EncErr> = a.g.iter().zip(&b.g).map(|(x, y)| chk(x.sub(*y), "sub")).collect();
    Ok(Dual { v: chk(a.v.sub(b.v), "sub")?, g: g? })
}

fn d_mul(a: &Dual, b: &Dual) -> Result<Dual, EncErr> {
    let g: Result<Vec<Iv>, EncErr> =
        a.g.iter().zip(&b.g).map(|(x, y)| chk(x.mul(b.v).add(a.v.mul(*y)), "mul")).collect();
    Ok(Dual { v: chk(a.v.mul(b.v), "mul")?, g: g? })
}

fn d_div(a: &Dual, b: &Dual) -> Result<Dual, EncErr> {
    let q = match a.v.div(b.v) {
        Some(q) => q,
        None => return domain("div: divisor interval contains 0"),
    };
    let b2 = b.v.sqr();
    let mut g = Vec::with_capacity(a.g.len());
    for (x, y) in a.g.iter().zip(&b.g) {
        let num = x.mul(b.v).sub(a.v.mul(*y));
        match num.div(b2) {
            Some(r) => g.push(chk(r, "div")?),
            None => return domain("div: divisor interval contains 0"),
        }
    }
    Ok(Dual { v: chk(q, "div")?, g })
}

fn d_neg(a: &Dual) -> Dual {
    Dual { v: a.v.neg(), g: a.g.iter().map(|x| x.neg()).collect() }
}

fn d_exp(a: &Dual) -> Result<Dual, EncErr> {
    let e = chk(a.v.exp(), "exp")?;
    a.lift(e, e, "exp")
}

fn d_ln(a: &Dual) -> Result<Dual, EncErr> {
    let l = match a.v.ln() {
        Some(l) => l,
        None => return domain("ln: argument interval not strictly positive"),
    };
    let inv = Iv::point(1.0).div(a.v).ok_or(EncErr { unsupported: false, msg: "ln".into() })?;
    a.lift(l, inv, "ln")
}

fn d_pow(a: &Dual, y: &Dual) -> Result<Dual, EncErr> {
    if y.is_const_point() && y.v.lo == y.v.lo.floor() && y.v.lo.abs() <= 64.0 {
        let n = y.v.lo as i32;
        let v = match a.v.powi(n) {
            Some(v) => v,
            None => return domain("pow: negative power of an interval containing 0"),
        };
        let d = match a.v.powi(n - 1) {
            Some(p) => p.mul(Iv::point(n as f64)),
            None => return domain("pow: negative power of an interval containing 0"),
        };
        return a.lift(v, d, "pow");
    }
    // general power x^y = exp(y ln x): needs x > 0 on the whole box
    d_exp(&d_mul(y, &d_ln(a)?)?)
}

/// Evaluation context: dynamic duals (tear / order variables) over a base of point values.
struct Ctx<'a> {
    dynv: BTreeMap<String, Dual>,
    base: &'a BTreeMap<String, f64>,
    n: usize,
}

const MAX_DEPTH: usize = 64;

fn eval_dual(node: &Value, cx: &Ctx, depth: usize) -> Result<Dual, EncErr> {
    if depth > MAX_DEPTH {
        return unsupported("AST nested too deep");
    }
    let op = match node.get("op").and_then(|v| v.as_str()) {
        Some(o) => o,
        None => return unsupported("AST node needs a string op"),
    };
    match op {
        "const" => {
            return match node.get("value").and_then(|v| v.as_f64()) {
                Some(v) if v.is_finite() => Ok(Dual::konst(v, cx.n)),
                _ => unsupported("const needs a finite numeric value"),
            };
        }
        "var" => {
            let name = match node.get("name").and_then(|v| v.as_str()) {
                Some(n) if !n.is_empty() => n,
                _ => return unsupported("var needs a name"),
            };
            if let Some(d) = cx.dynv.get(name) {
                return Ok(d.clone());
            }
            return match cx.base.get(name) {
                Some(v) if v.is_finite() => Ok(Dual::konst(*v, cx.n)),
                _ => unsupported(format!("unbound variable '{name}'")),
            };
        }
        _ => {}
    }
    let args = match node.get("args").and_then(|v| v.as_array()) {
        Some(a) => a,
        None => return unsupported(format!("op '{op}' needs args")),
    };
    let mut vals = Vec::with_capacity(args.len());
    for a in args {
        vals.push(eval_dual(a, cx, depth + 1)?);
    }
    let need = |lo: usize, hi: usize| -> Result<(), EncErr> {
        if vals.len() < lo || vals.len() > hi {
            unsupported(format!("op '{op}' arity"))
        } else {
            Ok(())
        }
    };
    match op {
        "add" | "mul" => {
            need(2, 64)?;
            let mut acc = vals[0].clone();
            for y in &vals[1..] {
                acc = if op == "add" { d_add(&acc, y)? } else { d_mul(&acc, y)? };
            }
            Ok(acc)
        }
        "min" | "max" => {
            need(2, 64)?;
            let mut acc = vals[0].clone();
            for y in &vals[1..] {
                let (a, b) = (acc.v, y.v);
                let pick_a = if op == "min" { a.hi <= b.lo } else { a.lo >= b.hi };
                let pick_b = if op == "min" { b.hi <= a.lo } else { b.lo >= a.hi };
                acc = if pick_a {
                    acc
                } else if pick_b {
                    y.clone()
                } else {
                    // undecided: the hull of both branches (value and every partial) is a sound enclosure
                    let v = if op == "min" { Iv { lo: a.lo.min(b.lo), hi: a.hi.min(b.hi) } } else { Iv { lo: a.lo.max(b.lo), hi: a.hi.max(b.hi) } };
                    let g = acc.g.iter().zip(&y.g).map(|(p, q)| p.hull(*q)).collect();
                    Dual { v, g }
                };
            }
            Ok(acc)
        }
        "sub" => {
            need(2, 2)?;
            d_sub(&vals[0], &vals[1])
        }
        "div" => {
            need(2, 2)?;
            d_div(&vals[0], &vals[1])
        }
        "pow" => {
            need(2, 2)?;
            d_pow(&vals[0], &vals[1])
        }
        "neg" => {
            need(1, 1)?;
            Ok(d_neg(&vals[0]))
        }
        "exp" => {
            need(1, 1)?;
            d_exp(&vals[0])
        }
        "ln" => {
            need(1, 1)?;
            d_ln(&vals[0])
        }
        "sqrt" => {
            need(1, 1)?;
            let a = &vals[0];
            let r = match a.v.sqrt() {
                Some(r) if a.v.lo > 0.0 => r,
                _ => return domain("sqrt: argument interval not strictly positive"),
            };
            let d = Iv::point(0.5).div(r).ok_or(EncErr { unsupported: false, msg: "sqrt".into() })?;
            a.lift(r, d, "sqrt")
        }
        "asinh" => {
            need(1, 1)?;
            let a = &vals[0];
            let one_plus = Iv::point(1.0).add(a.v.sqr());
            let root = one_plus.sqrt().ok_or(EncErr { unsupported: false, msg: "asinh".into() })?;
            let d = Iv::point(1.0).div(root).ok_or(EncErr { unsupported: false, msg: "asinh".into() })?;
            a.lift(a.v.asinh(), d, "asinh")
        }
        "abs" => {
            need(1, 1)?;
            let a = &vals[0];
            let d = if a.v.lo >= 0.0 {
                Iv::point(1.0)
            } else if a.v.hi <= 0.0 {
                Iv::point(-1.0)
            } else {
                Iv { lo: -1.0, hi: 1.0 }
            };
            a.lift(a.v.abs(), d, "abs")
        }
        other => unsupported(format!("operator '{other}' has no interval enclosure")),
    }
}

// ---------------------------------------------------------------------------------------------------- the residual system
/// The residual system of one cyclic block over a point environment: `F(z)` for the tear variables `z`.
pub struct BlockSystem<'a> {
    pub eqs: &'a BTreeMap<String, EqIn>,
    pub tear: Vec<String>,
    pub order: Vec<String>,
    pub base: &'a BTreeMap<String, f64>,
}

impl BlockSystem<'_> {
    /// `F(Z)` with its interval Jacobian over the box `z` (a degenerate box gives an enclosure of `F` at that point).
    pub fn residual(&self, z: &[Iv]) -> Result<Vec<Dual>, EncErr> {
        let n = self.tear.len();
        let mut cx = Ctx { dynv: BTreeMap::new(), base: self.base, n };
        for (k, name) in self.tear.iter().enumerate() {
            let mut g = vec![Iv::point(0.0); n];
            g[k] = Iv::point(1.0);
            cx.dynv.insert(name.clone(), Dual { v: z[k], g });
        }
        for name in &self.order {
            let eq = match self.eqs.get(name) {
                Some(e) => e,
                None => return unsupported(format!("no equation for `{name}`")),
            };
            let d = eval_dual(&eq.expr, &cx, 0)?;
            cx.dynv.insert(eq.target.clone(), d);
        }
        let mut out = Vec::with_capacity(n);
        for name in &self.tear {
            let eq = match self.eqs.get(name) {
                Some(e) => e,
                None => return unsupported(format!("no equation for `{name}`")),
            };
            let rhs = eval_dual(&eq.expr, &cx, 0)?;
            out.push(if eq.form == "RESIDUAL" { rhs } else { d_sub(&cx.dynv[name], &rhs)? });
        }
        Ok(out)
    }
}

// ---------------------------------------------------------------------------------------------- interval Hurwitz stability
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Stability {
    CertifiedStable,
    CertifiedUnstable,
    Unknown,
}

impl Stability {
    pub fn as_str(self) -> &'static str {
        match self {
            Stability::CertifiedStable => "CertifiedStable",
            Stability::CertifiedUnstable => "CertifiedUnstable",
            Stability::Unknown => "Unknown",
        }
    }
}

/// Certify the eigenvalue half-plane of **every** matrix in the interval matrix `a` (row-major, `n x n`):
/// `CertifiedStable` = all eigenvalues have negative real part, `CertifiedUnstable` = some eigenvalue has positive real part (n <= 2) or
/// all do (Gershgorin, n >= 3). n = 1: sign; n = 2: exact Routh-Hurwitz on the interval trace / determinant; n >= 3: Gershgorin row discs.
pub fn interval_hurwitz(a: &[Iv], n: usize) -> Stability {
    if n == 0 || a.len() != n * n || a.iter().any(|x| x.is_bad()) {
        return Stability::Unknown;
    }
    match n {
        1 => {
            if a[0].hi < 0.0 {
                Stability::CertifiedStable
            } else if a[0].lo > 0.0 {
                Stability::CertifiedUnstable
            } else {
                Stability::Unknown
            }
        }
        2 => {
            let tr = a[0].add(a[3]);
            let det = a[0].mul(a[3]).sub(a[1].mul(a[2]));
            if tr.hi < 0.0 && det.lo > 0.0 {
                Stability::CertifiedStable
            } else if tr.lo > 0.0 || det.hi < 0.0 {
                Stability::CertifiedUnstable
            } else {
                Stability::Unknown
            }
        }
        _ => {
            let (mut all_left, mut all_right) = (true, true);
            for i in 0..n {
                let mut r = 0.0f64;
                for j in 0..n {
                    if j != i {
                        r = next_up(r + a[i * n + j].mag());
                    }
                }
                all_left &= next_up(a[i * n + i].hi + r) < 0.0;
                all_right &= next_down(a[i * n + i].lo - r) > 0.0;
            }
            if all_left {
                Stability::CertifiedStable
            } else if all_right {
                Stability::CertifiedUnstable
            } else {
                Stability::Unknown
            }
        }
    }
}

/// Certify Hurwitz stability of a 2x2 Jacobian J = [[a, b], [c, d]]: trace < 0 and det > 0 on the outward-rounded interval trace/det
/// (strict: no `1e-9` slack, and a marginal matrix is *not* certified).
pub fn is_hurwitz_2x2(a: f64, b: f64, c: f64, d: f64) -> bool {
    interval_hurwitz(&[Iv::point(a), Iv::point(b), Iv::point(c), Iv::point(d)], 2) == Stability::CertifiedStable
}

// ------------------------------------------------------------------------------------------------------------ Krawczyk
#[derive(Debug, Clone)]
pub struct RootEnclosureSet {
    pub roots: Vec<Vec<Iv>>,
    pub unique_flags: Vec<bool>,
    pub unresolved_boxes: usize,
    pub stability: Stability,
    pub root_stability: Vec<Stability>,
    pub boxes_processed: usize,
    pub max_boxes: usize,
    /// First operator / domain reason the enclosure could not be completed (`None` when `unresolved_boxes == 0`).
    pub incomplete_reason: Option<String>,
}

/// Plain-`f64` inverse by Gauss-Jordan with partial pivoting (`None` if numerically singular). Any `C` keeps Krawczyk sound.
fn invert(m: &[f64], n: usize) -> Option<Vec<f64>> {
    let mut a = vec![0.0; n * 2 * n];
    for i in 0..n {
        for j in 0..n {
            a[i * 2 * n + j] = m[i * n + j];
        }
        a[i * 2 * n + n + i] = 1.0;
    }
    for c in 0..n {
        let mut p = c;
        for r in c + 1..n {
            if a[r * 2 * n + c].abs() > a[p * 2 * n + c].abs() {
                p = r;
            }
        }
        if !(a[p * 2 * n + c].abs() > 1e-300) || !a[p * 2 * n + c].is_finite() {
            return None;
        }
        if p != c {
            for k in 0..2 * n {
                a.swap(p * 2 * n + k, c * 2 * n + k);
            }
        }
        let piv = a[c * 2 * n + c];
        for k in 0..2 * n {
            a[c * 2 * n + k] /= piv;
        }
        for r in 0..n {
            if r != c {
                let f = a[r * 2 * n + c];
                if f != 0.0 {
                    for k in 0..2 * n {
                        a[r * 2 * n + k] -= f * a[c * 2 * n + k];
                    }
                }
            }
        }
    }
    let mut out = vec![0.0; n * n];
    for i in 0..n {
        for j in 0..n {
            out[i * n + j] = a[i * 2 * n + n + j];
        }
    }
    if out.iter().all(|v| v.is_finite()) {
        Some(out)
    } else {
        None
    }
}

fn midpoint(b: Iv) -> f64 {
    let m = b.lo / 2.0 + b.hi / 2.0;
    m.max(b.lo).min(b.hi)
}

enum Step {
    Discard,
    /// `Z` holds exactly one root; the box is the contracted enclosure and `bool` records the interior (K in int Z) certificate.
    Unique(Vec<Iv>),
    /// Replace the box by this (contracted) box and keep going.
    Refine(Vec<Iv>),
    /// Nothing can be said about this box now: bisect it.
    Undecided(String),
}

fn krawczyk_step(sys: &BlockSystem, z: &[Iv]) -> Result<Step, EncErr> {
    let n = z.len();
    let fz = sys.residual(z)?;
    if fz.iter().any(|d| !d.v.contains(0.0)) {
        return Ok(Step::Discard);
    }
    let m: Vec<f64> = z.iter().map(|b| midpoint(*b)).collect();
    let mpt: Vec<Iv> = m.iter().map(|x| Iv::point(*x)).collect();
    let fm = match sys.residual(&mpt) {
        Ok(f) => f,
        Err(e) if e.unsupported => return Err(e),
        Err(e) => return Ok(Step::Undecided(format!("F(m): {}", e.msg))),
    };
    let mut jmid = vec![0.0; n * n];
    for i in 0..n {
        for j in 0..n {
            let g = fz[i].g[j];
            jmid[i * n + j] = g.lo / 2.0 + g.hi / 2.0;
        }
    }
    let c = match invert(&jmid, n) {
        Some(c) => c,
        None => return Ok(Step::Undecided("midpoint Jacobian is singular".into())),
    };
    // K_i = m_i - (C F(m))_i + sum_j (I - C J(Z))_ij (Z_j - m_j)
    let mut k = Vec::with_capacity(n);
    for i in 0..n {
        let mut cf = Iv::point(0.0);
        for l in 0..n {
            cf = cf.add(Iv::point(c[i * n + l]).mul(fm[l].v));
        }
        let mut acc = Iv::point(m[i]).sub(cf);
        for j in 0..n {
            let mut cj = Iv::point(0.0);
            for l in 0..n {
                cj = cj.add(Iv::point(c[i * n + l]).mul(fz[l].g[j]));
            }
            let ident = Iv::point(if i == j { 1.0 } else { 0.0 });
            let mij = ident.sub(cj);
            let zm = z[j].sub(Iv::point(m[j]));
            acc = acc.add(mij.mul(zm));
        }
        if acc.is_bad() {
            return Ok(Step::Undecided("Krawczyk image is not finite".into()));
        }
        k.push(acc);
    }
    let mut inter = Vec::with_capacity(n);
    for i in 0..n {
        match k[i].intersect(z[i]) {
            Some(x) => inter.push(x),
            None => return Ok(Step::Discard),
        }
    }
    if (0..n).all(|i| k[i].in_interior(z[i])) {
        return Ok(Step::Unique(inter));
    }
    Ok(Step::Refine(inter))
}

fn rel_widths(z: &[Iv], z0: &[Iv]) -> Vec<f64> {
    z.iter().zip(z0).map(|(a, b)| if b.width() > 0.0 { a.width() / b.width() } else { 0.0 }).collect()
}

/// Deterministic Krawczyk branch-and-prune over `z0`; never runs more than `max_boxes` box evaluations.
pub fn krawczyk_enclose(sys: &BlockSystem, z0: &[Iv], max_boxes: usize) -> RootEnclosureSet {
    const MIN_REL_WIDTH: f64 = 1e-13;
    let n = z0.len();
    let mut stack: Vec<Vec<Iv>> = vec![z0.to_vec()];
    let mut roots: Vec<Vec<Iv>> = Vec::new();
    let (mut unresolved, mut processed) = (0usize, 0usize);
    let mut reason: Option<String> = None;
    let note = |r: &mut Option<String>, m: String| {
        if r.is_none() {
            *r = Some(m);
        }
    };
    while let Some(z) = stack.pop() {
        if processed >= max_boxes {
            unresolved += 1 + stack.len();
            stack.clear();
            note(&mut reason, format!("box budget {max_boxes} exhausted"));
            break;
        }
        processed += 1;
        let step = match krawczyk_step(sys, &z) {
            Ok(s) => s,
            Err(e) if e.unsupported => {
                // the system can never be enclosed: everything left (and this box) is unresolved
                unresolved += 1 + stack.len();
                stack.clear();
                note(&mut reason, e.msg);
                break;
            }
            Err(e) => Step::Undecided(e.msg),
        };
        match step {
            Step::Discard => {}
            Step::Unique(first) => {
                // contract the enclosure: every root of Z lies in K(Z) ∩ Z, so iterating stays sound
                let mut cur = first;
                for _ in 0..24 {
                    match krawczyk_step(sys, &cur) {
                        Ok(Step::Unique(next)) | Ok(Step::Refine(next)) => {
                            let shrunk = (0..n).any(|i| next[i].width() < 0.99 * cur[i].width());
                            cur = next;
                            if !shrunk {
                                break;
                            }
                        }
                        _ => break,
                    }
                }
                roots.push(cur);
            }
            Step::Refine(c) => {
                let wc = rel_widths(&c, z0);
                let wz = rel_widths(&z, z0);
                let (mc, mz) = (wc.iter().cloned().fold(0.0, f64::max), wz.iter().cloned().fold(0.0, f64::max));
                if mc < 0.5 * mz {
                    stack.push(c);
                } else {
                    bisect(&mut stack, &mut unresolved, &mut reason, c, z0, MIN_REL_WIDTH, "no contraction");
                }
            }
            Step::Undecided(why) => {
                bisect(&mut stack, &mut unresolved, &mut reason, z, z0, MIN_REL_WIDTH, &why);
            }
        }
    }
    roots.sort_by(|a, b| {
        for (x, y) in a.iter().zip(b) {
            match x.lo.partial_cmp(&y.lo) {
                Some(std::cmp::Ordering::Equal) | None => continue,
                Some(o) => return o,
            }
        }
        std::cmp::Ordering::Equal
    });
    let unique_flags = vec![true; roots.len()];
    let mut root_stability = Vec::with_capacity(roots.len());
    for r in &roots {
        root_stability.push(match sys.residual(r) {
            Ok(f) => {
                let mut a = Vec::with_capacity(n * n);
                for i in 0..n {
                    for j in 0..n {
                        a.push(f[i].g[j].neg()); // relaxation z' = -F(z)
                    }
                }
                interval_hurwitz(&a, n)
            }
            Err(_) => Stability::Unknown,
        });
    }
    let stability = if root_stability.is_empty() {
        Stability::Unknown
    } else if root_stability.iter().all(|s| *s == Stability::CertifiedStable) {
        Stability::CertifiedStable
    } else if root_stability.iter().all(|s| *s == Stability::CertifiedUnstable) {
        Stability::CertifiedUnstable
    } else {
        Stability::Unknown
    };
    RootEnclosureSet { roots, unique_flags, unresolved_boxes: unresolved, stability, root_stability, boxes_processed: processed, max_boxes, incomplete_reason: reason }
}

fn bisect(stack: &mut Vec<Vec<Iv>>, unresolved: &mut usize, reason: &mut Option<String>, z: Vec<Iv>, z0: &[Iv], min_rel: f64, why: &str) {
    let w = rel_widths(&z, z0);
    let mut j = 0usize;
    for k in 1..w.len() {
        if w[k] > w[j] {
            j = k;
        }
    }
    if w.is_empty() || w[j] <= min_rel {
        *unresolved += 1;
        if reason.is_none() {
            *reason = Some(format!("a box reached the resolution floor undecided ({why})"));
        }
        return;
    }
    // Split at a fixed irrational fraction rather than the midpoint: a root sitting exactly at a symmetric midpoint (e.g. z = 0 in
    // [-4, 4]) would otherwise land on the shared face of both halves and could never satisfy K(Z) in int(Z).
    let mid = (z[j].lo + SPLIT_FRACTION * (z[j].hi - z[j].lo)).max(z[j].lo).min(z[j].hi);
    if !(mid > z[j].lo && mid < z[j].hi) {
        *unresolved += 1;
        if reason.is_none() {
            *reason = Some(format!("a box cannot be bisected further ({why})"));
        }
        return;
    }
    let (mut upper, mut lower) = (z.clone(), z);
    upper[j] = Iv { lo: mid, hi: upper[j].hi };
    lower[j] = Iv { lo: lower[j].lo, hi: mid };
    stack.push(upper);
    stack.push(lower); // popped first: deterministic lower-half-first order
}

// ---------------------------------------------------------------------------------------------------------- JSON entry point
fn iv_json(b: &Iv) -> Value {
    serde_json::json!([b.lo, b.hi])
}

/// `{"equations": [EqIn], "block": BlockIn, "max_boxes": 256, "points": [{"env": {name: f64}, "state_box": {tear: [lo, hi]}}]}`
/// -> one `RootEnclosureSet` JSON object per point (a request fault is `Err`; a mathematical failure is an `unresolved` result).
pub fn enclosure_batch(req: &Value) -> Result<Value, String> {
    let eqs_in: Vec<EqIn> = serde_json::from_value(req.get("equations").cloned().ok_or("hybrid_enclosure needs `equations`")?)
        .map_err(|e| format!("bad equations: {e}"))?;
    let blk: BlockIn = serde_json::from_value(req.get("block").cloned().ok_or("hybrid_enclosure needs `block`")?).map_err(|e| format!("bad block: {e}"))?;
    let max_boxes = req.get("max_boxes").and_then(|v| v.as_u64()).map(|v| v as usize).unwrap_or(DEFAULT_MAX_BOXES).clamp(1, 100_000);
    let mut eqs: BTreeMap<String, EqIn> = BTreeMap::new();
    for e in eqs_in {
        if eqs.insert(e.target.clone(), e.clone()).is_some() {
            return Err(format!("duplicate equation target `{}`", e.target));
        }
    }
    let (tear, order): (Vec<String>, Vec<String>) =
        if blk.tear.is_empty() { (blk.nodes.clone(), Vec::new()) } else { (blk.tear.clone(), blk.order.clone()) };
    let points = req.get("points").and_then(|v| v.as_array()).ok_or("hybrid_enclosure needs `points`")?;
    let mut results = Vec::with_capacity(points.len());
    for p in points {
        let mut base: BTreeMap<String, f64> = BTreeMap::new();
        if let Some(Value::Object(m)) = p.get("env") {
            for (k, v) in m {
                base.insert(k.clone(), v.as_f64().ok_or_else(|| format!("env['{k}'] must be a number"))?);
            }
        }
        let mut z0 = Vec::with_capacity(tear.len());
        for name in &tear {
            let a = p.get("state_box").and_then(|b| b.get(name)).and_then(|v| v.as_array()).ok_or_else(|| format!("state_box needs `{name}`"))?;
            if a.len() != 2 {
                return Err(format!("state_box['{name}'] must be [lo, hi]"));
            }
            let (lo, hi) = (a[0].as_f64().ok_or("state_box bound must be a number")?, a[1].as_f64().ok_or("state_box bound must be a number")?);
            if !(lo.is_finite() && hi.is_finite() && lo < hi) {
                return Err(format!("state_box['{name}'] must be a finite non-degenerate interval"));
            }
            z0.push(Iv { lo, hi });
        }
        let sys = BlockSystem { eqs: &eqs, tear: tear.clone(), order: order.clone(), base: &base };
        let r = krawczyk_enclose(&sys, &z0, max_boxes);
        results.push(serde_json::json!({
            "roots": r.roots.iter().map(|b| Value::Array(b.iter().map(iv_json).collect())).collect::<Vec<_>>(),
            "unique_flags": r.unique_flags,
            "unresolved_boxes": r.unresolved_boxes,
            "stability": r.stability.as_str(),
            "root_stability": r.root_stability.iter().map(|s| s.as_str()).collect::<Vec<_>>(),
            "boxes_processed": r.boxes_processed,
            "max_boxes": r.max_boxes,
            "incomplete_reason": r.incomplete_reason,
        }));
    }
    Ok(serde_json::json!({"runtime": "biofax_sim_runtime", "version": env!("CARGO_PKG_VERSION"), "results": results}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn num(v: f64) -> Value {
        json!({"op": "const", "value": v})
    }
    fn var(n: &str) -> Value {
        json!({"op": "var", "name": n})
    }
    fn op(o: &str, a: Vec<Value>) -> Value {
        json!({"op": o, "args": a})
    }

    /// z^3 - 3 z + c = 0 (RESIDUAL form): three roots for |c| < 2, one for |c| > 2.
    fn cubic(c: f64) -> Value {
        let expr = op("add", vec![op("sub", vec![op("pow", vec![var("z"), num(3.0)]), op("mul", vec![num(3.0), var("z")])]), num(c)]);
        json!({
            "equations": [{"target": "z", "form": "RESIDUAL", "expr": expr}],
            "block": {"nodes": ["z"], "cyclic": true, "tear": ["z"], "order": []},
            "points": [{"env": {}, "state_box": {"z": [-4.0, 4.0]}}],
            "max_boxes": 256
        })
    }

    fn run(req: &Value) -> Value {
        enclosure_batch(req).unwrap()["results"][0].clone()
    }

    #[test]
    fn certifies_fixed_point_and_hurwitz() {
        let root = deuflhard_newton_1d(0.5, |x| x * x - 2.0, |x| 2.0 * x, 1e-10, 30).unwrap();
        assert!((root - std::f64::consts::SQRT_2).abs() < 1e-9);
        assert!(is_hurwitz_2x2(-1.0, 0.2, -0.3, -0.8));
        assert!(!is_hurwitz_2x2(0.5, 0.0, 0.0, -1.0));
    }

    #[test]
    fn next_up_down_are_bitwise_neighbours() {
        for x in [0.0, 1.0, -1.0, 1e-300, -1e-300, 0.1, 1e300, f64::MIN_POSITIVE, 5e-324] {
            assert!(next_up(x) > x && next_down(x) < x, "{x}");
            assert_eq!(next_down(next_up(x)), x, "{x}");
        }
        assert_eq!(next_up(1.0), 1.0 + f64::EPSILON);
        assert_eq!(next_up(f64::INFINITY), f64::INFINITY);
    }

    #[test]
    fn interval_ops_enclose_the_exact_result() {
        let (a, b) = (Iv::point(0.1), Iv::point(0.2));
        assert!(a.add(b).contains(0.3) && a.add(b).lo < a.add(b).hi);
        let x = Iv::new(-1.0, 2.0);
        let s = x.sqr();
        assert!(s.lo == 0.0 && s.hi >= 4.0);
        assert!(Iv::new(1.0, 2.0).div(Iv::new(-1.0, 1.0)).is_none());
        let q = Iv::point(1.0).div(Iv::point(3.0)).unwrap();
        assert!(q.lo < 1.0 / 3.0 && 1.0 / 3.0 < q.hi && q.hi - q.lo < 4e-16);
        let e = Iv::point(1.0).exp();
        assert!(e.contains(std::f64::consts::E));
        assert!(Iv::new(-2.0, 3.0).powi(3).unwrap().contains(-8.0) && Iv::new(-2.0, 3.0).powi(3).unwrap().contains(27.0));
        assert!(Iv::new(-2.0, 3.0).powi(2).unwrap().lo == 0.0);
    }

    #[test]
    fn cubic_fold_has_three_roots_inside_and_one_outside_the_fold() {
        for c in [0.0, 0.5, -0.5, 1.5, -1.5] {
            let r = run(&cubic(c));
            assert_eq!(r["roots"].as_array().unwrap().len(), 3, "c={c}: {r}");
            assert_eq!(r["unresolved_boxes"], 0, "c={c}");
            assert!(r["unique_flags"].as_array().unwrap().iter().all(|u| u == true));
            // the middle root is an unstable fold branch: the three roots are not all stable
            assert_ne!(r["stability"], "CertifiedStable", "c={c}");
        }
        for c in [2.5, -2.5, 4.0, -3.0] {
            let r = run(&cubic(c));
            assert_eq!(r["roots"].as_array().unwrap().len(), 1, "c={c}: {r}");
            assert_eq!(r["unresolved_boxes"], 0, "c={c}");
            assert_eq!(r["stability"], "CertifiedStable", "c={c}: {r}");
        }
    }

    #[test]
    fn enclosures_contain_the_true_roots_and_are_tight() {
        let r = run(&cubic(1.0));
        let roots: Vec<(f64, f64)> = r["roots"].as_array().unwrap().iter().map(|b| (b[0][0].as_f64().unwrap(), b[0][1].as_f64().unwrap())).collect();
        // z^3 - 3z + 1 = 0: 2 cos(2 pi / 9 + 2 pi k / 3)
        let truth = [2.0 * (2.0 * std::f64::consts::PI / 9.0 + 4.0 * std::f64::consts::PI / 3.0).cos(),
                     2.0 * (2.0 * std::f64::consts::PI / 9.0 + 2.0 * std::f64::consts::PI / 3.0).cos(),
                     2.0 * (2.0 * std::f64::consts::PI / 9.0).cos()];
        for t in truth {
            // `t` itself carries trig rounding error (~1e-15): compare within it, and require the enclosure to be tight
            assert!(roots.iter().any(|(lo, hi)| (t - (lo + hi) / 2.0).abs() < 1e-13 && hi - lo < 1e-9), "{t} not enclosed in {roots:?}");
            // rigorous containment: the enclosure brackets a sign change of z^3 - 3z + 1
        }
        for (lo, hi) in &roots {
            let p = |z: f64| z * z * z - 3.0 * z + 1.0;
            assert!(p(*lo) * p(*hi) <= 1e-30, "[{lo}, {hi}] does not bracket a root");
        }
    }

    #[test]
    fn degenerate_fold_point_is_never_certified_unique() {
        // c = 2: z^3 - 3z + 2 = (z-1)^2 (z+2): the double root cannot satisfy K(Z) in int(Z)
        let r = run(&cubic(2.0));
        assert!(r["unresolved_boxes"].as_u64().unwrap() > 0 || r["roots"].as_array().unwrap().len() == 1, "{r}");
        let n_roots = r["roots"].as_array().unwrap().len();
        assert!(n_roots <= 1, "the double root must not be reported as a unique root: {r}");
    }

    #[test]
    fn budget_cap_fails_closed_and_cannot_hang() {
        let mut req = cubic(0.5);
        req["max_boxes"] = json!(2);
        let r = run(&req);
        assert!(r["unresolved_boxes"].as_u64().unwrap() > 0, "{r}");
        assert!(r["boxes_processed"].as_u64().unwrap() <= 2);
    }

    #[test]
    fn unsupported_operator_is_unresolved_not_a_guess() {
        let req = json!({
            "equations": [{"target": "z", "form": "RESIDUAL", "expr": op("erf", vec![var("z")])}],
            "block": {"nodes": ["z"], "cyclic": true, "tear": ["z"], "order": []},
            "points": [{"env": {}, "state_box": {"z": [-1.0, 1.0]}}]
        });
        let r = run(&req);
        assert!(r["unresolved_boxes"].as_u64().unwrap() > 0 && r["roots"].as_array().unwrap().is_empty(), "{r}");
        assert!(r["incomplete_reason"].as_str().unwrap().contains("erf"));
    }

    #[test]
    fn monotone_electrochemical_style_loop_has_one_stable_root() {
        // j = ((E - 1) - c asinh(j / (2 j0))) / R : the ELECTROCHEMICAL template's tear equation (EXPLICIT form)
        let rhs = op("div", vec![
            op("sub", vec![num(0.9), op("mul", vec![num(0.0514), op("asinh", vec![op("div", vec![var("j"), num(2e-3)])])])]),
            num(1e-2),
        ]);
        let req = json!({
            "equations": [{"target": "j", "form": "EXPLICIT", "expr": rhs}],
            "block": {"nodes": ["j"], "cyclic": true, "tear": ["j"], "order": []},
            "points": [{"env": {}, "state_box": {"j": [-1000.0, 1000.0]}}]
        });
        let r = run(&req);
        assert_eq!(r["roots"].as_array().unwrap().len(), 1, "{r}");
        assert_eq!(r["unresolved_boxes"], 0);
        assert_eq!(r["stability"], "CertifiedStable");
    }

    #[test]
    fn interval_hurwitz_is_exact_routh_hurwitz_and_fails_closed() {
        let p = |v: f64| Iv::point(v);
        assert_eq!(interval_hurwitz(&[p(-1.0)], 1), Stability::CertifiedStable);
        assert_eq!(interval_hurwitz(&[p(1.0)], 1), Stability::CertifiedUnstable);
        assert_eq!(interval_hurwitz(&[Iv::new(-1.0, 1.0)], 1), Stability::Unknown);
        assert_eq!(interval_hurwitz(&[p(-1.0), p(0.2), p(-0.3), p(-0.8)], 2), Stability::CertifiedStable);
        assert_eq!(interval_hurwitz(&[p(0.5), p(0.0), p(0.0), p(-1.0)], 2), Stability::CertifiedUnstable); // saddle: det < 0
        assert_eq!(interval_hurwitz(&[p(-1.0), p(-2.0), p(2.0), p(-1.0)], 2), Stability::CertifiedStable); // focus
        assert_eq!(interval_hurwitz(&[p(0.1), p(1.0), p(-1.0), p(0.1)], 2), Stability::CertifiedUnstable); // unstable focus
        // an interval family that contains a marginal member is not certified
        assert_eq!(interval_hurwitz(&[Iv::new(-1.0, 0.0), p(0.0), p(0.0), p(-1.0)], 2), Stability::Unknown);
        // a marginal point matrix (det = 0) is not certified either
        assert!(!is_hurwitz_2x2(-1.0, 0.0, 0.0, 0.0));
        let g = [p(-3.0), p(1.0), p(1.0), p(1.0), p(-3.0), p(1.0), p(1.0), p(1.0), p(-3.0)];
        assert_eq!(interval_hurwitz(&g, 3), Stability::CertifiedStable);
        let g2 = [p(1.0), p(0.1), p(0.1), p(0.1), p(1.0), p(0.1), p(0.1), p(0.1), p(1.0)];
        assert_eq!(interval_hurwitz(&g2, 3), Stability::CertifiedUnstable);
    }

    #[test]
    fn two_dimensional_system_is_enclosed() {
        // x = y^2 - 1, y = x/2 + 0.1 (RESIDUAL-free EXPLICIT form): two real roots
        let req = json!({
            "equations": [
                {"target": "x", "form": "EXPLICIT", "expr": op("sub", vec![op("pow", vec![var("y"), num(2.0)]), num(1.0)])},
                {"target": "y", "form": "EXPLICIT", "expr": op("add", vec![op("mul", vec![num(0.5), var("x")]), num(0.1)])}
            ],
            "block": {"nodes": ["x", "y"], "cyclic": true, "tear": ["x", "y"], "order": []},
            "points": [{"env": {}, "state_box": {"x": [-5.0, 5.0], "y": [-5.0, 5.0]}}]
        });
        let r = run(&req);
        assert_eq!(r["roots"].as_array().unwrap().len(), 2, "{r}");
        assert_eq!(r["unresolved_boxes"], 0);
    }
}
