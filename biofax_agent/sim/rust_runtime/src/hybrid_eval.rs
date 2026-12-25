//! Safe JSON-AST evaluator and Kahn-ordered block solver for the optional hybrid coupled-modeling mode.
//!
//! The AST is *data*, never code: a total function over the closed 25-operator math registry (`const`, `var`, `add`, `sub`,
//! `mul`, `div`, `pow`, `neg`, `exp`, `ln`, `sqrt`, `asinh`, `abs`, `min`, `max` plus the hardened `expm1`, `log1p`, `hypot`,
//! `logsumexp`, `acosh`, `atanh`, `erf`, `erfc`, `thiele_eta`, `lambert_w0`); every failure is a typed `MathEvalError`. The
//! special functions are pure `std` (W. J. Cody's `erf` / `erfc`), so no dependency is added. Acyclic blocks are evaluated in order; cyclic
//! blocks (a strongly connected component found by the Python control plane) are closed by `scc_solver::solve` on the
//! residual `r_k(x) = x_k - eval(eq_k, x)` (or `eval(eq_k, x)` for RESIDUAL equations). Every failure is typed.

use crate::scc_solver::{solve_scaled, NewtonParams};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Debug, Clone, Deserialize)]
pub struct EqIn {
    pub target: String,
    #[serde(default = "explicit")]
    pub form: String,
    pub expr: Value,
    #[serde(default)]
    pub guess: Option<f64>,
    /// Declared typical magnitude of the target (scale-aware finite-difference step of the SCC Newton solve; absent = 1).
    #[serde(default)]
    pub typical_scale: Option<f64>,
}

fn explicit() -> String {
    "EXPLICIT".to_string()
}

#[derive(Debug, Clone, Deserialize)]
pub struct BlockIn {
    pub nodes: Vec<String>,
    #[serde(default)]
    pub cyclic: bool,
    /// Tear variables: the unknowns of the Newton / Anderson iteration (empty on a cyclic block means "all nodes").
    #[serde(default)]
    pub tear: Vec<String>,
    /// The remaining (non-tear) nodes in a valid evaluation order once the tear variables are fixed.
    #[serde(default)]
    pub order: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct PointIn {
    pub inputs: BTreeMap<String, f64>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct HybridBatchIn {
    pub equations: Vec<EqIn>,
    pub blocks: Vec<BlockIn>,
    pub points: Vec<PointIn>,
    #[serde(default)]
    pub residual_tol: Option<f64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct PointOut {
    pub status: String,
    pub failure: Option<String>,
    pub values: BTreeMap<String, f64>,
    pub max_residual: f64,
    pub newton_iters: usize,
    pub anderson_iters: usize,
    pub used_anderson: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct HybridBatchOut {
    pub runtime: String,
    pub version: String,
    pub results: Vec<PointOut>,
}

// ------------------------------------------------------------------------------------------------ total-function math
/// Typed, total-function failure taxonomy (identical to `schemas.math_ops.MathErrorCode` and `biofax_math::MathErrorCode`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MathEvalErrorCode {
    DivisionByZero,
    DomainViolation,
    Overflow,
    NonFinite,
    PrecisionCollapse,
    UnsupportedOperator,
}

impl MathEvalErrorCode {
    pub fn as_str(self) -> &'static str {
        match self {
            MathEvalErrorCode::DivisionByZero => "DivisionByZero",
            MathEvalErrorCode::DomainViolation => "DomainViolation",
            MathEvalErrorCode::Overflow => "Overflow",
            MathEvalErrorCode::NonFinite => "NonFinite",
            MathEvalErrorCode::PrecisionCollapse => "PrecisionCollapse",
            MathEvalErrorCode::UnsupportedOperator => "UnsupportedOperator",
        }
    }
}

#[derive(Debug, Clone)]
pub struct MathEvalError {
    pub code: MathEvalErrorCode,
    pub op: String,
    pub detail: String,
    /// `Overflow` / `PrecisionCollapse` may be retried in the isolated arbitrary-precision ball oracle (Python control plane).
    pub escalatable: bool,
}

impl MathEvalError {
    fn new(code: MathEvalErrorCode, op: &str, detail: impl Into<String>) -> Self {
        let escalatable = matches!(code, MathEvalErrorCode::Overflow | MathEvalErrorCode::PrecisionCollapse);
        MathEvalError { code, op: op.to_string(), detail: detail.into(), escalatable }
    }
    fn to_json(&self) -> Value {
        serde_json::json!({"code": self.code.as_str(), "op": self.op, "detail": self.detail, "escalatable": self.escalatable})
    }
}

impl std::fmt::Display for MathEvalError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} in op '{}': {}", self.code.as_str(), self.op, self.detail)
    }
}

