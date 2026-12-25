"""Single shared verifier for a `sim_archive/` directory (used by `audit_workspace`, `biofax audit`, `/audit`, `/export/bundle`,
`biofax sim-archive verify` and the simulator service, so every trust surface agrees byte for byte).

Everything here is offline and fail-closed: any missing / extra-tampered / mismatching sealed artifact raises a typed
`ArchiveAdmissionError`. This module never writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.schemas.errors import ArchiveAdmissionError
from biofax_agent.schemas.sim_archive import ARCHIVE_DIRNAME, MANIFEST_FILENAME, SimArchiveManifest
from biofax_agent.storage.sealing import SealTag, seal_bytes, seal_jcs

MODEL_SPEC_FILE = "model_spec.json"
BIOIR_REL = "model/bioir.json"


def archive_dir(pdir: Path) -> Path:
    return pdir / ARCHIVE_DIRNAME


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def ledger_digest(bioir: BioIR) -> str:
    rows = [[r.key, r.value_jcs, str(r.source_tier)] for r in bioir.symbol_table.assumptions_ledger]
    return seal_jcs(SealTag.SIM_ARCHIVE_ARTIFACT, rows)


def archive_has_content(arch: Path) -> bool:
    """True if `sim_archive/` holds anything beyond lock/temp bookkeeping (dot-files)."""
    if not arch.is_dir():
        return False
    return any(not p.name.startswith(".") for p in arch.iterdir())


def canonical_manifest_bytes(m: SimArchiveManifest) -> bytes:
    """The one on-disk form of SIM_ARCHIVE_MANIFEST.json (writer and verifier share it)."""
    return (json.dumps(m.model_dump(mode="json"), indent=2, sort_keys=True) + "\n").encode("utf-8")


def verify_archive_dir(pdir: Path, run_manifest: dict[str, Any], bioir: BioIR | None = None) -> tuple[SimArchiveManifest, dict[str, Any]]:
    """Verify manifest seal, binding to the sealed run, model spec seal and every READY target zip seal.

    A non-empty archive without a manifest is tamper evidence (ARCHIVE_TAMPERED), never an invitation to re-seal.
    Returns (manifest, parsed model spec).
    """
    arch = archive_dir(pdir)
    mp = arch / MANIFEST_FILENAME
    if not mp.is_file():
        if archive_has_content(arch):
            raise ArchiveAdmissionError(
                "ARCHIVE_TAMPERED", f"{MANIFEST_FILENAME} is missing but sim_archive/ still holds sealed artifacts (manifest deleted); files preserved"
            )
        raise ArchiveAdmissionError("ARCHIVE_MISSING", "this project has no sim_archive/ yet")
    try:
        manifest = SimArchiveManifest.model_validate(read_json(mp))
    except ValueError as exc:
        raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MANIFEST_FILENAME} is unreadable or malformed: {exc}") from exc
    if manifest.compute_seal() != manifest.manifest_seal:
        raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MANIFEST_FILENAME} seal mismatch (BLAKE3 0x30)")
    # the seal covers the parsed fields only: a flipped key name (ignored / defaulted by the parser) or whitespace must not slip through,
    # so the file must also be byte-identical to the canonical serialization the sealer wrote
    if mp.read_bytes() != canonical_manifest_bytes(manifest):
        raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MANIFEST_FILENAME} is not the canonical sealed serialization (modified bytes)")
    man = run_manifest
    bindings = (
        ("bioir_seal", man.get("bioir_seal")), ("init_lock_seal", man.get("init_lock_seal")), ("dossier_seal", man.get("dossier_seal")),
        ("data_packs_lock_seal", man.get("data_packs_lock_seal")), ("run_manifest_seal", man.get("manifest_seal")), ("verdict", man.get("verdict")),
    )
    for field, expect in bindings:
        if getattr(manifest, field) != expect:
            raise ArchiveAdmissionError("ARCHIVE_STALE", f"{field} in the archive does not match the sealed run (archive belongs to another run)")
    if bioir is None:
        try:
            bioir = BioIR.model_validate(read_json(pdir / BIOIR_REL))
        except (OSError, ValueError) as exc:
            raise ArchiveAdmissionError("AUDIT_FAILED", f"sealed model unreadable: {exc}") from exc
    if manifest.assumptions_ledger_digest != ledger_digest(bioir):
        raise ArchiveAdmissionError("ARCHIVE_STALE", "assumptions ledger digest does not match the sealed BioIR")
    try:
        spec_raw = (arch / MODEL_SPEC_FILE).read_bytes()
    except OSError as exc:
        raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MODEL_SPEC_FILE} missing") from exc
    if seal_bytes(SealTag.SIM_ARCHIVE_ARTIFACT, spec_raw) != manifest.model_spec_seal or manifest.artifacts.get(MODEL_SPEC_FILE) != manifest.model_spec_seal:
        raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{MODEL_SPEC_FILE} does not match its sealed digest (BLAKE3 0x31)")
    spec = json.loads(spec_raw.decode("utf-8"))
    for lang, st in manifest.targets.items():
        if st.status == "READY":
            zp = arch / (st.zip_name or f"sim_{lang}.zip")
            try:
                ok = st.zip_seal is not None and seal_bytes(SealTag.SIM_EXPORT_BUNDLE, zp.read_bytes()) == st.zip_seal
            except OSError:
                ok = False
            if not ok:
                raise ArchiveAdmissionError("ARCHIVE_TAMPERED", f"{zp.name} is missing or does not match its sealed digest (BLAKE3 0x34)")
    return manifest, spec


def bundle_archive_files(pdir: Path, manifest: SimArchiveManifest) -> list[tuple[str, bytes]]:
    """Byte-exact archive members that travel inside an audit bundle: manifest, model spec and every READY sealed zip."""
    arch = archive_dir(pdir)
    names = [MANIFEST_FILENAME, MODEL_SPEC_FILE]
    names += [st.zip_name or f"sim_{lang}.zip" for lang, st in sorted(manifest.targets.items()) if st.status == "READY"]
    return [(f"{ARCHIVE_DIRNAME}/{n}", (arch / n).read_bytes()) for n in names]
