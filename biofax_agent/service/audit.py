"""Independent offline audit of a run workspace (shared by `biofax audit` and the web audit endpoint)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from biofax_agent.data_packs.verifier import verify_data_packs_lock
from biofax_agent.docs_writer.hybrid_docs import HYBRID_DOSSIER_RECEIPT, hybrid_dossier_seal
from biofax_agent.docs_writer.pathway_dossier import verify_pathway_dossier
from biofax_agent.schemas.bioir import BioIR
from biofax_agent.schemas.errors import ArchiveAdmissionError, SealingError
from biofax_agent.schemas.hybrid import (
    HybridCouplingContract,
    HybridInfeasibilityCertificate,
    HybridParityReceipt,
    HybridRootEnclosureReceipt,
    HybridSystemIR,
)
from biofax_agent.service.archive_integrity import archive_dir, archive_has_content, verify_archive_dir
from biofax_agent.storage.hash_chain import HashChain, HashChainEntry
from biofax_agent.storage.manifest import RunManifest
from biofax_agent.storage.sealing import SealTag, seal_bytes, seal_jcs
from biofax_agent.storage.state_db import StateDB

BIOIR_FILE = "model/bioir.json"
RESULTS_FILE = "run_results.json"
LEDGER_SNAPSHOT_FILE = "ledger_snapshot.json"
LEDGER_SCHEMA = "biofax.ledger_snapshot.v1"


def ledger_snapshot(db_path: str | Path) -> dict[str, Any]:
    """Portable, verifiable copy of a workspace's billing hash chain + INIT_LOCK (shipped inside audit bundles)."""
    with StateDB(db_path) as db:
        rows = db._conn.execute("SELECT seq, prev_hash, tag, payload_jcs, entry_hash FROM billing_chain ORDER BY seq ASC").fetchall()  # noqa: SLF001
        lock = db.get_metadata("init_lock")
    return {
        "schema": LEDGER_SCHEMA,
        "billing_chain": [dict(r) for r in rows],
        "init_lock": None if lock is None else {"value": lock[0], "seal": lock[1]},
    }


def seal_results_bytes(raw: bytes) -> str:
    return seal_bytes(SealTag.SIMULATION_RESULT, raw)


def _entries(rows: list[dict[str, Any]]) -> list[HashChainEntry]:
    return [
        HashChainEntry(seq=int(r["seq"]), prev_hash=r["prev_hash"], tag=int(r["tag"]), payload_jcs=r["payload_jcs"], entry_hash=r["entry_hash"])
        for r in rows
    ]


def seal_billing_state(db_path: str | Path) -> tuple[int, str | None]:
    """(row count, head hash) of the billing chain, recorded in the manifest when a run is sealed."""
    snap = ledger_snapshot(db_path)
    rows = snap["billing_chain"]
    return len(rows), (rows[-1]["entry_hash"] if rows else None)


