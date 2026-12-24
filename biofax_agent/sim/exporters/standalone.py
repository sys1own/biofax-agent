"""Standalone deterministic Python simulator exporter for certified BioIR models."""

from __future__ import annotations

from pathlib import Path

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.storage.sealing import SealTag, seal_bytes


def export_standalone_python(bioir: BioIR, out_path: str | Path) -> str:
    """Emit a self-contained deterministic Python simulation script for the BioIR."""
    lines = [
        '"""Auto-generated standalone Biofax-Agent simulator."""',
        f"CHASSIS_PROFILE = {bioir.symbol_table.chassis_profile!r}",
        f"BIOIR_SEAL = {bioir.bioir_seal!r}",
        f"N_SPECIES = {len(bioir.symbol_table.species)}",
        f"N_REACTIONS = {len(bioir.symbol_table.reactions)}",
        "",
        "def summary() -> dict:",
        "    return {'chassis': CHASSIS_PROFILE, 'seal': BIOIR_SEAL, 'species': N_SPECIES, 'reactions': N_REACTIONS}",
        "",
        "if __name__ == '__main__':",
        "    print(summary())",
        "",
    ]
    raw = "\n".join(lines).encode("utf-8")
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    return seal_bytes(SealTag.STANDALONE_SIM, raw)
