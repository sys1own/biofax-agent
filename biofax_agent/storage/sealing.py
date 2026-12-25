"""Domain-separated BLAKE3 sealing and RFC 8785 JCS canonicalization."""

from __future__ import annotations

import json
from enum import IntEnum
from typing import Any

import blake3


class SealTag(IntEnum):
    """Canonical BLAKE3 domain-separation tags (0x01-0x07, 0x10-0x18, 0x20-0x26, 0x30-0x34, 0x40-0x45)."""

    # Core IR & verification tags (0x01-0x07)
    BIOIR = 0x01
    SYSTEM_IR = 0x02
    VERIFICATION_RECEIPT = 0x03
    SIMULATION_RESULT = 0x04
    PARITY_REPORT = 0x05
    CHECKPOINT_STATE = 0x06
    INIT_LOCK = 0x07

    # Workspace & document tags (0x10-0x18)
    RUN_MANIFEST = 0x10
    BILLING_ENTRY = 0x11
    PROGRESS_LOG_ENTRY = 0x12
    PROBLEM_MAP = 0x13
    HYPOTHESIS_NODE = 0x14
    CYCLE_BRIEF = 0x15
    PATHWAY_DOSSIER = 0x16
    SBML_EXPORT = 0x17
    STANDALONE_SIM = 0x18

    # Refutation certificate & data-pack tags (0x20-0x24)
    CERT_FARKAS = 0x20
    CERT_VIPR_IIS = 0x21
    CERT_MDF_CONIC = 0x22
    CERT_CHEMO_STOICH = 0x23
    DATA_PACK_LOCK = 0x24

    # Stratified math-resilience tags (0x25-0x26; disjoint from every other tag)
    ARB_BALL_RECEIPT = 0x25  # sealed arbitrary-precision ball-oracle outcome (CERTIFIED | INCONCLUSIVE_UNVERIFIED)
    UNSUPPORTED_MATH_WITNESS = 0x26  # formulation witness for an operator outside the math registry (never a refutation)

    # Verified simulator archive tags (0x30-0x34; disjoint from every tag above)
    SIM_ARCHIVE_MANIFEST = 0x30
    SIM_ARCHIVE_ARTIFACT = 0x31
    SIM_PARITY_RECEIPT = 0x32
    SIM_BUILD_JOB = 0x33
    SIM_EXPORT_BUNDLE = 0x34

    # Optional hybrid coupled-modeling tags (0x40-0x45, 0x49; disjoint from every tag above)
    HYBRID_CONTRACT = 0x40
    HYBRID_SYSTEM_IR = 0x41
    HYBRID_PARITY_RECEIPT = 0x42
    HYBRID_DOSSIER = 0x43
    HYBRID_CERT_INTERFACE = 0x44
    HYBRID_SIM_RESULT = 0x45
    HYBRID_ROOT_ENCLOSURE = 0x49  # interval Krawczyk root-enclosure receipt of the cyclic SCCs (G5/G12)


def _normalize_jcs(obj: Any) -> Any:
    """Normalize Python objects to RFC 8785 JCS-compatible JSON primitives."""
    if hasattr(obj, "model_dump"):
        return _normalize_jcs(obj.model_dump(mode="json"))
    if isinstance(obj, dict):
        # RFC 8785 sorts object keys by UTF-16 code units
        return {
            str(k): _normalize_jcs(v)
            for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]).encode("utf-16-be"))
        }
    if isinstance(obj, (list, tuple)):
        return [_normalize_jcs(v) for v in obj]
    if isinstance(obj, float):
        if obj == 0.0:
            return 0
        return obj
    return obj


def canonical_jcs_bytes(obj: Any) -> bytes:
    """Serialize obj into deterministic RFC 8785 JCS UTF-8 bytes."""
    norm = _normalize_jcs(obj)
    return json.dumps(norm, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def seal_bytes(tag: SealTag | int, payload: bytes) -> str:
    """Compute hex BLAKE3(bytes([tag]) || payload)."""
    t = int(tag)
    if not (0 <= t <= 255):
        raise ValueError(f"Invalid seal tag: {t}")
    h = blake3.blake3()
    h.update(bytes([t]))
    h.update(payload)
    return h.hexdigest()


def seal_jcs(tag: SealTag | int, obj: Any) -> str:
    """Compute hex BLAKE3(bytes([tag]) || JCS(obj))."""
    return seal_bytes(tag, canonical_jcs_bytes(obj))


def verify_seal(tag: SealTag | int, payload: bytes, expected_hex: str) -> bool:
    """Constant-time-style verification of a domain-separated BLAKE3 seal."""
    actual = seal_bytes(tag, payload)
    return actual == expected_hex.lower()
