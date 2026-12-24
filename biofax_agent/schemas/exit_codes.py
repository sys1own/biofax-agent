"""Canonical CLI and verification exit codes for Biofax-Agent."""

from enum import IntEnum


class BiofaxExitCode(IntEnum):
    """Deterministic exit codes matching Biofax-Agent specification."""

    CERTIFIED_OK = 0              # Feasible / Frontier exhausted / Audit clean
    RUNTIME_OR_BUDGET_ERROR = 1   # Unrecoverable error, budget exhausted, or inconclusive
    VERIFIED_FALSIFICATION = 2    # Certified infeasibility / falsification with RefutationCertificate
    PREFLIGHT_REFUSED = 3         # REFUSED_UNSUITABLE or REFUSED_IMPOSSIBLE
    AUDIT_TAMPER_DETECTED = 6     # BLAKE3 hash-chain / dossier / receipt tamper detected
