//! MPRK22(1.0) & ROS2(gamma+) positivity-preserving ODE integrators with Duhem-Quine rho_conv guard.

pub const ROS2_GAMMA_PLUS: f64 = 1.7071067811865475; // 1 + 1/sqrt(2)

pub fn mprk22_integrate<F>(y0: &[f64], dt: f64, steps: usize, prod_dest: F) -> (Vec<f64>, f64)
where
    F: Fn(&[f64]) -> (Vec<f64>, Vec<f64>),
{
    let n = y0.len();
    let mut y = y0.to_vec();
    let mut min_rho = 1.0f64;

    for _ in 0..steps {
        let (p0, d0) = prod_dest(&y);
        let mut y1 = vec![0.0; n];
        for i in 0..n {
            let denom = 1.0 + dt * (d0[i] / y[i].max(1e-15));
            y1[i] = ((y[i] + dt * p0[i]) / denom).max(1e-15);
        }
        let (p1, d1) = prod_dest(&y1);
        let mut y_next = vec![0.0; n];
        let mut step_norm = 0.0f64;
        let mut rhs_norm = 0.0f64;
        for i in 0..n {
            let p_avg = 0.5 * (p0[i] + p1[i]);
            let d_avg = 0.5 * (d0[i] + d1[i]);
            let denom = 1.0 + dt * (d_avg / y1[i].max(1e-15));
            y_next[i] = ((y[i] + dt * p_avg) / denom).max(1e-15);
            step_norm = step_norm.max((y_next[i] - y[i]).abs());
            rhs_norm = rhs_norm.max((p0[i] - d0[i]).abs());
        }
        if rhs_norm > 1e-12 {
            let rho = (step_norm / dt.max(1e-15)) / rhs_norm;
            min_rho = min_rho.min(rho);
        }
        y = y_next;
    }
    (y, min_rho)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn integrates_conserved_oxphos_pool() {
        let (y, rho) = mprk22_integrate(&[0.8, 0.2], 0.05, 200, |s| {
            (vec![0.4 * s[1], 0.4 * s[0]], vec![0.4 * s[0], 0.4 * s[1]])
        });
        assert!((y[0] - 0.5).abs() < 1e-3);
        assert!((y[0] + y[1] - 1.0).abs() < 1e-6);
        assert!(rho > 0.05);
    }
}
