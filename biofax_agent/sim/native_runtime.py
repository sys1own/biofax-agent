"""Subprocess bridge to the compiled Rust deterministic runtime (`biofax_sim_cli`).

The Rust crate (`biofax_agent/sim/rust_runtime`) is a pure `rlib` with no Python extension module, so the
control plane drives it through a JSON-in / JSON-out CLI. This module never falls back silently: when
the binary is absent or misbehaves it raises `NativeRuntimeUnavailable` with an actionable message.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from biofax_agent.sandbox.limits import scrubbed_env

ENV_BIN = "BIOFAX_SIM_RUNTIME_BIN"
ENV_BIOFAX_TARGET = "BIOFAX_CARGO_TARGET_DIR"
ENV_CARGO_TARGET = "CARGO_TARGET_DIR"
BIN_NAME = "biofax_sim_cli.exe" if os.name == "nt" else "biofax_sim_cli"
BUILD_HINT = (
    "Build it from the repository root with `cargo build --release` (or `cargo build --release -p biofax_sim_runtime "
    "--bin biofax_sim_cli`); with an external CARGO_TARGET_DIR export the same CARGO_TARGET_DIR (or BIOFAX_CARGO_TARGET_DIR / "
    "`--cargo-target-dir`) for `biofax serve`, or point BIOFAX_SIM_RUNTIME_BIN at the binary."
)
PROFILES = ("release", "debug")

_cargo_target_override: Path | None = None


def set_cargo_target_dir(path: str | Path | None) -> None:
    """Explicit `--cargo-target-dir` setting (highest-precedence target-dir source after BIOFAX_SIM_RUNTIME_BIN)."""
    global _cargo_target_override
    _cargo_target_override = Path(path).expanduser() if path else None


class NativeRuntimeUnavailable(RuntimeError):
    """The compiled Rust runtime is missing, not executable, or returned malformed output."""

    code = "NATIVE_RUNTIME_UNAVAILABLE"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.hint = BUILD_HINT


def _is_executable_file(p: Path) -> bool:
    return p.is_file() and os.access(p, os.X_OK)


def _target_dir_candidates(label: str, base: str | Path) -> list[tuple[str, Path]]:
    return [(f"{label}/{prof}", Path(base).expanduser() / prof / BIN_NAME) for prof in PROFILES]


def candidate_locations() -> list[tuple[str, Path]]:
    """Ordered search list (label, path), excluding the explicit BIOFAX_SIM_RUNTIME_BIN override."""
    out: list[tuple[str, Path]] = []
    if _cargo_target_override is not None:
        out += _target_dir_candidates("--cargo-target-dir", _cargo_target_override)
    for env in (ENV_BIOFAX_TARGET, ENV_CARGO_TARGET):
        val = os.environ.get(env, "").strip()
        if val:
            out += _target_dir_candidates(f"${env}", val)
    repo_root = Path(__file__).resolve().parents[2]
    out += _target_dir_candidates("package target", repo_root / "target")
    out += _target_dir_candidates("cwd target", Path.cwd() / "target")
    out.append(("python env bin", Path(sys.executable).parent / BIN_NAME))
    found = shutil.which(BIN_NAME)
    out.append(("PATH", Path(found) if found else Path("<PATH>") / BIN_NAME))
    return out


def locate_runtime_binary() -> Path:
    """Single source of truth for resolving `biofax_sim_cli`. Evaluated on every call (never cached).

    Precedence: $BIOFAX_SIM_RUNTIME_BIN (validated strictly, never silently ignored) -> --cargo-target-dir /
    $BIOFAX_CARGO_TARGET_DIR -> $CARGO_TARGET_DIR -> package-root ./target -> cwd ./target -> python env bin -> PATH.
    """
    explicit = os.environ.get(ENV_BIN, "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if not _is_executable_file(p):
            raise NativeRuntimeUnavailable(
                f"${ENV_BIN} is set to '{explicit}' but that path is not an existing executable file; "
                f"unset it or point it at a built biofax_sim_cli (no other location is tried when it is set)."
            )
        return p
    searched = candidate_locations()
    for _label, cand in searched:
        if _is_executable_file(cand):
            return cand
    where = "; ".join(f"{label}: {path}" for label, path in searched)
    raise NativeRuntimeUnavailable(f"Compiled Rust runtime `{BIN_NAME}` not found. Searched ${ENV_BIN} (unset), {where}.")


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


def solve_hybrid_batch_native(request: dict[str, Any], timeout_s: float = 120.0) -> dict[str, Any]:
    """Solve a hybrid coupled-modeling batch (`hybrid_batch` protocol) in the Rust runtime; fails closed on any runtime problem."""
    binary = locate_runtime_binary()
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps({"hybrid_batch": request}, allow_nan=False).encode("utf-8"),
            capture_output=True,
            timeout=timeout_s,
            env=scrubbed_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise NativeRuntimeUnavailable(f"Rust runtime invocation failed: {exc}") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["no stderr"]
        raise NativeRuntimeUnavailable(f"Rust runtime exited {proc.returncode}: {tail[0]}")
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
        if len(data["results"]) != len(request["points"]):
            raise ValueError("result count mismatch")
        return dict(data)
    except (ValueError, KeyError, UnicodeDecodeError) as exc:
        raise NativeRuntimeUnavailable(f"Rust runtime returned malformed hybrid output: {exc}") from exc


def solve_hybrid_enclosure_native(request: dict[str, Any], timeout_s: float = 120.0) -> dict[str, Any]:
    """Interval Krawczyk root enclosure + interval Hurwitz stability of one cyclic hybrid block (`hybrid_enclosure` protocol).

    Fails closed (raises `NativeRuntimeUnavailable`) on any runtime problem, exactly like `solve_hybrid_batch_native`."""
    binary = locate_runtime_binary()
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps({"hybrid_enclosure": request}, allow_nan=False).encode("utf-8"),
            capture_output=True,
            timeout=timeout_s,
            env=scrubbed_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise NativeRuntimeUnavailable(f"Rust runtime invocation failed: {exc}") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["no stderr"]
        raise NativeRuntimeUnavailable(f"Rust runtime exited {proc.returncode}: {tail[0]}")
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
        if len(data["results"]) != len(request["points"]):
            raise ValueError("result count mismatch")
        return dict(data)
    except (ValueError, KeyError, UnicodeDecodeError) as exc:
        raise NativeRuntimeUnavailable(f"Rust runtime returned malformed enclosure output: {exc}") from exc
