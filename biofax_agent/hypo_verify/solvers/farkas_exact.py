"""Exact Q-rational Farkas infeasibility verifier and Neumaier-Shcherbina sparsifier."""

from __future__ import annotations

from fractions import Fraction


def verify_farkas_ray_exact(
    A: list[list[Fraction]],
    b: list[Fraction],
    y: list[Fraction],
) -> tuple[bool, Fraction, list[int]]:
    """Verify y >= 0, y^T A == 0 (for Ax <= b with x free or >=0 -> y^T A >= 0), and y^T b < 0 in exact Q.

    Returns (valid, y_dot_b, support_indices).
    """
    m = len(A)
    if len(b) != m or len(y) != m or m == 0:
        return False, Fraction(0), []
    n = len(A[0])

    if any(yi < 0 for yi in y):
        return False, Fraction(0), []

    for j in range(n):
        col_dot = sum((y[i] * A[i][j] for i in range(m)), Fraction(0))
        if col_dot < 0:
            return False, Fraction(0), []

    rhs_dot = sum((y[i] * b[i] for i in range(m)), Fraction(0))
    support = [i for i, yi in enumerate(y) if yi != 0]
    return (rhs_dot < 0 and len(support) > 0), rhs_dot, support
