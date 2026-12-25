//! JSON batch front-end for the deterministic LP runtime (used by the `biofax_sim_cli` binary).
//!
//! The Python control plane serialises LP problems as `{"problems": [...]}` and receives one
//! result per problem, enabling differential (Python oracle vs. Rust runtime) parity checks.

use crate::lp_highs::solve_lp_highs;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Deserialize)]
pub struct LpRowIn {
    pub terms: Vec<(usize, f64)>,
    /// `null` means -infinity.
    pub lb: Option<f64>,
    /// `null` means +infinity.
    pub ub: Option<f64>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct LpProblemIn {
    pub c: Vec<f64>,
    pub col_lb: Vec<Option<f64>>,
    pub col_ub: Vec<Option<f64>>,
    pub rows: Vec<LpRowIn>,
    pub maximize: bool,
}

#[derive(Debug, Clone, Deserialize)]
pub struct BatchRequest {
    pub problems: Vec<LpProblemIn>,
}

#[derive(Debug, Clone, Serialize)]
pub struct LpResultOut {
    pub status: String,
    pub objective: Option<f64>,
    pub primal: Vec<f64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct BatchResponse {
    pub runtime: String,
    pub version: String,
    pub backend: String,
    pub results: Vec<LpResultOut>,
}

fn lo(v: Option<f64>) -> f64 {
    v.unwrap_or(f64::NEG_INFINITY)
}

fn hi(v: Option<f64>) -> f64 {
    v.unwrap_or(f64::INFINITY)
}

/// Solve every LP in the request deterministically and in order.
pub fn solve_batch(req: &BatchRequest) -> Result<BatchResponse, String> {
    let mut results = Vec::with_capacity(req.problems.len());
    let mut backend = String::from("none");
    for (k, p) in req.problems.iter().enumerate() {
        let n = p.c.len();
        if p.col_lb.len() != n || p.col_ub.len() != n {
            return Err(format!("problem {k}: column bound length mismatch"));
        }
        for r in &p.rows {
            if r.terms.iter().any(|&(j, _)| j >= n) {
                return Err(format!("problem {k}: row references column out of range"));
            }
        }
        let col_lb: Vec<f64> = p.col_lb.iter().map(|v| lo(*v)).collect();
        let col_ub: Vec<f64> = p.col_ub.iter().map(|v| hi(*v)).collect();
        let rows: Vec<(Vec<(usize, f64)>, f64, f64)> = p
            .rows
            .iter()
            .map(|r| (r.terms.clone(), lo(r.lb), hi(r.ub)))
            .collect();
        let res = solve_lp_highs(&p.c, &col_lb, &col_ub, &rows, p.maximize);
        backend = res.backend.clone();
        let objective = if res.objective.is_finite() { Some(res.objective) } else { None };
        results.push(LpResultOut {
            status: res.status,
            objective,
            primal: res.primal,
        });
    }
    Ok(BatchResponse {
        runtime: "biofax_sim_runtime".into(),
        version: env!("CARGO_PKG_VERSION").into(),
        backend,
        results,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn batch_solves_fixture_and_reports_infeasible() {
        let req: BatchRequest = serde_json::from_str(
            r#"{"problems":[
                {"c":[0.0,1.0],"col_lb":[0.0,0.0],"col_ub":[10.0,100.0],
                 "rows":[{"terms":[[0,-2.0],[1,1.0]],"lb":null,"ub":0.0}],"maximize":true},
                {"c":[1.0],"col_lb":[0.0],"col_ub":[1.0],
                 "rows":[{"terms":[[0,1.0]],"lb":5.0,"ub":null}],"maximize":true}
            ]}"#,
        )
        .unwrap();
        let out = solve_batch(&req).unwrap();
        assert_eq!(out.results[0].status, "OPTIMAL");
        assert!((out.results[0].objective.unwrap() - 20.0).abs() < 1e-6);
        assert_ne!(out.results[1].status, "OPTIMAL");
        assert!(out.results[1].objective.is_none());
    }

    #[test]
    fn batch_rejects_malformed_problem() {
        let req: BatchRequest = serde_json::from_str(
            r#"{"problems":[{"c":[1.0],"col_lb":[],"col_ub":[1.0],"rows":[],"maximize":true}]}"#,
        )
        .unwrap();
        assert!(solve_batch(&req).is_err());
    }
}
