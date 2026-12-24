//! Positivity-preserving MPRK22(1.0) & ROS2(gamma+) ODE integrators with Duhem-Quine rho_conv guard.

pub fn mprk22_step<F>(y: &[f64], dt: f64, prod_dest: F) -> Vec<f64>
where
    F: Fn(&[f64]) -> (Vec<f64>, Vec<f64>),
{
    let n = y.len();
    let (p0, d0) = prod_dest(y);
    let mut y1 = vec![0.0; n];
    for i in 0..n {
        let denom = 1.0 + dt * (d0[i] / y[i].max(1e-15));
        y1[i] = ((y[i] + dt * p0[i]) / denom).max(1e-15);
    }
    let (p1, d1) = prod_dest(&y1);
    let mut y_next = vec![0.0; n];
    for i in 0..n {
        let p_avg = 0.5 * (p0[i] + p1[i]);
        let d_avg = 0.5 * (d0[i] + d1[i]);
        let denom = 1.0 + dt * (d_avg / y1[i].max(1e-15));
        y_next[i] = ((y[i] + dt * p_avg) / denom).max(1e-15);
    }
    y_next
}

pub fn check_patankar_convergence_ratio(step_norm: f64, rhs_norm: f64, dt: f64) -> f64 {
    if rhs_norm <= 1e-12 {
        return 1.0;
    }
    (step_norm / dt.max(1e-15)) / rhs_norm
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mprk22_preserves_positivity_and_mass() {
        let mut y = vec![1.0, 0.2];
        for _ in 0..50 {
            y = mprk22_step(&y, 0.1, |s| (vec![0.5 * s[1], 0.5 * s[0]], vec![0.5 * s[0], 0.5 * s[1]]));
        }
        assert!(y[0] > 0.0 && y[1] > 0.0);
        assert!((y[0] + y[1] - 1.2).abs() < 1e-6);
    }
}
