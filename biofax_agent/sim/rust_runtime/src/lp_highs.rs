//! Single-thread deterministic LP solver (HiGHS C++ FFI when `highs-ffi` feature is enabled,
//! pure-Rust Clarabel.rs fallback otherwise) for FBA, MDF, and equilibrated proteome blocks.

use crate::conic_clarabel::solve_lp_clarabel;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LpResult {
    pub status: String,
    pub objective: f64,
    pub primal: Vec<f64>,
    pub dual_rows: Vec<f64>,
    pub backend: String,
}

/// Solve min/max c^T x s.t. row_lb <= A x <= row_ub, col_lb <= x <= col_ub deterministically.
pub fn solve_lp_highs(
    c: &[f64],
    col_lb: &[f64],
    col_ub: &[f64],
    rows: &[(Vec<(usize, f64)>, f64, f64)],
    maximize: bool,
) -> LpResult {
    #[cfg(feature = "highs-ffi")]
    {
        use highs::{HighsModelStatus, RowProblem, Sense};
        let mut pb = RowProblem::default();
        let cols: Vec<_> = (0..c.len())
            .map(|j| pb.add_column(c[j], col_lb[j]..col_ub[j]))
            .collect();
        for (terms, rlb, rub) in rows {
            let row_terms: Vec<_> = terms.iter().map(|&(j, v)| (cols[j], v)).collect();
            pb.add_row(*rlb..*rub, row_terms);
        }
        let mut model = pb.optimise(if maximize { Sense::Maximise } else { Sense::Minimise });
        model.set_option("threads", 1);
        model.set_option("presolve", "on");
        let solved = model.solve();
        if solved.status() == HighsModelStatus::Optimal {
            let sol = solved.get_solution();
            return LpResult {
                status: "OPTIMAL".into(),
                objective: sol.columns().iter().zip(c.iter()).map(|(x, cj)| x * cj).sum(),
                primal: sol.columns().to_vec(),
                dual_rows: sol.dual_rows().to_vec(),
                backend: "highs".into(),
            };
        }
        return LpResult {
            status: format!("{:?}", solved.status()),
            objective: f64::NAN,
            primal: vec![],
            dual_rows: vec![],
            backend: "highs".into(),
        };
    }

    #[cfg(not(feature = "highs-ffi"))]
    {
        let n = c.len();
        let q: Vec<f64> = if maximize {
            c.iter().map(|v| -v).collect()
        } else {
            c.to_vec()
        };
        let mut eq_rows: Vec<(Vec<f64>, f64)> = Vec::new();
        let mut ineq_rows: Vec<(Vec<f64>, f64)> = Vec::new();

        for (terms, rlb, rub) in rows {
            let mut dense = vec![0.0; n];
            for &(j, v) in terms {
                dense[j] += v;
            }
            if (rlb - rub).abs() < 1e-12 && rlb.is_finite() {
                eq_rows.push((dense, *rlb));
            } else {
                if rub.is_finite() {
                    ineq_rows.push((dense.clone(), *rub));
                }
                if rlb.is_finite() {
                    ineq_rows.push((dense.iter().map(|v| -v).collect(), -*rlb));
                }
            }
        }
        for j in 0..n {
            if col_ub[j].is_finite() {
                let mut r = vec![0.0; n];
                r[j] = 1.0;
                ineq_rows.push((r, col_ub[j]));
            }
            if col_lb[j].is_finite() {
                let mut r = vec![0.0; n];
                r[j] = -1.0;
                ineq_rows.push((r, -col_lb[j]));
            }
        }
        let n_zero = eq_rows.len();
        let mut a_rows: Vec<Vec<f64>> = Vec::with_capacity(n_zero + ineq_rows.len());
        let mut b: Vec<f64> = Vec::with_capacity(n_zero + ineq_rows.len());
        for (r, rhs) in eq_rows {
            a_rows.push(r);
            b.push(rhs);
        }
        for (r, rhs) in ineq_rows {
            a_rows.push(r);
            b.push(rhs);
        }
        let res = solve_lp_clarabel(&q, &a_rows, &b, n_zero);
        let obj = if res.status == "OPTIMAL" {
            if maximize { -res.objective } else { res.objective }
        } else {
            f64::NAN
        };
        LpResult {
            status: res.status,
            objective: obj,
            primal: res.primal,
            dual_rows: res.dual,
            backend: "clarabel".into(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn solves_fba_and_mdf_linear_fixture() {
        let res = solve_lp_highs(
            &[0.0, 1.0],
            &[0.0, 0.0],
            &[10.0, 100.0],
            &[(vec![(0, -2.0), (1, 1.0)], f64::NEG_INFINITY, 0.0)],
            true,
        );
        assert_eq!(res.status, "OPTIMAL");
        assert!((res.objective - 20.0).abs() < 1e-6);
    }
}