pub const BRANCH_POINT: f64 = -0.36787944117144233; // nearest f64 to -1/e
const BRANCH_PROXIMITY_TOL: f64 = 1e-6;
const LAMBERT_ABS_TOL: f64 = 1e-13;
const LAMBERT_REL_TOL: f64 = 1e-12;
const LAMBERT_MAX_ITER: usize = 64;
const MAX_DEPTH: usize = 64;
/// Taylor / closed-form switch of `thiele_eta`: the closed form 3/a (coth a - 1/a) cancels catastrophically for small a
/// (4e-8 relative error at a = 1e-4, measured against Arb), the 8th-order Taylor series is exact to 7e-16 below 0.1.
const THIELE_TAYLOR_BELOW: f64 = 0.1;

/// (arity_min, arity_max) of every registry operator (a verbatim copy of `schemas.math_ops.MATH_OP_REGISTRY`).
fn arity(op: &str) -> Option<(usize, usize)> {
    Some(match op {
        "const" | "var" => (0, 0),
        "add" | "mul" | "min" | "max" | "logsumexp" => (2, 64),
        "sub" | "div" | "pow" | "hypot" => (2, 2),
        "neg" | "exp" | "ln" | "sqrt" | "asinh" | "abs" | "expm1" | "log1p" | "acosh" | "atanh" | "erf" | "erfc" | "thiele_eta"
        | "lambert_w0" => (1, 1),
        _ => return None,
    })
}

// ---- W. J. Cody (1969), "Rational Chebyshev approximations for the error function": three regimes, pure `std`.
const ERF_A: [f64; 5] = [3.16112374387056560e00, 1.13864154151050156e02, 3.77485237685302021e02, 3.20937758913846947e03, 1.85777706184603153e-1];
const ERF_B: [f64; 4] = [2.36012909523441209e01, 2.44024637934444173e02, 1.28261652607737228e03, 2.84423683343917062e03];
const ERF_C: [f64; 9] = [
    5.64188496988670089e-1, 8.88314979438837594e00, 6.61191906371416295e01, 2.98635138197400131e02, 8.81952221241769090e02,
    1.71204761263407058e03, 2.05107837782607147e03, 1.23033935479799725e03, 2.15311535474403846e-8,
];
const ERF_D: [f64; 8] = [
    1.57449261107098347e01, 1.17693950891312499e02, 5.37181101862009858e02, 1.62138957456669019e03, 3.29079923573345963e03,
    4.36261909014324716e03, 3.43936767414372164e03, 1.23033935480374942e03,
];
const ERF_P: [f64; 6] = [3.05326634961232344e-1, 3.60344899949804439e-1, 1.25781726111229246e-1, 1.60837851487422766e-2, 6.58749161529837803e-4, 1.63153871373020978e-2];
const ERF_Q: [f64; 5] = [2.56852019228982242e00, 1.87295284992346725e00, 5.27905102951428412e-1, 6.05183413124413191e-2, 2.33520497626869185e-3];
const SQRPI: f64 = 5.6418958354775628695e-1; // 1/sqrt(pi)
const ERF_THRESH: f64 = 0.46875;
const ERF_XBIG: f64 = 27.3; // erfc underflows to 0 beyond this

/// erfc(y) for y > THRESH (y >= 0), by Cody's rational forms with the split `ysq = floor(16 y)/16` exponentiation
/// that keeps the full 53-bit mantissa (`exp(-y^2)` evaluated as `exp(-ysq^2) * exp(-(y-ysq)(y+ysq))`).
fn erfc_tail(y: f64) -> f64 {
    let mut result;
    if y <= 4.0 {
        let mut xnum = ERF_C[8] * y;
        let mut xden = y;
        for i in 0..7 {
            xnum = (xnum + ERF_C[i]) * y;
            xden = (xden + ERF_D[i]) * y;
        }
        result = (xnum + ERF_C[7]) / (xden + ERF_D[7]);
    } else if y >= ERF_XBIG {
        return 0.0;
    } else {
        let ysq = 1.0 / (y * y);
        let mut xnum = ERF_P[5] * ysq;
        let mut xden = ysq;
        for i in 0..4 {
            xnum = (xnum + ERF_P[i]) * ysq;
            xden = (xden + ERF_Q[i]) * ysq;
        }
        result = ysq * (xnum + ERF_P[4]) / (xden + ERF_Q[4]);
        result = (SQRPI - result) / y;
    }
    let ysq = (y * 16.0).trunc() / 16.0;
    let del = (y - ysq) * (y + ysq);
    (-ysq * ysq).exp() * (-del).exp() * result
}

/// Error function (pure `std`, relative error ~1.5e-16 against libm).
pub fn erf_std(x: f64) -> f64 {
    let y = x.abs();
    if y <= ERF_THRESH {
        let ysq = y * y;
        let mut xnum = ERF_A[4] * ysq;
        let mut xden = ysq;
        for i in 0..3 {
            xnum = (xnum + ERF_A[i]) * ysq;
            xden = (xden + ERF_B[i]) * ysq;
        }
        return x * (xnum + ERF_A[3]) / (xden + ERF_B[3]);
    }
    let r = 0.5 - erfc_tail(y) + 0.5;
    if x < 0.0 {
        -r
    } else {
        r
    }
}

