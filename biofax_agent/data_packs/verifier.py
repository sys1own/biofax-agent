"""BLAKE3 verification of local data packs against DATA_PACKS.lock (tag 0x24)."""

from __future__ import annotations

import json
from pathlib import Path

from biofax_agent.schemas.errors import SealingError
from biofax_agent.schemas.problem_map import DataPacksLock
from biofax_agent.storage.sealing import SealTag, seal_bytes


def verify_data_packs_lock(packs_dir: str | Path) -> DataPacksLock:
    """Verify every file listed in DATA_PACKS.lock against its BLAKE3 digest."""
    root = Path(packs_dir)
    lock_path = root / "DATA_PACKS.lock"
    if not lock_path.exists():
        raise SealingError(f"DATA_PACKS.lock missing at {lock_path}")

    lock = DataPacksLock.model_validate(json.loads(lock_path.read_text(encoding="utf-8")))
    agg_parts: list[str] = []
    for entry in sorted(lock.packs, key=lambda e: e.pack_id):
        fpath = root / entry.rel_path
        if not fpath.exists():
            raise SealingError(f"Missing sealed data pack file: {entry.rel_path}")
        actual = seal_bytes(SealTag.DATA_PACK_LOCK, fpath.read_bytes())
        if actual != entry.blake3:
            raise SealingError(
                f"BLAKE3 mismatch for pack {entry.pack_id}: expected {entry.blake3}, got {actual}"
            )
        agg_parts.append(f"{entry.pack_id}:{actual}")

    actual_agg = seal_bytes(SealTag.DATA_PACK_LOCK, "\n".join(agg_parts).encode("utf-8"))
    if actual_agg != lock.aggregate_blake3:
        raise SealingError("Aggregate DATA_PACKS.lock BLAKE3 digest mismatch")
    return lock
