"""Test-only helpers for the verified simulator archive: re-target a certified workspace to extra archetypes and re-seal it.

The scripted pipeline always certifies `EXACT_RATIONAL_CONSERVATION` + `CONIC_LP_FLUX`; to exercise the `ODE_PDE` /
`CONVEX_ECM_ALLOCATION` emitters we rewrite the sealed BioIR (new archetypes, enzyme kcat / molecular weights, proteome budget)
and recompute every seal the offline audit checks (BioIR 0x01 seal, run manifest seal), so the workspace stays audit-clean.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.storage.manifest import RunManifest
from biofax_agent.storage.sealing import SealTag, seal_jcs


def retarget_workspace(pdir: Path, archetypes: list[str], *, ecm: bool = False) -> str:
    """Rewrite `model/bioir.json` with `archetypes` (and ECM data) and re-seal; returns the new BioIR seal."""
    bp = pdir / "model" / "bioir.json"
    data: dict[str, Any] = json.loads(bp.read_text(encoding="utf-8"))
    data["body"]["target_archetypes"] = list(archetypes)
    if ecm:
        for r in data["symbol_table"]["reactions"]:
            if r["is_exchange"]:
                continue
            r["kcat_fwd_s_inv"] = [120.0, 120.0]
            r["kcat_tier"] = "TIER_A_EXP"
            r["enzyme_mw_kda"] = 45.0
            if r.get("dg0_prime_kj_mol") is not None:
                r["dg0_prime_kj_mol"] = float(r["dg0_prime_kj_mol"]) - 40.0  # strong driving force at the reference profile
        data["symbol_table"]["proteome_budget_g_gdw"] = 0.25
        data["symbol_table"]["osmotic_ceiling_M"] = 0.6
    data["bioir_seal"] = None
    bioir = BioIR.model_validate(data)
    seal = seal_jcs(SealTag.BIOIR, bioir.model_dump(mode="json", exclude={"bioir_seal"}))
    out = bioir.model_dump(mode="json")
    out["bioir_seal"] = seal
    bp.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    mp = pdir / "run_manifest.json"
    man = json.loads(mp.read_text(encoding="utf-8"))
    man.pop("manifest_seal", None)
    man["bioir_seal"] = seal
    rs = dict(man.get("receipt_seals") or {})
    if "bioir (0x01)" in rs:
        rs["bioir (0x01)"] = seal
    man["receipt_seals"] = rs
    RunManifest.model_validate(man).write_json(mp)
    return seal


def flip_one_byte(path: Path, offset: int | None = None) -> None:
    """Corrupt exactly one byte of `path` (tamper simulation)."""
    raw = bytearray(path.read_bytes())
    i = len(raw) // 2 if offset is None else offset
    raw[i] ^= 0x01
    path.write_bytes(bytes(raw))
