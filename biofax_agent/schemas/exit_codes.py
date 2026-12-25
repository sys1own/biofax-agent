"""Canonical CLI and verification exit codes for Biofax-Agent."""

from enum import IntEnum


class BiofaxExitCode(IntEnum):
    """Deterministic exit codes matching Biofax-Agent specification."""

    CERTIFIED_OK = 0              # Feasible / Frontier exhausted / Audit clean
    RUNTIME_OR_BUDGET_ERROR = 1   # Unrecoverable error, budget exhausted, inconclusive, or nothing to audit / verify
    VERIFIED_FALSIFICATION = 2    # Certified infeasibility / falsification with RefutationCertificate
    PREFLIGHT_REFUSED = 3         # REFUSED_UNSUITABLE or REFUSED_IMPOSSIBLE
    AUDIT_TAMPER_DETECTED = 6     # BLAKE3 mismatch, or a sealed member removed from an existing run (never "workspace absent")
