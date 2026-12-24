"""Unsealed exploratory METABOLIC_SPEC.md writer (strict document wall from PATHWAY_DOSSIER.md)."""

from __future__ import annotations

from pathlib import Path


def write_metabolic_spec(
    workspace: str | Path,
    run_id: str,
    chassis_profile: str,
    exploratory_notes: list[str],
) -> Path:
    lines = [
        f"# METABOLIC_SPEC (UNSEALED / EXPLORATORY) — {run_id}",
        "",
        "> **Notice**: This document is explicitly unsealed and exploratory. Only `PATHWAY_DOSSIER.md` carries BLAKE3-certified facts.",
        "",
        f"- **Chassis Profile**: `{chassis_profile}`",
        "",
        "## Exploratory Next Steps",
    ]
    for note in exploratory_notes:
        lines.append(f"- {note}")
    out = Path(workspace) / "METABOLIC_SPEC.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out
