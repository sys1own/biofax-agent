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

    def prefilter_rung0(self, candidate_signature: str) -> tuple[bool, str]:
        """Sub-millisecond Rung-0 negative-constraint pre-filter."""
        if candidate_signature in self._banned_signatures:
            return False, f"Rejected at Rung-0: matches previously refuted signature {candidate_signature}"
        return True, "ok"

    def list_all(self) -> list[dict[str, Any]]:
        return self.db.list_refutations()
