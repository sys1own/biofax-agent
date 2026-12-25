"""Independent offline audit of a run workspace (shared by `biofax audit` and the web audit endpoint)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from biofax_agent.data_packs.verifier import verify_data_packs_lock
from biofax_agent.docs_writer.pathway_dossier import verify_pathway_dossier
from biofax_agent.schemas.bioir import BioIR
from biofax_agent.schemas.errors import SealingError
from biofax_agent.storage.manifest import RunManifest
from biofax_agent.storage.sealing import SealTag, seal_jcs
from biofax_agent.storage.state_db import StateDB

BIOIR_FILE = "model/bioir.json"


def audit_workspace(workspace: str | Path, packs_dir: str | Path | None = None) -> dict[str, Any]:
    """Verify billing hash chain, BLAKE3 0x16 dossier, manifest seal, BioIR seal, INIT_LOCK and data packs.

    Fully offline. `ok` is True only if every check passes; any missing sealed artifact is a failure.
    """
    pdir = Path(workspace)
    db_p, dos_p, man_p = pdir / "state.db", pdir / "PATHWAY_DOSSIER.md", pdir / "run_manifest.json"
    if not (db_p.exists() and dos_p.exists() and man_p.exists()):
        return {"ok": False, "exit_code": 6, "detail": "Missing sealed artifacts (state.db, PATHWAY_DOSSIER.md, run_manifest.json)"}

    checks: dict[str, Any] = {}
    detail: list[str] = []
    man_raw = json.loads(man_p.read_text(encoding="utf-8"))

    with StateDB(db_p) as db:
        ok_chain, chain_msg = db.verify_billing_chain()
        checks["billing_chain_ok"] = ok_chain
        if not ok_chain:
            detail.append(f"billing chain: {chain_msg}")
        lock_rec = db.get_metadata("init_lock")
        if lock_rec is None:
            checks["init_lock_ok"] = False
            detail.append("INIT_LOCK metadata missing from state.db")
        else:
            value, stored_seal = lock_rec
            recomputed = seal_jcs(SealTag.INIT_LOCK, value)
            checks["init_lock_ok"] = recomputed == man_raw.get("init_lock_seal") == stored_seal
            if not checks["init_lock_ok"]:
                detail.append("INIT_LOCK seal mismatch between state.db and run_manifest.json")

    ok_dos, dos_res = verify_pathway_dossier(dos_p)
    checks["dossier_seal_ok"] = ok_dos
    if not ok_dos:
        detail.append(f"dossier: {dos_res}")
    checks["manifest_match"] = ok_dos and man_raw.get("dossier_seal") == dos_res
    if not checks["manifest_match"]:
        detail.append("run_manifest.json dossier_seal mismatch")

    try:
        manifest = RunManifest.model_validate({k: v for k, v in man_raw.items() if k != "manifest_seal"})
        checks["manifest_seal_ok"] = manifest.compute_seal() == man_raw.get("manifest_seal")
    except ValueError:
        checks["manifest_seal_ok"] = False
    if not checks["manifest_seal_ok"]:
        detail.append("run_manifest.json manifest_seal invalid")

    if man_raw.get("bioir_seal"):
        bioir_p = pdir / BIOIR_FILE
        try:
            bioir = BioIR.model_validate(json.loads(bioir_p.read_text(encoding="utf-8")))
            recomputed = seal_jcs(SealTag.BIOIR, bioir.model_dump(mode="json", exclude={"bioir_seal"}))
            checks["bioir_seal_ok"] = recomputed == man_raw["bioir_seal"] == bioir.bioir_seal
        except (OSError, ValueError):
            checks["bioir_seal_ok"] = False
        if not checks["bioir_seal_ok"]:
            detail.append("BioIR seal mismatch or model/bioir.json missing")

    if packs_dir is not None:
        try:
            lock = verify_data_packs_lock(packs_dir)
            checks["data_packs_ok"] = lock.aggregate_blake3 == man_raw.get("data_packs_lock_seal")
        except (SealingError, OSError, ValueError):
            checks["data_packs_ok"] = False
        if not checks["data_packs_ok"]:
            detail.append("DATA_PACKS.lock does not match the manifest or fails BLAKE3 verification")

    ok = all(bool(v) for v in checks.values())
    return {
        "ok": ok,
        "exit_code": 0 if ok else 6,
        **checks,
        "dossier_seal": dos_res if ok_dos else None,
        "verdict": man_raw.get("verdict"),
        "detail": "ok" if ok else "; ".join(detail),
    }
