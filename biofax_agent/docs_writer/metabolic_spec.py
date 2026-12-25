"""Unsealed exploratory METABOLIC_SPEC.md writer (strict document wall from PATHWAY_DOSSIER.md)."""

from __future__ import annotations

from pathlib import Path


def write_metabolic_spec(
    workspace: str | Path,
    run_id: str,
    chassis_profile: str,
    exploratory_notes: list[str],
    findings: list[str] | None = None,
) -> Path:
    lines = [
        f"# METABOLIC_SPEC (UNSEALED / EXPLORATORY) — {run_id}",
        "",
        "> **Notice**: This document is explicitly unsealed and exploratory. Only `PATHWAY_DOSSIER.md` carries BLAKE3-certified facts.",
        "",
        f"- **Chassis Profile**: `{chassis_profile}`",
        "",
    ]
    if findings:
        lines.append("## Observed Run Findings (unsealed summary; the sealed record is PATHWAY_DOSSIER.md)")
        lines.extend(f"- {f}" for f in findings)
        lines.append("")
    lines.append("## Exploratory Next Steps")
    for note in exploratory_notes:
        lines.append(f"- {note}")
    out = Path(workspace) / "METABOLIC_SPEC.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out