/// Complementary error function (pure `std`, relative error ~2.5e-16 against libm).
pub fn erfc_std(x: f64) -> f64 {
    let y = x.abs();
    if y <= ERF_THRESH {
        let ysq = y * y;
        let mut xnum = ERF_A[4] * ysq;
        let mut xden = ysq;
        for i in 0..3 {
            xnum = (xnum + ERF_A[i]) * ysq;
            xden = (xden + ERF_B[i]) * ysq;
        }
        let erf = x * (xnum + ERF_A[3]) / (xden + ERF_B[3]);
        return 1.0 - erf;
    }
    let r = erfc_tail(y);
    if x < 0.0 {
        2.0 - r
    } else {
        r
    }
}

/// Thiele-modulus effectiveness factor (see `portable_math.thiele_eta`): Taylor below 1e-4, asymptote above 20.
pub fn thiele_eta(phi: f64) -> f64 {
    let a = phi.abs();
    if a < THIELE_TAYLOR_BELOW {
        let p2 = a * a;
        let p4 = p2 * p2;
        let p6 = p4 * p2;
        let p8 = p4 * p4;
        return 1.0 - p2 / 15.0 + 2.0 * p4 / 315.0 - p6 / 1575.0 + 2.0 * p8 / 31185.0;
    }
    if a > 20.0 {
        return 3.0 / a - 3.0 / (a * a);
    }
    3.0 / a * (1.0 / a.tanh() - 1.0 / a)
}

fn lambert_initial(z: f64) -> f64 {
    if z < -0.3 {
        let p = (2.0 * (std::f64::consts::E * z + 1.0)).max(0.0).sqrt();
        return -1.0 + p - p * p / 3.0 + 11.0 / 72.0 * p * p * p;
    }
    if z < 3.0 {
        let l1 = z.ln_1p();
        return l1 * (1.0 - l1.ln_1p() / (2.0 + l1));
    }
    let l1 = z.ln();
    let l2 = l1.ln();
    l1 - l2 + l2 / l1
}

/// Principal Lambert W by Halley iteration, always followed by the forward-residual check (verify-by-inversion).
pub fn lambert_w0(z: f64) -> Result<f64, MathEvalError> {
    let op = "lambert_w0";
    if z < BRANCH_POINT {
        return Err(MathEvalError::new(MathEvalErrorCode::DomainViolation, op, format!("z={z:?} < -1/e: W0 is not real")));
    }
    if (z - BRANCH_POINT).abs() <= BRANCH_PROXIMITY_TOL {
        return Err(MathEvalError::new(MathEvalErrorCode::PrecisionCollapse, op, "z is within 1e-6 of the branch point -1/e (dW/dz is singular)"));
    }
    if z == 0.0 {
        return Ok(0.0);
    }
    let mut w = lambert_initial(z);
    for _ in 0..LAMBERT_MAX_ITER {
        let ew = w.exp();
        let f = w * ew - z;
        let wp1 = w + 1.0;
        let den = ew * wp1 - (w + 2.0) * f / (2.0 * wp1);
        if den == 0.0 || den.is_nan() {
            return Err(MathEvalError::new(MathEvalErrorCode::PrecisionCollapse, op, "Halley denominator vanished"));
        }
        let dw = f / den;
        w -= dw;
        if !w.is_finite() {
            return Err(MathEvalError::new(MathEvalErrorCode::PrecisionCollapse, op, "Halley iterate left the finite range"));
        }
        if dw.abs() <= 1e-15 * w.abs() {
            break;
        }
    }
    let resid = (w * w.exp() - z).abs();
    if !(resid <= LAMBERT_ABS_TOL + LAMBERT_REL_TOL * z.abs()) {
        return Err(MathEvalError::new(
            MathEvalErrorCode::PrecisionCollapse,
            op,
            format!("forward residual {resid:.3e} exceeds tolerance (verify-by-inversion failed)"),
        ));
    }
    Ok(w)
}

fn acosh_accurate(x: f64) -> f64 {
    // ln(x + sqrt(x^2 - 1)) loses all digits near 1; use ln_1p(t + sqrt(t (t + 2))) with t = x - 1 instead.
    if x > 268435456.0 {
        return x.ln() + std::f64::consts::LN_2;
    }
    let t = x - 1.0;
    (t + (t * (t + 2.0)).sqrt()).ln_1p()
}

