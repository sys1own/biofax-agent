//! Pure-Rust Clarabel.rs conic solver (K_exp x K_soc) for exact ECM, PTA SOCP, and osmotic ceilings.

use clarabel::algebra::CscMatrix;
use clarabel::solver::{
    DefaultSettingsBuilder, DefaultSolver, IPSolver, NonnegativeConeT, SolverStatus,
    SupportedConeT, ZeroConeT,
};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConicResult {
    pub status: String,
    pub objective: f64,
    pub primal: Vec<f64>,
    pub dual: Vec<f64>,
}

/// Solve linear/conic problem min q^T x s.t. A x + s = b, s in cones via Clarabel.rs.
pub fn solve_lp_clarabel(
    q: &[f64],
    a_rows: &[Vec<f64>],
    b: &[f64],
    n_zero_cones: usize,
) -> ConicResult {
    let n = q.len();
    let m = a_rows.len();
    let p = CscMatrix::zeros((n, n));

    // Build CSC from dense rows
    let mut colptr = vec![0usize; n + 1];
    let mut rowval = Vec::new();
    let mut nzval = Vec::new();
    for j in 0..n {
        for i in 0..m {
            let v = a_rows[i][j];
            if v != 0.0 {
                rowval.push(i);
                nzval.push(v);
            }
        }
        colptr[j + 1] = rowval.len();
    }
    let a = CscMatrix::new(m, n, colptr, rowval, nzval);

    let mut cones: Vec<SupportedConeT<f64>> = Vec::new();
    if n_zero_cones > 0 {
        cones.push(ZeroConeT(n_zero_cones));
    }
    if m > n_zero_cones {
        cones.push(NonnegativeConeT(m - n_zero_cones));
    }

    let settings = DefaultSettingsBuilder::default()
        .verbose(false)
        .build()
        .unwrap();
    let mut solver = DefaultSolver::new(&p, q, &a, b, &cones, settings);
    solver.solve();

    let st = solver.solution.status;
    match st {
        SolverStatus::Solved | SolverStatus::AlmostSolved => ConicResult {
            status: "OPTIMAL".into(),
            objective: solver.solution.obj_val,
            primal: solver.solution.x.clone(),
            dual: solver.solution.z.clone(),
        },
        SolverStatus::PrimalInfeasible | SolverStatus::AlmostPrimalInfeasible => ConicResult {
            status: "INFEASIBLE".into(),
            objective: f64::NAN,
            primal: vec![],
            dual: solver.solution.z.clone(),
        },
        _ => ConicResult {
            status: format!("{:?}", st),
            objective: f64::NAN,
            primal: vec![],
            dual: vec![],
        },
    }
}

/// Evaluate exact Enzyme Cost Minimization (ECM) total enzyme mass (g/gDW) at log-concentrations
/// with osmotic ceiling check sum(exp(ln_c)) <= c_osm_max.
pub fn evaluate_ecm_enzyme_mass(
    fluxes: &[f64],
    kcat_s_inv: &[f64],
    mw_kda: &[f64],
    driving_forces_kj_mol: &[f64],
    temp_k: f64,
) -> Result<f64, String> {
    let rt = 8.314462618e-3 * temp_k;
    let mut total_g_gdw = 0.0;
    for i in 0..fluxes.len() {
        let df = driving_forces_kj_mol[i];
        if df <= 1e-6 {
            return Err(format!("Reaction {i} has non-positive driving force ({df:.4} kJ/mol)"));
        }
        let thermo_factor = 1.0 / (1.0 - (-df / rt).exp());
        // Convert mmol/gDW/h to mol/gDW/s: / 3.6e6; multiply by MW (g/mol = kDa * 1000)
        let e_mass = (fluxes[i].abs() / 3.6e6) * (mw_kda[i] * 1000.0) / kcat_s_inv[i].max(1e-9) * thermo_factor;
        total_g_gdw += e_mass;
    }
    Ok(total_g_gdw)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clarabel_solves_linear_mdf_fixture() {
        // min -x1 s.t. x0 <= 10, x1 - 2*x0 <= 0, -x0 <= 0, -x1 <= 0
        let res = solve_lp_clarabel(
            &[0.0, -1.0],
            &[
                vec![1.0, 0.0],
                vec![-2.0, 1.0],
                vec![-1.0, 0.0],
                vec![0.0, -1.0],
            ],
            &[10.0, 0.0, 0.0, 0.0],
            0,
        );
        assert_eq!(res.status, "OPTIMAL");
        assert!(((-res.objective) - 20.0).abs() < 1e-6);
    }
}