def _load_ledger(pdir: Path) -> tuple[list[dict[str, Any]], tuple[Any, str] | None, str] | None:
    """Billing rows + INIT_LOCK from state.db, or from a bundle's ledger_snapshot.json. None if neither exists."""
    db_p, snap_p = pdir / "state.db", pdir / LEDGER_SNAPSHOT_FILE
    if db_p.exists():
        snap = ledger_snapshot(db_p)
        src = "state.db"
    elif snap_p.exists():
        try:
            snap = json.loads(snap_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            snap = {}
        if snap.get("schema") != LEDGER_SCHEMA or not isinstance(snap.get("billing_chain"), list):
            return [], None, LEDGER_SNAPSHOT_FILE
        src = LEDGER_SNAPSHOT_FILE
    else:
        return None
    lock = snap.get("init_lock")
    return snap["billing_chain"], (None if not lock else (lock["value"], lock["seal"])), src




def audit_hybrid(pdir: Path, man_raw: dict[str, Any]) -> list[str]:
    """Hybrid-only seal checks (0x40 contract, 0x41 IR, 0x42 parity, 0x49 root enclosure, 0x44 certificate, 0x43 dossier receipt). Empty list = all good."""
    bad: list[str] = []
    try:
        contract = HybridCouplingContract.model_validate(json.loads((pdir / "model" / "hybrid_contract.json").read_text(encoding="utf-8")))
        if not (contract.compute_seal() == contract.contract_seal == man_raw.get("hybrid_contract_seal")):
            bad.append("model/hybrid_contract.json seal (0x40) does not match run_manifest.json")
        if contract.domain.value != man_raw.get("hybrid_domain") or contract.coupling_mode.value != man_raw.get("hybrid_coupling_mode"):
            bad.append("hybrid domain / coupling mode in run_manifest.json does not match the sealed contract")
    except (OSError, ValueError):
        bad.append("model/hybrid_contract.json missing or unreadable")
    if man_raw.get("hybrid_ir_seal"):
        try:
            ir = HybridSystemIR.model_validate(json.loads((pdir / "model" / "hybrid_ir.json").read_text(encoding="utf-8")))
            if not (ir.compute_seal() == ir.hybrid_ir_seal == man_raw["hybrid_ir_seal"]):
                bad.append("model/hybrid_ir.json seal (0x41) does not match run_manifest.json")
        except (OSError, ValueError):
            bad.append("model/hybrid_ir.json missing or unreadable")
    try:
        hy = json.loads((pdir / RESULTS_FILE).read_text(encoding="utf-8")).get("hybrid")
    except (OSError, ValueError):
        hy = None
    if not isinstance(hy, dict):
        return [*bad, "run_results.json has no hybrid block for a hybrid manifest"]
    try:
        if man_raw.get("hybrid_parity_seal"):
            par = HybridParityReceipt.model_validate(hy.get("parity") or {})
            if not (par.compute_seal() == par.seal_hex == man_raw["hybrid_parity_seal"] == hy.get("parity_seal")):
                bad.append("hybrid parity receipt (0x42) does not match run_manifest.json")
        if hy.get("root_enclosure_seal"):
            enc = HybridRootEnclosureReceipt.model_validate(hy.get("root_enclosure") or {})
            if not (enc.compute_seal() == enc.seal_hex == hy["root_enclosure_seal"]):
                bad.append("hybrid root-enclosure receipt (0x49) does not match its recomputed seal")
            if (man_raw.get("receipt_seals") or {}).get("hybrid_root_enclosure (0x49)") not in (None, enc.seal_hex):
                bad.append("hybrid root-enclosure receipt (0x49) does not match run_manifest.json")
        if hy.get("certificate_seal"):
            cert = HybridInfeasibilityCertificate.model_validate(hy.get("certificate") or {})
            if cert.seal() != hy["certificate_seal"]:
                bad.append("hybrid infeasibility certificate (0x44) seal mismatch")
        if (man_raw.get("receipt_seals") or {}).get(HYBRID_DOSSIER_RECEIPT) != hybrid_dossier_seal(hy):
            bad.append("hybrid dossier receipt (0x43) does not match the sealed results")
    except (ValueError, KeyError, TypeError):
        bad.append("hybrid receipts in run_results.json are malformed")
    return bad


def audit_workspace(workspace: str | Path, packs_dir: str | Path | None = None, *, check_archive: bool = True) -> dict[str, Any]:
    """Verify billing hash chain, BLAKE3 0x16 dossier, manifest seal, run_results seal, BioIR seal, INIT_LOCK, data packs and,
    whenever `sim_archive/` exists, the whole verified-simulator archive (BLAKE3 0x30-0x34, code ARCHIVE_TAMPERED/ARCHIVE_STALE).
    `check_archive=False` is used only by archive admission itself (which verifies the archive separately).

    Works on a live workspace (state.db) and on an unzipped audit bundle (ledger_snapshot.json). Fully offline. `ok` is True only
    if every check passes. `kind` is "missing" only when there is nothing sealed to verify (exit_code 1); every cryptographic mismatch and every sealed member
    removed from an existing run is "tamper" (exit_code 6).
    """
    pdir = Path(workspace)
    dos_p, man_p = pdir / "PATHWAY_DOSSIER.md", pdir / "run_manifest.json"
    ledger = _load_ledger(pdir)
    missing = [n for n, ok in (("state.db|ledger_snapshot.json", ledger is not None), ("PATHWAY_DOSSIER.md", dos_p.exists()), ("run_manifest.json", man_p.exists())) if not ok]
    if missing:
        if len(missing) == 3:  # nothing sealed exists at all (no workspace, or a run that never finished): there is nothing to verify, which is not a tamper finding
            return {"ok": False, "exit_code": 1, "kind": "missing", "detail": f"NOTHING TO AUDIT: no sealed artifacts found ({', '.join(missing)}); run the pipeline to a verdict first"}
        # some sealed artifacts exist but a member of the set is gone: a deleted seal is indistinguishable from tampering, so it is exit 6
        return {"ok": False, "exit_code": 6, "kind": "tamper", "detail": f"MISSING sealed artifact(s) of an existing run: {', '.join(missing)} (a sealed member was removed)"}

    checks: dict[str, Any] = {}
    detail: list[str] = []
    try:
        man_raw = json.loads(man_p.read_text(encoding="utf-8"))
    except ValueError:
        return {"ok": False, "exit_code": 6, "kind": "tamper", "detail": "run_manifest.json is not valid JSON"}

    assert ledger is not None
    rows, lock_rec, src = ledger
    ok_chain, chain_msg = HashChain.verify_entries(_entries(rows))
    checks["billing_chain_ok"] = ok_chain
    if not ok_chain:
        detail.append(f"billing chain ({src}): {chain_msg}")
    n_cov, head = man_raw.get("billing_rows"), man_raw.get("billing_head_hash")
    if n_cov is not None:
        covered = rows[: int(n_cov)] if len(rows) >= int(n_cov) else None
        checks["billing_head_ok"] = bool(covered is not None and (covered[-1]["entry_hash"] if covered else None) == head)
        if not checks["billing_head_ok"]:
            detail.append("billing ledger does not contain the chain prefix sealed in run_manifest.json (truncated or rewritten)")
    if lock_rec is None:
        checks["init_lock_ok"] = False
        detail.append("INIT_LOCK metadata missing from the ledger")
    else:
        value, stored_seal = lock_rec
        recomputed = seal_jcs(SealTag.INIT_LOCK, value)
        checks["init_lock_ok"] = recomputed == man_raw.get("init_lock_seal") == stored_seal
        if not checks["init_lock_ok"]:
            detail.append("INIT_LOCK seal mismatch between the ledger and run_manifest.json")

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

    if man_raw.get("results_seal"):
        rp = pdir / RESULTS_FILE
        try:
            checks["results_seal_ok"] = seal_results_bytes(rp.read_bytes()) == man_raw["results_seal"]
        except OSError:
            checks["results_seal_ok"] = False
        if not checks["results_seal_ok"]:
            detail.append("run_results.json missing or does not match the seal in run_manifest.json")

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

    if man_raw.get("hybrid_contract_seal"):  # key exists only for hybrid runs: default-off audits are unchanged
        hybrid_bad = audit_hybrid(pdir, man_raw)
        checks["hybrid_ok"] = not hybrid_bad
        detail.extend(hybrid_bad)

    if packs_dir is not None:
        try:
            lock = verify_data_packs_lock(packs_dir)
            checks["data_packs_ok"] = lock.aggregate_blake3 == man_raw.get("data_packs_lock_seal")
        except (SealingError, OSError, ValueError):
            checks["data_packs_ok"] = False
        if not checks["data_packs_ok"]:
            detail.append("DATA_PACKS.lock does not match the manifest or fails BLAKE3 verification")

    archive_code: str | None = None
    arch = archive_dir(pdir)
    if check_archive and arch.exists() and archive_has_content(arch):
        try:
            verify_archive_dir(pdir, man_raw)
            checks["sim_archive_ok"] = True
        except ArchiveAdmissionError as exc:
            checks["sim_archive_ok"] = False
            archive_code = exc.code
            detail.append(f"sim_archive: {exc.code}: {exc.detail}")

    ok = all(bool(v) for v in checks.values())
    return {
        "ok": ok,
        **({"archive_code": archive_code} if archive_code else {}),
        "exit_code": 0 if ok else 6,
        "kind": "ok" if ok else "tamper",
        **checks,
        "ledger_source": src,
        "dossier_seal": dos_res if ok_dos else None,
        "verdict": man_raw.get("verdict"),
        "detail": "ok" if ok else "; ".join(detail),
    }