fn fin(op: &str, x: f64) -> Result<f64, MathEvalError> {
    if x.is_nan() {
        Err(MathEvalError::new(MathEvalErrorCode::NonFinite, op, "result is NaN"))
    } else if x.is_infinite() {
        Err(MathEvalError::new(MathEvalErrorCode::Overflow, op, "result overflows a finite double"))
    } else {
        Ok(x)
    }
}

fn dom<T>(op: &str, detail: String) -> Result<T, MathEvalError> {
    Err(MathEvalError::new(MathEvalErrorCode::DomainViolation, op, detail))
}

fn pow_checked(x: f64, y: f64) -> Result<f64, MathEvalError> {
    if x < 0.0 && y != y.floor() {
        return dom("pow", format!("negative base {x:?} needs an integer exponent (got {y:?})"));
    }
    if x == 0.0 {
        if y < 0.0 {
            return Err(MathEvalError::new(MathEvalErrorCode::DivisionByZero, "pow", "0 raised to a negative exponent"));
        }
        if y == 0.0 {
            return dom("pow", "0^0 is undefined".to_string());
        }
    }
    fin("pow", x.powf(y))
}

fn unary(op: &str, x: f64) -> Result<f64, MathEvalError> {
    let v = match op {
        "neg" => -x,
        "exp" => x.exp(),
        "ln" => {
            if x <= 0.0 {
                return dom(op, format!("ln({x:?}) needs x > 0"));
            }
            x.ln()
        }
        "sqrt" => {
            if x < 0.0 {
                return dom(op, format!("sqrt({x:?}) needs x >= 0"));
            }
            x.sqrt()
        }
        "asinh" => x.asinh(),
        "abs" => x.abs(),
        "expm1" => x.exp_m1(),
        "log1p" => {
            if x <= -1.0 {
                return dom(op, format!("log1p({x:?}) needs x > -1"));
            }
            x.ln_1p()
        }
        "acosh" => {
            if x < 1.0 {
                return dom(op, format!("acosh({x:?}) needs x >= 1"));
            }
            acosh_accurate(x)
        }
        "atanh" => {
            if !(-1.0 < x && x < 1.0) {
                return dom(op, format!("atanh({x:?}) needs |x| < 1"));
            }
            x.atanh()
        }
        "erf" => erf_std(x),
        "erfc" => erfc_std(x),
        "thiele_eta" => thiele_eta(x),
        "lambert_w0" => lambert_w0(x)?,
        other => return Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, other, format!("unsupported operator '{other}'"))),
    };
    fin(op, v)
}

fn logsumexp(xs: &[f64]) -> f64 {
    let m = xs.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let mut s = 0.0;
    for x in xs {
        s += (x - m).exp();
    }
    m + s.ln()
}

/// Total evaluation of a JSON AST over the 25-operator registry: a finite value or a typed `MathEvalError`. Never panics.
pub fn eval_math_ast(node: &Value, env: &BTreeMap<String, f64>) -> Result<f64, MathEvalError> {
    eval_depth(node, env, 0)
}

fn eval_depth(node: &Value, env: &BTreeMap<String, f64>, depth: usize) -> Result<f64, MathEvalError> {
    if depth > MAX_DEPTH {
        return Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, "<deep>", format!("AST nested deeper than {MAX_DEPTH}")));
    }
    let op = match node.get("op").and_then(|v| v.as_str()) {
        Some(o) => o,
        None => return Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, "<node>", "AST node must be an object with a string `op`")),
    };
    let (lo, hi) = match arity(op) {
        Some(a) => a,
        None => {
            let shown: String = op.chars().take(64).collect();
            return Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, &shown, format!("unsupported operator '{shown}'")));
        }
    };
    match op {
        "const" => {
            return match node.get("value").and_then(|v| v.as_f64()) {
                Some(v) => fin(op, v),
                None => Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, op, "const needs a numeric `value`")),
            };
        }
        "var" => {
            let name = match node.get("name").and_then(|v| v.as_str()) {
                Some(n) if !n.is_empty() => n,
                _ => return Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, op, "var needs a non-empty `name`")),
            };
            return match env.get(name) {
                Some(v) => fin(op, *v),
                None => dom(op, format!("unbound variable '{name}'")),
            };
        }
        _ => {}
    }
    let args = match node.get("args").and_then(|v| v.as_array()) {
        Some(a) if a.len() >= lo && a.len() <= hi => a,
        Some(a) => {
            return Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, op, format!("op '{op}' needs {lo}..{hi} args, got {}", a.len())))
        }
        None => return Err(MathEvalError::new(MathEvalErrorCode::UnsupportedOperator, op, format!("op '{op}' needs {lo}..{hi} args, got none"))),
    };
    let mut vals = Vec::with_capacity(args.len());
    for a in args {
        vals.push(eval_depth(a, env, depth + 1)?);
    }
    match op {
        "add" | "mul" | "min" | "max" => {
            let mut acc = vals[0];
            for &y in &vals[1..] {
                acc = match op {
                    "add" => fin(op, acc + y)?,
                    "mul" => fin(op, acc * y)?,
                    "min" => acc.min(y),
                    _ => acc.max(y),
                };
            }
            Ok(acc)
        }
        "sub" => fin(op, vals[0] - vals[1]),
        "div" => {
            if vals[1] == 0.0 {
                return Err(MathEvalError::new(MathEvalErrorCode::DivisionByZero, op, "division by zero"));
            }
            fin(op, vals[0] / vals[1])
        }
        "pow" => pow_checked(vals[0], vals[1]),
        "hypot" => fin(op, vals[0].hypot(vals[1])),
        "logsumexp" => fin(op, logsumexp(&vals)),
        _ => unary(op, vals[0]),
    }
}

