"""Typed domain exceptions for Biofax-Agent."""


class BiofaxError(Exception):
    """Base error for Biofax-Agent."""


class SealingError(BiofaxError):
    """Raised when BLAKE3 sealing or hash-chain verification fails."""


class FrozenCoreTamperError(SealingError):
    """Raised when FROZEN_CORE.lock Merkle digest does not match disk."""


class IsolationViolationError(BiofaxError):
    """Raised when import DAG or domain isolation invariants are violated."""


class SandboxTimeoutError(BiofaxError):
    """Raised when an isolated worker exceeds CPU/wall-clock limits."""


class PreflightRefusalError(BiofaxError):
    """Raised when domain-scope preflight rejects an unsuitable or impossible request."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


class Pass3BioError(BiofaxError):
    """Raised when deterministic Pass 3 BioIR validation fails."""

    def __init__(self, kind: str, detail: str, witness: dict | None = None) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.witness = witness or {}
