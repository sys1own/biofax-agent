"""CI Gate: Verify canonical BLAKE3 Merkle digest of biofax_agent/hypo_verify/ against FROZEN_CORE.lock."""

from __future__ import annotations

import json
from pathlib import Path

import blake3

ROOT = Path(__file__).resolve().parent.parent
FROZEN_DIR = ROOT / "biofax_agent" / "hypo_verify"
LOCK_FILE = ROOT / "FROZEN_CORE.lock"

SKIP_DIRS = {"__pycache__", "target", ".pytest_cache"}


def compute_frozen_core_manifest() -> dict[str, object]:
    files: dict[str, str] = {}
    for p in sorted(FROZEN_DIR.rglob("*")):
        if p.is_dir():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.suffix in {".pyc", ".so", ".dylib"}:
            continue
        rel = p.relative_to(FROZEN_DIR).as_posix()
        files[rel] = blake3.blake3(p.read_bytes()).hexdigest()

    merkle = blake3.blake3()
    for rel, digest in sorted(files.items()):
        merkle.update(f"{rel}:{digest}\n".encode("utf-8"))
    return {
        "schema": "biofax.frozen_core_lock.v1",
        "merkle_blake3": merkle.hexdigest(),
        "files": files,
    }


def test_frozen_core_lock_matches_disk() -> None:
    assert LOCK_FILE.exists(), "FROZEN_CORE.lock is missing"
    locked = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
    actual = compute_frozen_core_manifest()
    assert actual["merkle_blake3"] == locked["merkle_blake3"], (
        f"Frozen core Merkle digest mismatch!\n"
        f"  expected: {locked['merkle_blake3']}\n"
        f"  actual:   {actual['merkle_blake3']}"
    )
    assert actual["files"] == locked["files"]
