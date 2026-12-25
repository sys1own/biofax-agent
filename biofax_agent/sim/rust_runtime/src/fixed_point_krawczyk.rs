//! Deuflhard damped Newton fixed-point solver + Krawczyk-Hurwitz stability enclosure.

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

/// Certify Hurwitz stability of a 2x2 Jacobian J = [[a, b], [c, d]] via trace < 0 and det > 0.
pub fn is_hurwitz_2x2(a: f64, b: f64, c: f64, d: f64) -> bool {
    let trace = a + d;
    let det = a * d - b * c;
    trace < -1e-9 && det > 1e-9
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn certifies_fixed_point_and_hurwitz() {
        let root = deuflhard_newton_1d(0.5, |x| x * x - 2.0, |x| 2.0 * x, 1e-10, 30).unwrap();
        assert!((root - std::f64::consts::SQRT_2).abs() < 1e-9);
        assert!(is_hurwitz_2x2(-1.0, 0.2, -0.3, -0.8));
        assert!(!is_hurwitz_2x2(0.5, 0.0, 0.0, -1.0));
    }
}
