"""Shared fixtures: the compiled Rust runtime is a hard dependency of live verification (built on demand)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from biofax_agent.sim.native_runtime import native_status

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def native_runtime() -> dict:
    """Ensure `biofax_sim_cli` exists (build it once with cargo); skip only when no toolchain is present."""
    st = native_status()
    if st["available"]:
        return st
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.skip("compiled Rust runtime unavailable and cargo not installed (build: cargo build --release -p biofax_sim_runtime --bin biofax_sim_cli)")
    subprocess.run(
        [cargo, "build", "--release", "-p", "biofax_sim_runtime", "--bin", "biofax_sim_cli"],
        cwd=REPO, check=True, capture_output=True, timeout=900,
    )
    st = native_status()
    assert st["available"], st
    return st
