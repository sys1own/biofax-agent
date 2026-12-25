"""Resolution of the compiled `biofax_sim_cli` under external CARGO_TARGET_DIRs and arbitrary working directories."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

import biofax_agent.sim.native_runtime as nr
from biofax_agent.cli import main as cli_main
from biofax_agent.sandbox.limits import scrubbed_env
from biofax_agent.service.run_manager import LiveConfig
from biofax_agent.web.app import create_app

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def real_bin(native_runtime: dict) -> Path:  # resolved once, before any test mutates the environment
    return nr.locate_runtime_binary()


@pytest.fixture()
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No env hints, a repo-less package root, an empty cwd and a PATH without the binary."""
    for k in (nr.ENV_BIN, nr.ENV_BIOFAX_TARGET, nr.ENV_CARGO_TARGET):
        monkeypatch.delenv(k, raising=False)
    nr.set_cargo_target_dir(None)
    empty = tmp_path / "cwd"
    empty.mkdir()
    monkeypatch.chdir(empty)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    fake_pkg = tmp_path / "pkg" / "biofax_agent" / "sim"
    fake_pkg.mkdir(parents=True)
    monkeypatch.setattr(nr, "__file__", str(fake_pkg / "native_runtime.py"))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "pyenv" / "bin" / "python"))
    yield empty
    nr.set_cargo_target_dir(None)


def _install(real: Path, target_dir: Path, profile: str = "release") -> Path:
    dest = target_dir / profile / nr.BIN_NAME
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(real, dest)
    return dest


def test_missing_binary_lists_every_searched_location(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, "/nowhere/ct")
    monkeypatch.setenv(nr.ENV_BIOFAX_TARGET, "/nowhere/bt")
    st = nr.native_status()
    assert st["available"] is False
    for needle in ("$BIOFAX_CARGO_TARGET_DIR/release", "$CARGO_TARGET_DIR/release", "/nowhere/ct", "/nowhere/bt", "cwd target", "package target", "PATH", "python env bin"):
        assert needle in st["detail"], needle
    assert "cargo build --release" in st["hint"] and "CARGO_TARGET_DIR" in st["hint"]


def test_discovery_via_cargo_target_dir_without_repo_target(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ext = tmp_path / "ext_target"
    built = _install(real_bin, ext)
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, str(ext))
    assert not (clean_env / "target").exists()
    assert nr.locate_runtime_binary() == built
    assert nr.native_status()["available"] is True
    assert nr.solve_lp_batch_native([])["results"] == []  # actually executes


def test_discovery_via_biofax_cargo_target_dir_and_its_precedence_over_cargo_target_dir(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    pa, pb = _install(real_bin, a), _install(real_bin, b)
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, str(b))
    assert nr.locate_runtime_binary() == pb
    monkeypatch.setenv(nr.ENV_BIOFAX_TARGET, str(a))
    assert nr.locate_runtime_binary() == pa
    c = tmp_path / "c"
    pc = _install(real_bin, c, "debug")
    nr.set_cargo_target_dir(c)  # --cargo-target-dir beats both env vars
    assert nr.locate_runtime_binary() == pc


def test_release_preferred_over_debug_and_debug_found(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ext = tmp_path / "t"
    dbg = _install(real_bin, ext, "debug")
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, str(ext))
    assert nr.locate_runtime_binary() == dbg
    rel = _install(real_bin, ext, "release")
    assert nr.locate_runtime_binary() == rel


