//! Safe JSON-AST evaluator and Kahn-ordered block solver for the optional hybrid coupled-modeling mode.
//!
//! The AST is *data*, never code: a total function over a closed op set (`const`, `var`, `add`, `sub`, `mul`, `div`,
//! `pow`, `neg`, `exp`, `ln`, `sqrt`, `asinh`, `abs`, `min`, `max`). Acyclic blocks are evaluated in order; cyclic
//! blocks (a strongly connected component found by the Python control plane) are closed by `scc_solver::solve` on the
//! residual `r_k(x) = x_k - eval(eq_k, x)` (or `eval(eq_k, x)` for RESIDUAL equations). Every failure is typed.

use crate::scc_solver::{solve, NewtonParams};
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

fn args<'a>(node: &'a Value, min: usize, max: usize) -> Result<&'a Vec<Value>, String> {
    let a = node
        .get("args")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "AST node has no `args` array".to_string())?;
    if a.len() < min || a.len() > max {
        return Err(format!("AST op needs between {min} and {max} args, got {}", a.len()));
    }
    Ok(a)
}

/// Evaluate a JSON AST over `env`. Total: unknown ops / variables and non-finite results are `Err`, never a panic.
pub fn eval_ast(node: &Value, env: &BTreeMap<String, f64>) -> Result<f64, String> {
    let op = node.get("op").and_then(|v| v.as_str()).ok_or_else(|| "AST node has no `op`".to_string())?;
    let v = match op {
        "const" => node
            .get("value")
            .and_then(|v| v.as_f64())
            .ok_or_else(|| "const node has no numeric `value`".to_string())?,
        "var" => {
            let name = node.get("name").and_then(|v| v.as_str()).ok_or_else(|| "var node has no `name`".to_string())?;
            *env.get(name).ok_or_else(|| format!("unbound variable `{name}`"))?
        }
        "add" | "mul" | "min" | "max" => {
            let a = args(node, 2, usize::MAX)?;
            let mut acc = eval_ast(&a[0], env)?;
            for x in &a[1..] {
                let y = eval_ast(x, env)?;
                acc = match op {
                    "add" => acc + y,
                    "mul" => acc * y,
                    "min" => acc.min(y),
                    _ => acc.max(y),
                };
            }
            acc
        }
        "sub" | "div" | "pow" => {
            let a = args(node, 2, 2)?;
            let x = eval_ast(&a[0], env)?;
            let y = eval_ast(&a[1], env)?;
            match op {
                "sub" => x - y,
                "div" => {
                    if y == 0.0 {
                        return Err("division by zero".to_string());
                    }
                    x / y
                }
                _ => x.powf(y),
            }
        }
        "neg" | "exp" | "ln" | "sqrt" | "asinh" | "abs" => {
            let a = args(node, 1, 1)?;
            let x = eval_ast(&a[0], env)?;
            match op {
                "neg" => -x,
                "exp" => x.exp(),
                "ln" => x.ln(),
                "sqrt" => x.sqrt(),
                "asinh" => x.asinh(),
                _ => x.abs(),
            }
        }
        other => return Err(format!("unsupported AST op `{other}`")),
    };
    if v.is_finite() {
        Ok(v)
    } else {
        Err(format!("non-finite result in op `{op}`"))
    }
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
        let rep = solve(&mut f, &guess, &params).map_err(|fl| fl.code().to_string())?;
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
            EqIn { target: "x".into(), form: "EXPLICIT".into(), guess: Some(0.0),
                   expr: json!({"op":"add","args":[{"op":"mul","args":[{"op":"const","value":0.5},{"op":"var","name":"y"}]},{"op":"const","value":1.0}]}) },
            EqIn { target: "y".into(), form: "EXPLICIT".into(), guess: Some(0.0),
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
        let eqs = vec![EqIn { target: "x".into(), form: "RESIDUAL".into(), guess: Some(0.5),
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
        let e = EqIn { target: "x".into(), form: "EXPLICIT".into(), guess: None, expr: json!({"op":"const","value":1.0}) };
        let req = HybridBatchIn { equations: vec![e.clone(), e], blocks: vec![], points: vec![], residual_tol: None };
        assert!(solve_hybrid_batch(&req).is_err());
    }
}