/// Back-compat string-error wrapper used by the hybrid block solver.
pub fn eval_ast(node: &Value, env: &BTreeMap<String, f64>) -> Result<f64, String> {
    eval_math_ast(node, env).map_err(|e| e.to_string())
}

/// The standalone `math_eval` function body (`{"ast": ..., "env": {...}}`). `Err` = malformed request (BAD_ARGUMENT);
/// a mathematical failure is an `Ok` *result* (`status: "ERROR"`): the evaluator is a total function.
pub fn math_eval_request(args: &Value) -> Result<Value, String> {
    let ast = match args.get("ast") {
        Some(a) => a,
        None => return Err("math_eval needs args.ast (a JSON AST object)".to_string()),
    };
    let mut env: BTreeMap<String, f64> = BTreeMap::new();
    match args.get("env") {
        None => {}
        Some(Value::Object(m)) => {
            for (k, v) in m {
                match v.as_f64() {
                    Some(x) if x.is_finite() && !v.is_boolean() => {
                        env.insert(k.clone(), x);
                    }
                    _ => return Err(format!("math_eval env['{k}'] must be a finite number")),
                }
            }
        }
        Some(_) => return Err("math_eval args.env must be an object {name: number}".to_string()),
    }
    Ok(match eval_math_ast(ast, &env) {
        Ok(v) => serde_json::json!({"status": "OK", "value": v}),
        Err(e) => serde_json::json!({"status": "ERROR", "error": e.to_json()}),
    })
}

/// `biofax_sim_cli --math-batch`: `{"requests": [{"ast": ..., "env": {...}}, ...]}` -> one total result per request.
pub fn math_batch(req: &Value) -> Result<Value, String> {
    let reqs = req.get("requests").and_then(|v| v.as_array()).ok_or_else(|| "math batch needs `requests` (list)".to_string())?;
    let mut results = Vec::with_capacity(reqs.len());
    for r in reqs {
        results.push(match math_eval_request(r) {
            Ok(v) => v,
            Err(msg) => serde_json::json!({"status": "BAD_ARGUMENT", "message": msg}),
        });
    }
    Ok(serde_json::json!({"runtime": "biofax_sim_runtime", "version": env!("CARGO_PKG_VERSION"), "results": results}))
}

fn eq_residual(eq: &EqIn, env: &BTreeMap<String, f64>) -> f64 {
    match eval_ast(&eq.expr, env) {
        Ok(v) => {
            if eq.form == "RESIDUAL" {
                v
            } else {
                env.get(&eq.target).copied().unwrap_or(f64::NAN) - v
            }
        }
        Err(_) => f64::NAN,
    }
}

