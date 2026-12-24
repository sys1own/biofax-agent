"""CI Gate: Enforce the 6-layer acyclic import DAG across biofax_agent/."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_ROOT = ROOT / "biofax_agent"

# Layer hierarchy (lower number = deeper layer; imports must only go to same or lower layer)
PACKAGE_LAYER: dict[str, int] = {
    "schemas": 0,
    "storage": 0,
    "sandbox": 1,
    "data_packs": 1,
    "hypo_verify": 2,   # Frozen Core: may import Layer 0, Layer 1, and itself
    "falsum_seam": 3,   # Layer 2
    "composition": 3,
    "sim": 3,
    "governance": 4,    # Layer 3
    "consistency": 4,
    "control": 5,       # Layer 4
    "docs_writer": 6,   # Layer 5
    "service": 6,
    "web": 6,
    "cli": 6,
}


def _module_subpkg(py_file: Path) -> str | None:
    rel = py_file.relative_to(PKG_ROOT)
    parts = rel.parts
    if len(parts) == 1:
        stem = rel.stem
        if stem == "__init__":
            return None
        return stem
    return parts[0]


def _extract_biofax_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("biofax_agent."):
                    imported.append(alias.name.split(".")[1])
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("biofax_agent."):
                imported.append(node.module.split(".")[1])
    return imported


def test_import_dag_is_acyclic_and_downward() -> None:
    violations: list[str] = []
    for py_file in sorted(PKG_ROOT.rglob("*.py")):
        src = _module_subpkg(py_file)
        if src is None or src not in PACKAGE_LAYER:
            continue
        src_layer = PACKAGE_LAYER[src]
        for dst in _extract_biofax_imports(py_file):
            if dst not in PACKAGE_LAYER:
                continue
            dst_layer = PACKAGE_LAYER[dst]
            if dst_layer > src_layer:
                violations.append(
                    f"{py_file.relative_to(ROOT)} (layer {src_layer}:{src}) -> {dst} (layer {dst_layer})"
                )
    assert not violations, "Upward import DAG violations:\n" + "\n".join(violations)
