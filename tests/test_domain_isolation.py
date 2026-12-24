"""CI Gate: Enforce hard domain isolation and zero in-process exec/eval/sympify."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_ROOT = ROOT / "biofax_agent"

FORBIDDEN_SUBSTRINGS = (
    "shbt",
    "physics_profile",
    "beam_spar",
    "hypersonic",
    "colebrook",
    "DiscreteTimeSystem",
    "ImplicitMidpoint",
)

FORBIDDEN_CALLS = {"eval", "exec", "sympify"}


def test_no_legacy_physics_symbols_in_package() -> None:
    hits: list[str] = []
    for py_file in sorted(PKG_ROOT.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        low = text.lower()
        for sym in FORBIDDEN_SUBSTRINGS:
            if sym.lower() in low:
                hits.append(f"{py_file.relative_to(ROOT)} contains forbidden symbol '{sym}'")
    assert not hits, "Domain isolation violations:\n" + "\n".join(hits)


def test_zero_in_process_eval_exec_sympify() -> None:
    hits: list[str] = []
    for py_file in sorted(PKG_ROOT.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = None
                if isinstance(func, ast.Name):
                    name = func.id
                elif isinstance(func, ast.Attribute):
                    name = func.attr
                if name in FORBIDDEN_CALLS:
                    hits.append(f"{py_file.relative_to(ROOT)}:{node.lineno} calls forbidden '{name}()'")
    assert not hits, "Forbidden dynamic execution calls:\n" + "\n".join(hits)
