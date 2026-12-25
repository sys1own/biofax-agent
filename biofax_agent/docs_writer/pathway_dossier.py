"""BLAKE3-sealed PATHWAY_DOSSIER.md writer and independent verifier (tag 0x16)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from biofax_agent.storage.sealing import SealTag, seal_bytes


def inline_code(text: str, limit: int = 8000) -> str:
    """Render untrusted text as a single-line markdown code span (HTML and markdown syntax are inert inside it)."""
    flat = " ".join(str(text).split())[:limit]
    longest = max((len(run) for run in re.findall(r"`+", flat)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if flat.startswith("`") or flat.endswith("`") else ""
    return f"{fence}{pad}{flat}{pad}{fence}"


SEAL_FOOTER_PREFIX = "<!-- BIOFAX_DOSSIER_BLAKE3_0x16:"


def write_pathway_dossier(
    workspace: str | Path,
    run_id: str,
    chassis_profile: str,
    init_lock_seal: str,
    data_packs_seal: str,
    verdict: str,
    certified_facts: list[str],
    receipts: dict[str, Any] | None = None,
    sections: list[tuple[str, list[str]]] | None = None,
) -> tuple[Path, str]:
    """Write machine-verified PATHWAY_DOSSIER.md and append its BLAKE3 (0x16) seal."""
    lines = [
        f"# PATHWAY_DOSSIER — {run_id}",
        "",
        f"- **Chassis Profile**: `{chassis_profile}`",
        f"- **INIT_LOCK (0x07)**: `{init_lock_seal}`",
        f"- **DATA_PACKS.lock (0x24)**: `{data_packs_seal}`",
        f"- **Verdict**: `{verdict}`",
        "",
        "## Certified Machine-Verified Facts",
    ]
    if not certified_facts:
        lines.append("- _None: no candidate passed every verification gate in this run._")
    for fact in certified_facts:
        lines.append(f"- {fact}")
    for title, items in sections or []:
        lines.append("")
        lines.append(f"## {title}")
        for item in items:
            lines.append(f"- {item}" if not item.startswith(("|", "#")) else item)
    if receipts:
        lines.append("")
        lines.append("## Sealed Proof Receipts")
        for rid, rseal in sorted(receipts.items()):
            lines.append(f"- `{rid}`: `{rseal}`")
    body = "\n".join(lines) + "\n"
    digest = seal_bytes(SealTag.PATHWAY_DOSSIER, body.encode("utf-8"))
    full = f"{body}\n{SEAL_FOOTER_PREFIX}{digest} -->\n"

    out = Path(workspace) / "PATHWAY_DOSSIER.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(full, encoding="utf-8")
    return out, digest


def verify_pathway_dossier(dossier_path: str | Path) -> tuple[bool, str]:
    """Independently verify PATHWAY_DOSSIER.md against its embedded BLAKE3 (0x16) seal."""
    p = Path(dossier_path)
    if not p.exists():
        return False, "PATHWAY_DOSSIER.md not found"
    raw = p.read_text(encoding="utf-8")
    idx = raw.rfind(f"\n{SEAL_FOOTER_PREFIX}")
    if idx == -1:
        return False, "Missing BLAKE3 0x16 seal footer"
    body = raw[:idx]
    footer = raw[idx + 1 :].strip()
    if not footer.endswith("-->"):
        return False, "Malformed seal footer"
    expected = footer[len(SEAL_FOOTER_PREFIX) : -3].strip()
    actual = seal_bytes(SealTag.PATHWAY_DOSSIER, body.encode("utf-8"))
    if actual != expected:
        return False, f"BLAKE3 0x16 tamper detected: expected {expected}, got {actual}"
    return True, actual