def test_explicit_runtime_bin_is_validated_and_never_silently_ignored(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good_target = tmp_path / "good"
    _install(real_bin, good_target)
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, str(good_target))  # a valid fallback exists...
    explicit = tmp_path / "custom_cli"
    shutil.copy2(real_bin, explicit)
    monkeypatch.setenv(nr.ENV_BIN, str(explicit))
    assert nr.locate_runtime_binary() == explicit  # valid override wins over target dirs

    monkeypatch.setenv(nr.ENV_BIN, str(tmp_path / "does_not_exist"))
    with pytest.raises(nr.NativeRuntimeUnavailable, match="does_not_exist") as ei:
        nr.locate_runtime_binary()  # ...but a broken explicit override fails closed instead of falling through
    assert nr.ENV_BIN in str(ei.value)
    st = nr.native_status()
    assert st["available"] is False and "does_not_exist" in st["detail"]

    monkeypatch.setenv(nr.ENV_BIN, str(tmp_path))  # a directory is not an executable file
    assert nr.native_status()["available"] is False
    plain = tmp_path / "plain.txt"
    plain.write_text("x")
    plain.chmod(stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv(nr.ENV_BIN, str(plain))  # non-executable
    assert nr.native_status()["available"] is False


def test_directory_named_like_the_binary_is_not_accepted(clean_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ext = tmp_path / "t"
    (ext / "release" / nr.BIN_NAME).mkdir(parents=True)
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, str(ext))
    assert nr.native_status()["available"] is False


def test_discovery_with_cwd_outside_the_repo_via_package_root_python_env_and_path(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # package-root ./target (resolved from the package location, not cwd)
    pkg_root = Path(nr.__file__).resolve().parents[2]
    built = _install(real_bin, pkg_root / "target")
    assert nr.locate_runtime_binary() == built and Path.cwd() != pkg_root
    shutil.rmtree(pkg_root / "target")
    # cwd ./target
    cwd_bin = _install(real_bin, clean_env / "target")
    assert nr.locate_runtime_binary() == cwd_bin
    shutil.rmtree(clean_env / "target")
    # active python environment bin dir
    envbin = _install(real_bin, tmp_path / "pyenv" / "bin_parent")
    moved = Path(sys.executable).parent / nr.BIN_NAME
    moved.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(envbin, moved)
    assert nr.locate_runtime_binary() == moved
    moved.unlink()
    # PATH
    pathdir = tmp_path / "pathdir"
    pathdir.mkdir()
    shutil.copy2(real_bin, pathdir / nr.BIN_NAME)
    monkeypatch.setenv("PATH", f"{pathdir}{os.pathsep}/usr/bin")
    assert nr.locate_runtime_binary() == pathdir / nr.BIN_NAME


def test_status_is_reevaluated_not_cached_after_the_binary_appears(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ext = tmp_path / "late"
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, str(ext))
    assert nr.native_status()["available"] is False
    _install(real_bin, ext)
    assert nr.native_status()["available"] is True


def test_scrubbed_env_forwards_runtime_locators_but_not_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BIOFAX_SIM_RUNTIME_BIN", "/x/bin")
    monkeypatch.setenv("BIOFAX_CARGO_TARGET_DIR", "/x/bt")
    monkeypatch.setenv("CARGO_TARGET_DIR", "/x/ct")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    env = scrubbed_env()
    assert env["BIOFAX_SIM_RUNTIME_BIN"] == "/x/bin" and env["BIOFAX_CARGO_TARGET_DIR"] == "/x/bt" and env["CARGO_TARGET_DIR"] == "/x/ct"
    assert "DEEPSEEK_API_KEY" not in env


def test_server_worker_path_resolves_the_runtime_from_env_with_foreign_cwd(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Capabilities, readiness and the run worker thread all see the external target dir; and recover once it appears."""
    from tests.support_llm import MIXED_ACID_NETWORK, ScriptedProvider
    from tests.test_live_run_pipeline import SPEC

    ext = tmp_path / "colab_target"
    monkeypatch.setenv(nr.ENV_CARGO_TARGET, str(ext))
    live = LiveConfig(provider_factory=lambda gov: ScriptedProvider(gov, [MIXED_ACID_NETWORK]))
    client = TestClient(create_app(projects_dir=tmp_path / "p", live=live))
    caps = client.get("/api/v1/capabilities").json()["live"]
    assert caps["ready"] is False and caps["reasons"][0]["code"] == "NATIVE_RUNTIME_UNAVAILABLE"
    pid = client.post("/api/v1/projects", json=SPEC).json()["project_id"]
    r = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert r.status_code == 503 and r.json()["error"] == "NATIVE_RUNTIME_UNAVAILABLE"
    _install(real_bin, ext)  # "cargo build" finishes: no restart needed
    assert client.get("/api/v1/capabilities").json()["live"]["ready"] is True
    r = client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert r.status_code == 200
    import time

    for _ in range(400):
        st = client.get(f"/api/v1/runs/{r.json()['run_id']}").json()
        if st["status"] != "RUNNING":
            break
        time.sleep(0.05)
    # the worker thread used the external binary (32-point parity ran) and then paused at the assumptions gate
    assert st["status"] == "AWAITING_ASSUMPTIONS" and st["result"]["spent_usd"] > 0


def test_cli_serve_and_run_accept_cargo_target_dir(clean_env: Path, real_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ext = tmp_path / "flag_target"
    _install(real_bin, ext)
    seen: dict = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: seen.update(kw))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
    res = CliRunner().invoke(
        cli_main,
        ["serve", "--projects-dir", str(tmp_path / "pp"), "--provider", "deepseek", "--pricing", str(REPO / "pricing.json"), "--cargo-target-dir", str(ext)],
    )
    assert res.exit_code == 0 and "native runtime: biofax_sim_runtime" in res.output and "WARNING" not in res.output
    nr.set_cargo_target_dir(None)
    res = CliRunner().invoke(cli_main, ["serve", "--projects-dir", str(tmp_path / "pp"), "--pricing", str(REPO / "pricing.json")])
    assert "NATIVE_RUNTIME_UNAVAILABLE" in res.output  # without the flag the same cwd cannot find it (fail closed)


def test_plain_workspace_cargo_build_includes_the_cli_binary() -> None:
    root = (REPO / "Cargo.toml").read_text()
    assert "default-members" not in root and "biofax_agent/sim/rust_runtime" in root  # `cargo build` builds every member
    manifest = (REPO / "biofax_agent/sim/rust_runtime/Cargo.toml").read_text()
    assert "required-features" not in manifest
    assert (REPO / "biofax_agent/sim/rust_runtime/src/bin/biofax_sim_cli.rs").exists()