/// Solve one operating point: returns the full variable map or a typed failure code.
pub fn solve_hybrid_point(
    eqs: &BTreeMap<String, EqIn>,
    blocks: &[BlockIn],
    inputs: &BTreeMap<String, f64>,
    residual_tol: f64,
) -> Result<PointOut, String> {
    let mut env = inputs.clone();
    let mut max_res = 0.0f64;
    let (mut newton, mut anderson, mut used_anderson) = (0usize, 0usize, false);
    for blk in blocks {
        let acyclic_explicit = !blk.cyclic
            && blk.nodes.len() == 1
            && eqs.get(&blk.nodes[0]).map(|e| e.form != "RESIDUAL").unwrap_or(false);
        if acyclic_explicit {
            let eq = &eqs[&blk.nodes[0]];
            let v = eval_ast(&eq.expr, &env).map_err(|e| format!("EVAL_ERROR: {} ({e})", eq.target))?;
            env.insert(eq.target.clone(), v);
            continue;
        }
        // Tearing: iterate only on the tear variables; the rest of the block is evaluated explicitly in `order`.
        let (tear, order): (Vec<String>, Vec<String>) = if blk.tear.is_empty() {
            (blk.nodes.clone(), Vec::new())
        } else {
            (blk.tear.clone(), blk.order.clone())
        };
        let mut guess = Vec::with_capacity(tear.len());
        for n in &tear {
            let eq = eqs.get(n).ok_or_else(|| format!("EVAL_ERROR: no equation for `{n}`"))?;
            guess.push(env.get(n).copied().or(eq.guess).unwrap_or(1.0));
        }
        for n in &order {
            if !eqs.contains_key(n) {
                return Err(format!("EVAL_ERROR: no equation for `{n}`"));
            }
        }
        let params = NewtonParams { residual_tol, ..NewtonParams::default() };
        let typical: Vec<f64> = tear.iter().map(|n| eqs[n].typical_scale.unwrap_or(1.0)).collect();
        let mut f = |x: &[f64]| -> Vec<f64> {
            let mut e = env.clone();
            for (k, n) in tear.iter().enumerate() {
                e.insert(n.clone(), x[k]);
            }
            for n in &order {
                let eq = &eqs[n];
                match eval_ast(&eq.expr, &e) {
                    Ok(v) => {
                        e.insert(eq.target.clone(), v);
                    }
                    Err(_) => return vec![f64::NAN; tear.len()],
                }
            }
            tear.iter().map(|n| eq_residual(&eqs[n], &e)).collect()
        };
        let rep = solve_scaled(&mut f, &guess, &params, &typical).map_err(|fl| fl.code().to_string())?;
        for (k, n) in tear.iter().enumerate() {
            env.insert(n.clone(), rep.x[k]);
        }
        for n in &order {
            let eq = &eqs[n];
            let v = eval_ast(&eq.expr, &env).map_err(|e| format!("EVAL_ERROR: {} ({e})", eq.target))?;
            env.insert(eq.target.clone(), v);
        }
        max_res = max_res.max(rep.residual_inf);
        newton += rep.newton_iters;
        anderson += rep.anderson_iters;
        used_anderson |= rep.used_anderson;
    }
    if env.values().any(|v| !v.is_finite()) {
        return Err("NON_FINITE".to_string());
    }
    Ok(PointOut {
        status: "OK".to_string(),
        failure: None,
        values: env,
        max_residual: max_res,
        newton_iters: newton,
        anderson_iters: anderson,
        used_anderson,
    })
}

