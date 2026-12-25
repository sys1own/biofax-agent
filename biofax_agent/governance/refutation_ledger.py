"""NEGATIVE_CONSTRAINT_ONLY Refutation Ledger and sub-ms Rung-0 Pre-Filter."""

from __future__ import annotations

from typing import Any

from biofax_agent.schemas.certificates import RefutationCertificate
from biofax_agent.storage.sealing import SealTag
from biofax_agent.storage.state_db import StateDB

_CERT_TAG: dict[str, SealTag] = {
    "FarkasCertificate": SealTag.CERT_FARKAS,
    "MilpIisCertificate": SealTag.CERT_VIPR_IIS,
    "MdfBottleneckShadowCertificate": SealTag.CERT_MDF_CONIC,
    "Z3MusCertificate": SealTag.CERT_CHEMO_STOICH,
    "AtomMapFailureWitness": SealTag.CERT_CHEMO_STOICH,
    "StoichiometricImbalanceWitness": SealTag.CERT_CHEMO_STOICH,
}


class RefutationLedger:
    """Persists sealed RefutationCertificates strictly as NEGATIVE_CONSTRAINT_ONLY."""

    def __init__(self, db: StateDB) -> None:
        self.db = db
        self._banned_signatures: set[str] = set()

    def record(
        self,
        cert_id: str,
        cert: RefutationCertificate,
        category: str = "REFUTED_REGION",
        signature: str | None = None,
    ) -> str:
        if getattr(cert, "cert_type", None) == "UNSUPPORTED_MATH_WITNESS":
            # A formulation defect says nothing about the design space: banning a region on it would poison later cycles.
            raise ValueError("FORMULATION_WITNESS_NOT_REFUTATION: an UnsupportedMathWitness is routed to reformulation, never recorded")
        tag = _CERT_TAG[cert.cert_type]
        seal = self.db.record_refutation(
            cert_id=cert_id,
            cert_type=cert.cert_type,
            category=category,
            payload=cert.model_dump(mode="json"),
            tag=tag,
        )
        if signature:
            self._banned_signatures.add(signature)
        return seal

    def inherit(self, rows: list[dict[str, Any]], parent_project_id: str) -> int:
        """Copy a parent project's sealed refutations as NEGATIVE_CONSTRAINT_ONLY knowledge (ids are namespaced, never overwritten)."""
        n = 0
        for r in rows:
            tag = _CERT_TAG.get(str(r.get("cert_type")))
            if tag is None:
                continue
            self.db.record_refutation(
                cert_id=f"inherited:{parent_project_id}:{r['cert_id']}",
                cert_type=r["cert_type"], category=r.get("category", "REFUTED_REGION"), payload=r["payload"], tag=tag,
            )
            n += 1
        return n

    def ban_signatures(self, signatures: Any) -> None:
        """Re-arm the Rung-0 pre-filter from a restored checkpoint."""
        self._banned_signatures.update(signatures)

    def prefilter_rung0(self, candidate_signature: str) -> tuple[bool, str]:
        """Sub-millisecond Rung-0 negative-constraint pre-filter."""
        if candidate_signature in self._banned_signatures:
            return False, f"Rejected at Rung-0: matches previously refuted signature {candidate_signature}"
        return True, "ok"

    def list_all(self) -> list[dict[str, Any]]:
        return self.db.list_refutations()
