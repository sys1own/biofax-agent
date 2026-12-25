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


class LiveRunBlockedError(BiofaxError):
    """Raised when a live run cannot start (provider, key, pricing, packs or native runtime unusable).

    Carries a stable machine `code` and an actionable `hint`; never degrades to placeholder output.
    """

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.hint = hint


class RunConflictError(BiofaxError):
    """Raised when a run is already active for the project."""


class ExportUnsupportedError(BiofaxError):
    """Raised when an export target has no real implementation (fail-closed, never a stub)."""


class AuditFailedError(RuntimeError):
    """A workspace failed its offline audit (tamper or missing sealed artifact); exports are refused (HTTP 409)."""

    def __init__(self, detail: str, kind: str = "tamper") -> None:
        super().__init__(detail)
        self.detail = detail
        self.kind = kind


class AssumptionsMismatchError(RuntimeError):
    """The supplied assumptions_digest does not match the server-held ledger digest (HTTP 409)."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class ArchiveAdmissionError(BiofaxError):
    """A project is not admissible to the verified simulator archive (HTTP 422): not certified, tampered or incomplete."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class SimArchetypeUnsupportedError(BiofaxError):
    """The active archetypes cannot be emitted for the requested target; fail-closed, never an approximation (HTTP 422)."""

    code = "SIM_ARCHETYPE_UNSUPPORTED"

    def __init__(self, detail: str, target: str = "", archetypes: tuple[str, ...] = ()) -> None:
        super().__init__(f"{self.code}: {detail}")
        self.detail = detail
        self.target = target
        self.archetypes = archetypes


class SimBuildTimeoutError(BiofaxError):
    """A simulator build or parity subprocess exceeded its wall-clock budget and its process group was killed (HTTP 504)."""

    code = "SIM_BUILD_TIMEOUT"

    def __init__(self, detail: str, timeout_s: float = 0.0) -> None:
        super().__init__(f"{self.code}: {detail}")
        self.detail = detail
        self.timeout_s = timeout_s


class ExportLeakDetectedError(BiofaxError):
    """An archive member contains a host path, credential pattern or symlink; the tainted archive is deleted (HTTP 409)."""

    code = "EXPORT_LEAK_DETECTED"

    def __init__(self, detail: str) -> None:
        super().__init__(f"{self.code}: {detail}")
        self.detail = detail


class HybridUnitMismatchError(BiofaxError):
    """A hybrid port bridge or process equation is not dimensionally closed in exact rational Q^7 (fail closed, HTTP 422)."""

    code = "E_HYBRID_UNIT_MISMATCH"

    def __init__(self, detail: str, bridge_id: str = "") -> None:
        super().__init__(f"{self.code}: {detail}")
        self.detail = detail
        self.bridge_id = bridge_id


class HybridScaleMismatchError(HybridUnitMismatchError):
    """A port bridge closes in Q^7 *dimension* but its numerical scale (exact rational) is wrong, e.g. x3600 instead of /3600."""

    code = "E_HYBRID_SCALE_MISMATCH"


class HybridConstantOverrideError(HybridUnitMismatchError, ValueError):
    """An exact SI-2019 constant (N_A, e, k_B, h and the exact F = N_A e, R = N_A k_B) may not be overridden or redefined."""

    code = "E_HYBRID_CONSTANT_OVERRIDE"


class HybridPortCollisionError(HybridUnitMismatchError, ValueError):
    """An engineering equation or variable targets the name of a metabolic source port (it would overwrite the certified LP flux)."""

    code = "E_HYBRID_PORT_COLLISION"


class HybridSolverError(BiofaxError):
    """The coupled process-engineering solve failed closed (singular / ill-conditioned / non-finite / diverged)."""

    code = "E_HYBRID_SOLVER_FAILED"

    def __init__(self, detail: str, failure: str = "") -> None:
        super().__init__(f"{self.code}: {detail}")
        self.detail = detail
        self.failure = failure
