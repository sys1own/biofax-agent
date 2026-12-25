"""Subprocess bridge to the compiled Rust deterministic runtime (`biofax_sim_cli`).

The Rust crate (`crates/biofax_sim_runtime`) is a pure `rlib` with no Python extension module, so the
control plane drives it through a JSON-in / JSON-out CLI. This module never falls back silently: when
the binary is absent or misbehaves it raises `NativeRuntimeUnavailable` with an actionable message.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from biofax_agent.sandbox.limits import scrubbed_env

ENV_BIN = "BIOFAX_SIM_RUNTIME_BIN"
BUILD_HINT = "Build it with: cargo build --release -p biofax_sim_runtime --bin biofax_sim_cli"


class NativeRuntimeUnavailable(RuntimeError):
    """The compiled Rust runtime is missing, not executable, or returned malformed output."""

    code = "NATIVE_RUNTIME_UNAVAILABLE"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.hint = BUILD_HINT


def _candidate_paths() -> list[Path]:
    out: list[Path] = []
    env = os.environ.get(ENV_BIN)
    if env:
        out.append(Path(env))
    repo_root = Path(__file__).resolve().parents[2]
    for profile in ("release", "debug"):
        out.append(repo_root / "target" / profile / "biofax_sim_cli")
    found = shutil.which("biofax_sim_cli")
    if found:
        out.append(Path(found))
    return out


def locate_runtime_binary() -> Path:
    for cand in _candidate_paths():
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    raise NativeRuntimeUnavailable(
        f"Compiled Rust runtime `biofax_sim_cli` not found (searched ${ENV_BIN}, ./target/{{release,debug}}, PATH)."
    )


def native_status() -> dict[str, Any]:
    """Non-raising availability report for capability endpoints."""
    try:
        binary = locate_runtime_binary()
        res = subprocess.run(
            [str(binary), "--version"], input=b"", capture_output=True, timeout=10, env=scrubbed_env(), check=False
        )
        if res.returncode != 0:
            return {"available": False, "detail": "runtime failed its --version self-check", "hint": BUILD_HINT}
        return {"available": True, "version": res.stdout.decode("utf-8").strip()}
    except NativeRuntimeUnavailable as exc:
        return {"available": False, "detail": str(exc), "hint": BUILD_HINT}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "detail": f"runtime self-check failed: {exc}", "hint": BUILD_HINT}


def solve_lp_batch_native(problems: list[dict[str, Any]], timeout_s: float = 60.0) -> dict[str, Any]:
    """Solve a batch of LPs in the Rust runtime. Raises NativeRuntimeUnavailable on any runtime failure."""
    binary = locate_runtime_binary()
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps({"problems": problems}).encode("utf-8"),
            capture_output=True,
            timeout=timeout_s,
            env=scrubbed_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise NativeRuntimeUnavailable(f"Rust runtime invocation failed: {exc}") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["no stderr"]
        raise NativeRuntimeUnavailable(f"Rust runtime exited {proc.returncode}: {tail[0]}")
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
        if len(data["results"]) != len(problems):
            raise ValueError("result count mismatch")
        return dict(data)
    except (ValueError, KeyError, UnicodeDecodeError) as exc:
        raise NativeRuntimeUnavailable(f"Rust runtime returned malformed output: {exc}") from exc
