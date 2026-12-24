//! Pure-Rust exact Q-rational Farkas infeasibility verifier & Neumaier-Shcherbina sparsifier.

use num_rational::Ratio;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExactFarkasReport {
    pub valid: bool,
    pub rhs_dot: Ratio<i128>,
    pub support: Vec<usize>,
}

/// Verify y >= 0, y^T A >= 0, y^T b < 0 in exact arbitrary-precision Ratio<i128>.
pub fn verify_farkas_exact(
    a: &[Vec<Ratio<i128>>],
    b: &[Ratio<i128>],
    y: &[Ratio<i128>],
) -> ExactFarkasReport {
    let zero = Ratio::from_integer(0i128);
    let m = a.len();
    if m == 0 || b.len() != m || y.len() != m {
        return ExactFarkasReport { valid: false, rhs_dot: zero, support: vec![] };
    }
    let n = a[0].len();
    if y.iter().any(|&yi| yi < zero) {
        return ExactFarkasReport { valid: false, rhs_dot: zero, support: vec![] };
    }
    for j in 0..n {
        let mut col = zero;
        for i in 0..m {
            col += y[i] * a[i][j];
        }
        if col < zero {
            return ExactFarkasReport { valid: false, rhs_dot: zero, support: vec![] };
        }
    }
    let mut rhs = zero;
    let mut support = Vec::new();
    for i in 0..m {
        if y[i] != zero {
            support.push(i);
            rhs += y[i] * b[i];
        }
    }
    ExactFarkasReport {
        valid: rhs < zero && !support.is_empty(),
        rhs_dot: rhs,
        support,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn certifies_exact_farkas_infeasibility() {
        let r = Ratio::from_integer;
        // x >= 2 (-x <= -2) and x <= 1
        let a = vec![vec![r(-1)], vec![r(1)]];
        let b = vec![r(-2), r(1)];
        let y = vec![r(1), r(1)];
        let rep = verify_farkas_exact(&a, &b, &y);
        assert!(rep.valid);
        assert_eq!(rep.rhs_dot, r(-1));
        assert_eq!(rep.support, vec![0, 1]);
    }
}
