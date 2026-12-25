"""Sealed run manifest tracking INIT_LOCK, data-pack digest, and artifact seals."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from biofax_agent.storage.sealing import SealTag, seal_jcs

HYBRID_KEYS = ("hybrid_domain", "hybrid_coupling_mode", "hybrid_contract_seal", "hybrid_ir_seal", "hybrid_parity_seal")


class RunManifest(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    chassis_profile: str
    init_lock_seal: str
    data_packs_lock_seal: str
    bioir_seal: str | None = None
    dossier_seal: str | None = None
    receipt_seals: dict[str, str] = Field(default_factory=dict)
    results_seal: str | None = None  # BLAKE3 (0x04) over the exact bytes of run_results.json
    billing_rows: int | None = None  # number of hash-chain rows covered by `billing_head_hash`
    billing_head_hash: str | None = None  # entry_hash of the last billing row when the run was sealed
    verdict: str = "IN_PROGRESS"
    # Optional hybrid coupled-modeling seals: None (and absent from the canonical JSON) unless `hybrid_mode` was on, so a
    # non-hybrid manifest is byte-identical to one written before the hybrid mode existed.
    hybrid_domain: str | None = None
    hybrid_coupling_mode: str | None = None
    hybrid_contract_seal: str | None = None
    hybrid_ir_seal: str | None = None
    hybrid_parity_seal: str | None = None

    def to_canonical_dict(self) -> dict[str, object]:
        data = self.model_dump(mode="json")
        for key in HYBRID_KEYS:
            if data.get(key) is None:
                data.pop(key, None)
        return data

    def compute_seal(self) -> str:
        return seal_jcs(SealTag.RUN_MANIFEST, self.to_canonical_dict())

    def write_json(self, path: str | Path) -> str:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        seal = self.compute_seal()
        data = self.to_canonical_dict()
        data["manifest_seal"] = seal
        p.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return seal
