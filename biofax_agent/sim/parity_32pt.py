"""32-point deterministic differential parity checker between Python oracle and runtime."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from biofax_agent.storage.sealing import SealTag, seal_jcs


@dataclass(frozen=True)
class ParityReport:
    archetype: str
    n_points: int
    max_abs_err: float
    passed: bool
    seal_hex: str


def _splitmix64(seed: int) -> int:
    z = (seed + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return z ^ (z >> 31)


def run_32pt_parity_check(
    archetype: str,
    oracle_fn: Callable[[float], float],
    runtime_fn: Callable[[float], float],
    lo: float = 0.0,
    hi: float = 1.0,
    tol: float = 1e-6,
    seed: int = 42,
) -> ParityReport:
    """Evaluate 32 deterministic SplitMix64 points and assert |oracle - runtime| <= tol."""
    max_err = 0.0
    state = seed
    for _ in range(32):
        state = _splitmix64(state)
        u = (state >> 11) * (1.0 / (1 << 53))
        x = lo + u * (hi - lo)
        err = abs(oracle_fn(x) - runtime_fn(x))
        if err > max_err:
            max_err = err
    passed = max_err <= tol
    seal = seal_jcs(
        SealTag.PARITY_REPORT,
        {"archetype": archetype, "n_points": 32, "max_abs_err": round(max_err, 12), "passed": passed},
    )
    return ParityReport(archetype=archetype, n_points=32, max_abs_err=max_err, passed=passed, seal_hex=seal)
