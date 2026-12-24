"""Append-only PROGRESS_LOG.md writer."""

from __future__ import annotations

from pathlib import Path


def append_progress_log(workspace: str | Path, cycle: int, message: str) -> Path:
    p = Path(workspace) / "PROGRESS_LOG.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("# Biofax-Agent Progress Log\n\n", encoding="utf-8")
    with p.open("a", encoding="utf-8") as fh:
        fh.write(f"- Cycle {cycle}: {message}\n")
    return p