/// Solve every point of a batch deterministically and in order (a failed point is reported, never skipped).
pub fn solve_hybrid_batch(req: &HybridBatchIn) -> Result<HybridBatchOut, String> {
    let mut eqs: BTreeMap<String, EqIn> = BTreeMap::new();
    for e in &req.equations {
        if eqs.insert(e.target.clone(), e.clone()).is_some() {
            return Err(format!("duplicate equation target `{}`", e.target));
        }
    }
    let tol = req.residual_tol.unwrap_or(1e-12);
    let mut results = Vec::with_capacity(req.points.len());
    for p in &req.points {
        match solve_hybrid_point(&eqs, &req.blocks, &p.inputs, tol) {
            Ok(o) => results.push(o),
            Err(code) => results.push(PointOut {
                status: "FAILED".to_string(),
                failure: Some(code),
                values: BTreeMap::new(),
                max_residual: f64::NAN,
                newton_iters: 0,
                anderson_iters: 0,
                used_anderson: false,
            }),
        }
    }
    Ok(HybridBatchOut {
        runtime: "biofax_sim_runtime".to_string(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        results,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn env(pairs: &[(&str, f64)]) -> BTreeMap<String, f64> {
        pairs.iter().map(|(k, v)| (k.to_string(), *v)).collect()
    }

    #[test]
    fn evaluates_closed_op_set_and_rejects_the_rest() {
        let e = env(&[("x", 2.0)]);
        let ast = json!({"op":"add","args":[{"op":"var","name":"x"},{"op":"mul","args":[{"op":"const","value":3.0},{"op":"var","name":"x"}]}]});
        assert_eq!(eval_ast(&ast, &e).unwrap(), 8.0);
        assert!(eval_ast(&json!({"op":"system","args":[]}), &e).is_err());
        assert!(eval_ast(&json!({"op":"var","name":"nope"}), &e).is_err());
        assert!(eval_ast(&json!({"op":"div","args":[{"op":"const","value":1.0},{"op":"const","value":0.0}]}), &e).is_err());
    }

    #[test]
    fn cyclic_block_is_closed_by_newton() {
        // y = cos(x*0) style loop: x = 0.5 * y + 1, y = 0.25 * x  => x = 1/(1-0.125)
        let eqs = vec![
            EqIn { target: "x".into(), form: "EXPLICIT".into(), guess: Some(0.0), typical_scale: None,
                   expr: json!({"op":"add","args":[{"op":"mul","args":[{"op":"const","value":0.5},{"op":"var","name":"y"}]},{"op":"const","value":1.0}]}) },
            EqIn { target: "y".into(), form: "EXPLICIT".into(), guess: Some(0.0), typical_scale: None,
                   expr: json!({"op":"mul","args":[{"op":"const","value":0.25},{"op":"var","name":"x"}]}) },
        ];
        let req = HybridBatchIn {
            equations: eqs,
            blocks: vec![BlockIn { nodes: vec!["x".into(), "y".into()], cyclic: true, tear: vec!["x".into()], order: vec!["y".into()] }],
            points: vec![PointIn { inputs: BTreeMap::new() }],
            residual_tol: None,
        };
        let out = solve_hybrid_batch(&req).unwrap();
        let r = &out.results[0];
        assert_eq!(r.status, "OK");
        assert!((r.values["x"] - 1.0 / 0.875).abs() < 1e-10);
    }

    #[test]
    fn unsolvable_cycle_fails_closed() {
        let eqs = vec![EqIn { target: "x".into(), form: "RESIDUAL".into(), guess: Some(0.5), typical_scale: None,
                              expr: json!({"op":"add","args":[{"op":"mul","args":[{"op":"var","name":"x"},{"op":"var","name":"x"}]},{"op":"const","value":1.0}]}) }];
        let req = HybridBatchIn {
            equations: eqs,
            blocks: vec![BlockIn { nodes: vec!["x".into()], cyclic: true, tear: vec![], order: vec![] }],
            points: vec![PointIn { inputs: BTreeMap::new() }],
            residual_tol: None,
        };
        let out = solve_hybrid_batch(&req).unwrap();
        assert_eq!(out.results[0].status, "FAILED");
    }

    #[test]
    fn duplicate_targets_are_rejected() {
        let e = EqIn { target: "x".into(), form: "EXPLICIT".into(), guess: None, typical_scale: None, expr: json!({"op":"const","value":1.0}) };
        let req = HybridBatchIn { equations: vec![e.clone(), e], blocks: vec![], points: vec![], residual_tol: None };
        assert!(solve_hybrid_batch(&req).is_err());
    }

    fn rel(a: f64, b: f64) -> f64 {
        if a == b {
            0.0
        } else {
            (a - b).abs() / b.abs().max(f64::MIN_POSITIVE)
        }
    }

    #[test]
    fn cody_erf_and_erfc_match_reference_values() {
        // reference values from a 50-digit evaluation (mpmath)
        let erf = [(0.1, 0.1124629160182849), (0.5, 0.5204998778130465), (1.0, 0.8427007929497149), (2.0, 0.9953222650189527), (-1.5, -0.9661051464753108)];
        for (x, want) in erf {
            assert!(rel(erf_std(x), want) < 1e-14, "erf({x}) = {} want {want}", erf_std(x));
        }
        let erfc = [(0.25, 0.7236736098317631), (1.0, 0.15729920705028513), (3.0, 2.209049699858544e-05), (6.0, 2.1519736712498913e-17), (10.0, 2.088487583762545e-45), (-2.0, 1.9953222650189528)];
        for (x, want) in erfc {
            assert!(rel(erfc_std(x), want) < 1e-14, "erfc({x}) = {} want {want}", erfc_std(x));
        }
        assert_eq!(erf_std(0.0), 0.0);
        assert_eq!(erfc_std(40.0), 0.0);
        assert!((erf_std(40.0) - 1.0).abs() < 1e-16 && (erf_std(-40.0) + 1.0).abs() < 1e-16);
    }

    #[test]
    fn thiele_eta_branches_are_continuous_and_exact_at_the_limits() {
        assert_eq!(thiele_eta(0.0), 1.0);
        assert!(rel(thiele_eta(1e-5), 1.0 - 1e-10 / 15.0) < 1e-15);
        // continuity across both switch points
        assert!(rel(thiele_eta(0.1 * (1.0 - 1e-11)), thiele_eta(0.1 * (1.0 + 1e-11))) < 1e-12);
        assert!(rel(thiele_eta(20.0 * (1.0 - 1e-12)), thiele_eta(20.0 * (1.0 + 1e-12))) < 1e-9);
        assert!(rel(thiele_eta(1.0), 3.0 * (1.0 / 1.0_f64.tanh() - 1.0)) < 1e-15);
        assert_eq!(thiele_eta(-3.0), thiele_eta(3.0));
        assert!(rel(thiele_eta(1e6), 3e-6 - 3e-12) < 1e-12);
    }

    #[test]
    fn lambert_w0_verifies_by_inversion_and_fails_closed_at_the_branch_point() {
        assert!(rel(lambert_w0(1.0).unwrap(), 0.5671432904097838) < 1e-14);
        assert!(rel(lambert_w0(std::f64::consts::E).unwrap(), 1.0) < 1e-14);
        assert!(rel(lambert_w0(-0.2).unwrap(), -0.25917110181907177) < 1e-13);
        assert!(rel(lambert_w0(1e300).unwrap(), 684.2472086297608) < 1e-13);
        assert_eq!(lambert_w0(0.0).unwrap(), 0.0);
        assert_eq!(lambert_w0(-0.5).unwrap_err().code, MathEvalErrorCode::DomainViolation);
        let near = lambert_w0(BRANCH_POINT + 1e-9).unwrap_err();
        assert_eq!(near.code, MathEvalErrorCode::PrecisionCollapse);
        assert!(near.escalatable);
        for z in [-0.36, -0.1, 1e-10, 0.5, 2.0, 10.0, 1e3, 1e8] {
            let w = lambert_w0(z).unwrap();
            assert!((w * w.exp() - z).abs() <= 1e-13 + 1e-12 * z.abs(), "z={z} w={w}");
        }
    }

    #[test]
    fn registry_ops_are_total_functions_with_typed_errors() {
        let e = env(&[("x", 0.0)]);
        let call = |op: &str, args: Vec<f64>| -> Result<f64, MathEvalError> {
            let kids: Vec<Value> = args.iter().map(|v| json!({"op":"const","value":v})).collect();
            eval_math_ast(&json!({"op":op,"args":kids}), &e)
        };
        assert_eq!(call("div", vec![1.0, 0.0]).unwrap_err().code, MathEvalErrorCode::DivisionByZero);
        assert_eq!(call("ln", vec![0.0]).unwrap_err().code, MathEvalErrorCode::DomainViolation);
        assert_eq!(call("exp", vec![800.0]).unwrap_err().code, MathEvalErrorCode::Overflow);
        assert_eq!(call("mul", vec![1e200, 1e200]).unwrap_err().code, MathEvalErrorCode::Overflow);
        assert_eq!(call("pow", vec![-8.0, 0.5]).unwrap_err().code, MathEvalErrorCode::DomainViolation);
        assert_eq!(call("pow", vec![0.0, -1.0]).unwrap_err().code, MathEvalErrorCode::DivisionByZero);
        assert_eq!(call("pow", vec![-2.0, 3.0]).unwrap(), -8.0);
        assert_eq!(call("log1p", vec![-1.0]).unwrap_err().code, MathEvalErrorCode::DomainViolation);
        assert_eq!(call("acosh", vec![0.5]).unwrap_err().code, MathEvalErrorCode::DomainViolation);
        assert_eq!(call("atanh", vec![1.0]).unwrap_err().code, MathEvalErrorCode::DomainViolation);
        assert_eq!(call("expm1", vec![1000.0]).unwrap_err().code, MathEvalErrorCode::Overflow);
        assert_eq!(call("hypot", vec![3.0, 4.0]).unwrap(), 5.0);
        assert_eq!(call("min", vec![1.0]).unwrap_err().code, MathEvalErrorCode::UnsupportedOperator); // arity
        assert_eq!(call("bessel_j0", vec![1.0]).unwrap_err().code, MathEvalErrorCode::UnsupportedOperator);
        assert!(rel(call("logsumexp", vec![1000.0, 1000.0]).unwrap(), 1000.0 + std::f64::consts::LN_2) < 1e-15);
        let x1 = 1.0 + 1e-10;
        assert!(rel(call("acosh", vec![x1]).unwrap(), (2.0 * (x1 - 1.0)).sqrt()) < 1e-9);
        assert_eq!(eval_math_ast(&json!({"op":"var","name":"nope"}), &e).unwrap_err().code, MathEvalErrorCode::DomainViolation);
        assert_eq!(eval_math_ast(&json!(42), &e).unwrap_err().code, MathEvalErrorCode::UnsupportedOperator);
        // a pathologically deep AST is a typed error, not a stack overflow
        let mut deep = json!({"op":"const","value":1.0});
        for _ in 0..200 {
            deep = json!({"op":"neg","args":[deep]});
        }
        assert_eq!(eval_math_ast(&deep, &e).unwrap_err().code, MathEvalErrorCode::UnsupportedOperator);
    }

    #[test]
    fn math_eval_request_reports_failures_as_results_and_rejects_malformed_requests() {
        let ok = math_eval_request(&json!({"ast": {"op":"erf","args":[{"op":"var","name":"x"}]}, "env": {"x": 1.0}})).unwrap();
        assert_eq!(ok["status"], "OK");
        let err = math_eval_request(&json!({"ast": {"op":"ln","args":[{"op":"const","value":-1.0}]}, "env": {}})).unwrap();
        assert_eq!(err["status"], "ERROR");
        assert_eq!(err["error"]["code"], "DomainViolation");
        assert!(math_eval_request(&json!({"env": {}})).is_err());
        assert!(math_eval_request(&json!({"ast": {"op":"const","value":1.0}, "env": {"x": "nan"}})).is_err());
        let batch = math_batch(&json!({"requests": [{"ast": {"op":"const","value":1.0}}, {"env": {}}]})).unwrap();
        assert_eq!(batch["results"][0]["status"], "OK");
        assert_eq!(batch["results"][1]["status"], "BAD_ARGUMENT");
    }
}
