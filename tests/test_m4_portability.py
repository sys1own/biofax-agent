"""M4 regression (SIM-05/18): hermetic Rust bundles (runtime-only Cargo.lock, packaged runtime sources, typed emit failures) and
build / cache hygiene (no leaked staging dirs, 0644 zips, no cargo warnings, staged GC that keeps third-party deps warm)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import tomllib

from biofax_agent.sim import archive_builder as ab
from biofax_agent.sim import polyglot_emitters as pe
from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_live_run_pipeline import Harness

REPO = Path(__file__).resolve().parent.parent
HAVE_CARGO = shutil.which("cargo") is not None
HAVE_CXX = shutil.which("g++") is not None or shutil.which("clang++") is not None


@pytest.fixture(scope="module")
def spec_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    from biofax_agent.sim.archive_runtime import parity_requests

    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path_factory.mktemp("m4cache")))
    root = tmp_path_factory.mktemp("m4")
    h = Harness(root / "h", [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    spec = json.loads((h.pdir(pid) / "sim_archive" / "model_spec.json").read_text(encoding="utf-8"))
    reqs, _ = parity_requests(spec)
    yield {"spec": spec, "requests": reqs, "expected": {"function": "batch", "responses": []}}
    mp.undo()


# ----------------------------------------------------------------------------------------------- SIM-05 portability
def test_runtime_sources_live_inside_the_package_and_are_all_vendored() -> None:
    root = pe.runtime_crate_dir()
    assert root.is_relative_to(REPO / "biofax_agent") and root == pe.RUNTIME_CRATE
    on_disk = sorted(p.name for p in (root / "src").glob("*.rs"))
    assert pe.runtime_source_names() == on_disk and "lib.rs" in on_disk and "bin" not in on_disk
    vend = pe.vendored_runtime_files()
    assert {f"vendor/biofax_sim_runtime/src/{n}" for n in on_disk} <= set(vend)
    lib = (root / "src" / "lib.rs").read_text(encoding="utf-8")
    for mod in [ln.split()[-1].rstrip(";") for ln in lib.splitlines() if ln.startswith("pub mod ") or ln.startswith("mod ")]:
        assert f"{mod}.rs" in on_disk, f"lib.rs declares `{mod}` but it would not be vendored"


def test_pyproject_package_data_ships_the_runtime_crate_and_a_real_wheel_contains_it(tmp_path: Path) -> None:
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pats = cfg["tool"]["setuptools"]["package-data"]["biofax_agent"]
    assert "sim/rust_runtime/Cargo.toml" in pats and "sim/rust_runtime/src/*.rs" in pats and "sim/templates/*" in pats
    src = tmp_path / "src"
    shutil.copytree(REPO, src, ignore=shutil.ignore_patterns(".git", "target", "__pycache__", "*.egg-info", ".pytest_cache", ".ruff_cache", "build", "dist", ".venv"))
    out = tmp_path / "wheel"
    r = subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-q", "-w", str(out), str(src)],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0 and "No module named" in (r.stderr + r.stdout):
        pytest.skip("setuptools/wheel not available for an offline wheel build")
    assert r.returncode == 0, r.stderr[-1500:]
    whl = next(out.glob("*.whl"))
    with zipfile.ZipFile(whl) as zf:
        names = set(zf.namelist())
    for need in ("biofax_agent/pricing.json", "biofax_agent/sim/rust_runtime/Cargo.toml", "biofax_agent/sim/rust_runtime/src/lib.rs", "biofax_agent/sim/rust_runtime/src/bin/biofax_sim_cli.rs",
                 "biofax_agent/sim/templates/standalone_rust.Cargo.lock", "biofax_agent/sim/templates/standalone_main.rs"):
        assert need in names, need


def test_rust_bundle_ships_a_pruned_runtime_only_lock_and_documents_the_network(spec_bundle: dict[str, Any]) -> None:
    files = pe.emit_rust_bundle(spec_bundle["spec"], spec_bundle["requests"], spec_bundle["expected"])
    lock = files["Cargo.lock"].decode("utf-8")
    assert "biofax_hypo_native" not in lock and "pyo3" not in lock and "blake3" not in lock
    names = [ln.split('"')[1] for ln in lock.splitlines() if ln.startswith("name = ")]
    assert "biofax_sim_standalone" in names and "biofax_sim_runtime" in names and "clarabel" in names and len(names) < 60
    readme = files["README.md"].decode("utf-8")
    assert "crates.io" in readme and "--locked" in readme and "cargo vendor" in readme
    assert b"--locked" in files["verify_parity.py"]
    assert "blake3" not in files["vendor/biofax_sim_runtime/Cargo.toml"].decode("utf-8")  # SIM-18: unused dep removed


@pytest.mark.skipif(not HAVE_CARGO, reason="cargo not installed")
def test_bundled_lock_is_consistent_with_the_bundled_manifests(spec_bundle: dict[str, Any], tmp_path: Path) -> None:
    """`cargo metadata --locked --offline` fails if Cargo.lock would need any change (the template drifted from the manifests)."""
    files = pe.emit_rust_bundle(spec_bundle["spec"], spec_bundle["requests"], spec_bundle["expected"])
    root = tmp_path / "bundle"
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN"}}
    r = subprocess.run(["cargo", "metadata", "--locked", "--offline", "--format-version", "1"], cwd=root, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, "regenerate templates/standalone_rust.Cargo.lock (see M4 notes): " + r.stderr[-800:]
    assert "warning" not in r.stderr.lower(), r.stderr  # SIM-18: zero cargo warnings (unused blake3 dependency is gone)


@pytest.mark.skipif(not HAVE_CARGO, reason="cargo not installed")
def test_workspace_manifests_produce_no_cargo_warnings() -> None:
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN"}}
    r = subprocess.run(["cargo", "metadata", "--offline", "--format-version", "1"], cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "warning" not in r.stderr.lower(), r.stderr


def test_emit_failures_are_typed_outcomes_not_raw_errors(spec_bundle: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(pe, "RUNTIME_CRATE", tmp_path / "missing_runtime")
    out = ab.build_target("rust", spec_bundle["spec"], spec_bundle["requests"], spec_bundle["expected"])
    assert out.status == "FAILED" and out.detail.startswith("emit failed") and "FileNotFoundError" in out.detail and out.zip_bytes is None


# ------------------------------------------------------------------------------------------------ SIM-18 hygiene
def test_failed_cpp_build_never_leaks_its_staging_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(ab, "probe_toolchains", lambda: {"cpp20": {"available": True, "exe": "g++", "toolchain": "fake"}})
    monkeypatch.setattr(ab, "run_bounded_process", lambda *a, **k: ab.ProcResult(1, b"", b"boom", 0.0))
    with pytest.raises(RuntimeError, match="C\\+\\+20 build failed"):
        ab.compile_cpp20_bundle({"simulator.cpp": b"x", "model_data.hpp": b"y"})
    assert [p.name for p in (tmp_path / "cache").glob("cpp_sim_*")] == []

    def timeout(*a: Any, **k: Any) -> Any:
        raise TimeoutError("deadline")

    monkeypatch.setattr(ab, "run_bounded_process", timeout)
    with pytest.raises(TimeoutError):
        ab.compile_cpp20_bundle({"simulator.cpp": b"x", "model_data.hpp": b"y"})
    assert [p.name for p in (tmp_path / "cache").glob("cpp_sim_*")] == []


@pytest.mark.skipif(not HAVE_CXX, reason="no C++ compiler")
def test_successful_cpp_build_keeps_its_binary_for_the_parity_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path / "cache"))
    exe, _, _ = ab.compile_cpp20_bundle({"simulator.cpp": b"int main(){return 0;}\n", "model_data.hpp": b""})
    assert exe.is_file() and exe.parent.name.startswith("cpp_sim_")


def test_atomic_zip_is_world_readable_0644(tmp_path: Path) -> None:
    dest = tmp_path / "out" / "sim_python.zip"
    ab.write_clean_zip({"a.txt": b"hello"}, dest, "top")
    assert stat.S_IMODE(dest.stat().st_mode) == 0o644
    with zipfile.ZipFile(dest) as zf:
        zi = zf.getinfo("top/a.txt")
        assert zi.date_time == (1980, 1, 1, 0, 0, 0) and (zi.external_attr >> 16) & 0o777 == 0o644


def test_gc_prunes_own_artifacts_before_third_party_deps_and_whole_target_last(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache, tgt = tmp_path / "cache", tmp_path / "tgt"
    monkeypatch.setenv("BIOFAX_SIM_CACHE_DIR", str(cache))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tgt))
    cache.mkdir()
    rel = tgt / "biofax_sim_standalone" / "release"
    (rel / "deps").mkdir(parents=True)
    (rel / ".fingerprint" / "biofax_sim_standalone-abc").mkdir(parents=True)
    (rel / "deps" / "libclarabel-1.rlib").write_bytes(b"x" * (3 * 1048576))  # third-party: expensive to rebuild
    (rel / "deps" / "biofax_sim_standalone-abc").write_bytes(b"x" * (2 * 1048576))  # own: cheap
    (rel / "deps" / "libbiofax_sim_runtime-abc.rlib").write_bytes(b"x" * 1048576)
    (rel / "biofax_sim_standalone").write_bytes(b"x" * 1048576)
    (rel / ".fingerprint" / "biofax_sim_standalone-abc" / "f").write_bytes(b"x")
    first = ab.gc_build_cache(4.0)  # 7 MB -> own artifacts (4 MB) are enough
    assert first["within_budget"] and (rel / "deps" / "libclarabel-1.rlib").exists()
    assert not (rel / "biofax_sim_standalone").exists() and not (rel / "deps" / "biofax_sim_standalone-abc").exists()
    assert not (rel / ".fingerprint" / "biofax_sim_standalone-abc").exists()
    assert not any(r.endswith("incremental") or r.endswith("debug") for r in first["removed"])  # the old no-op tiers are gone
    second = ab.gc_build_cache(1.0)  # still over budget -> last resort drops the whole standalone target
    assert second["within_budget"] and not (tgt / "biofax_sim_standalone").exists()
