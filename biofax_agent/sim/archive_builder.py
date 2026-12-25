"""Layer 2 bounded build driver for emitted simulator bundles: toolchain probe, process-group-killable subprocesses,
Rust / C++20 compilation, the batched multi-function parity gate, deterministic clean zips and the leak scanner.

Generated artifacts only ever run in `run_bounded_process` children (own session, SIGKILLed as a group on timeout).
Compilers get the toolchain locators (`CARGO_HOME`, `RUSTUP_HOME`, `RUSTUP_TOOLCHAIN`); simulators never do.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from biofax_agent.sandbox.limits import scrubbed_env
from biofax_agent.schemas.errors import (
    ExportLeakDetectedError,
    SimArchetypeUnsupportedError,
    SimBuildTimeoutError,
)
from biofax_agent.schemas.sim_archive import SimParityReceipt
from biofax_agent.sim import parity_compare
from biofax_agent.sim.polyglot_emitters import (
    CPP20_FLAGS,
    TARGETS,
    blake3_hex,
    bundle_content_digest,
    check_archetype_support,
    emit_bundle,
    rust_main_source,
    vendored_runtime_files,
)
from biofax_agent.storage.sealing import SealTag, seal_bytes

ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
PARITY_TIMEOUT_S = 120.0
RUST_TIMEOUT_S = 900.0
CPP_TIMEOUT_S = 300.0
ENV_CACHE = "BIOFAX_SIM_CACHE_DIR"
ENV_TIMEOUT = "BIOFAX_SIM_BUILD_TIMEOUT_S"
ProgressFn = Callable[[str, float, str], None]


def _noop(_stage: str, _pct: float, _detail: str) -> None:
    return None


# ------------------------------------------------------------------------------------------- toolchains
def _resolve_python_exe() -> str:
    exe = sys.executable
    if exe and os.path.isfile(exe) and os.access(exe, os.X_OK):
        return exe
    found = shutil.which("python3") or shutil.which("python")
    if not found:
        raise RuntimeError("no Python interpreter found to run the standalone simulator")
    return found


def _tool_version(argv: list[str]) -> str | None:
    try:
        r = subprocess.run(argv, capture_output=True, timeout=15, env=_rust_toolchain_env(), check=False)
        return (r.stdout.decode("utf-8", "replace").strip().splitlines() or [""])[0] or None
    except (OSError, subprocess.SubprocessError):
        return None


def probe_toolchains() -> dict[str, dict[str, Any]]:
    """Non-raising availability report per target (`available`, `toolchain`, `detail`)."""
    out: dict[str, dict[str, Any]] = {"python": {"available": True, "toolchain": f"python {sys.version.split()[0]}", "exe": _resolve_python_exe()}}
    cargo, rustc = shutil.which("cargo"), shutil.which("rustc")
    if cargo and rustc:
        out["rust"] = {"available": True, "toolchain": _tool_version([rustc, "--version"]) or "rustc", "exe": cargo}
    else:
        out["rust"] = {"available": False, "toolchain": None, "detail": "cargo/rustc not found on PATH"}
    cxx = os.environ.get("CXX") or shutil.which("g++") or shutil.which("clang++")
    if cxx and shutil.which(cxx) is not None:
        exe = shutil.which(cxx) or cxx
        out["cpp20"] = {"available": True, "toolchain": _tool_version([exe, "--version"]) or Path(exe).name, "exe": exe}
    else:
        out["cpp20"] = {"available": False, "toolchain": None, "detail": "no C++20 compiler (g++ / clang++) found on PATH"}
    return out


def _rust_toolchain_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Scrubbed env + the non-secret toolchain locators. Only ever handed to compilers, never to a simulator."""
    env = scrubbed_env()
    for key in ("CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(extra or {})
    return env


def cache_root() -> Path:
    base = os.environ.get(ENV_CACHE, "").strip()
    root = Path(base).expanduser() if base else Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "biofax" / "sim_build"
    root.mkdir(parents=True, exist_ok=True)
    return root


def shared_cargo_target_dir() -> Path:
    for key in ("BIOFAX_CARGO_TARGET_DIR", "CARGO_TARGET_DIR"):
        v = os.environ.get(key, "").strip()
        if v:
            return Path(v).expanduser()
    return cache_root() / "cargo_target"


def build_timeout(default: float) -> float:
    try:
        return float(os.environ.get(ENV_TIMEOUT, "")) or default
    except ValueError:
        return default


# --------------------------------------------------------------------------------------- bounded process
@dataclass
class ProcResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    seconds: float


def run_bounded_process(
    argv: list[str], *, cwd: str | Path | None = None, env: dict[str, str] | None = None, timeout_s: float = 60.0,
    stdin: bytes | None = None, label: str = "process",
) -> ProcResult:
    """Run `argv` in its own session; on timeout SIGKILL the whole process group (no orphans) and raise SimBuildTimeoutError."""
    t0 = time.monotonic()
    proc = subprocess.Popen(
        argv, cwd=str(cwd) if cwd else None, env=env if env is not None else scrubbed_env(),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(stdin, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.communicate(timeout=10)
        proc.wait()
        raise SimBuildTimeoutError(f"{label} exceeded {timeout_s:g}s and its process group was killed", timeout_s) from exc
    finally:
        if proc.poll() is None:  # pragma: no cover - defensive
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
    return ProcResult(proc.returncode, out, err, time.monotonic() - t0)


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Exclusive advisory lock (serialises builds that share a cargo target dir / stage directory across processes)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


# ------------------------------------------------------------------------------------------ parity gate
def _tail(b: bytes, n: int = 1200) -> str:
    return b.decode("utf-8", "replace")[-n:]


def run_multi_function_parity_gate(
    argv: list[str], requests: list[dict[str, Any]], expected: dict[str, Any], *, target_lang: str, cwd: str | Path | None = None,
    timeout_s: float = PARITY_TIMEOUT_S, env: dict[str, str] | None = None,
) -> SimParityReceipt:
    """ONE isolated subprocess answers the whole `batch` (32 probes + sweep_1d + bound_scan [+ trajectory]); the answers are
    compared with the in-app oracle (status, domain flag, finiteness, |dv| <= 1e-4, trajectory <= 1e-6) and sealed under 0x32."""
    payload = json.dumps({"function": "batch", "args": {"requests": requests}}).encode("utf-8")
    run_env = env if env is not None else {"PATH": os.environ.get("PATH", ""), "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                                           "PYTHONHASHSEED": "0", "LC_ALL": "C"}
    res = run_bounded_process(argv, cwd=cwd, env=run_env, timeout_s=timeout_s, stdin=payload, label=f"{target_lang} parity gate")
    if res.returncode != 0:
        raise RuntimeError(f"{target_lang} simulator exited {res.returncode}: {_tail(res.stderr or res.stdout)}")
    try:
        actual = json.loads(res.stdout.decode("utf-8"))
    except ValueError as exc:
        raise RuntimeError(f"{target_lang} simulator returned malformed JSON: {exc}") from exc
    st = parity_compare.compare_batches(expected, actual)
    if st["errors"]:
        raise RuntimeError(f"{target_lang} parity comparison errors: " + "; ".join(st["errors"][:4]))
    return SimParityReceipt(
        target_lang=target_lang, n_probe_points=st["n_probe"], n_in_domain=st["n_in_domain"], n_out_of_domain=st["n_out_of_domain"],
        n_sweep_points=st["n_sweep_points"], n_bound_scan_cells=st["n_bound_scan_cells"], max_abs_err=float(st["max_abs_err"]),
        trajectory_max_abs_err=float(st["traj_max_abs_err"]), ecm_max_abs_err=float(st["ecm_max_abs_err"]), n_trajectory=st["n_trajectory"],
        n_ecm=st["n_ecm"], mdf_max_abs_err=float(st["mdf_max_abs_err"]),
        status_match=st["status_match"], status_total=st["status_total"], domain_match=st["domain_match"], domain_total=st["domain_total"],
        non_finite_count=st["non_finite"], tolerance=parity_compare.FLUX_TOL, passed=bool(st["passed"]), functions_checked=list(st["functions"]),
    ).sealed()


def run_negative_vector_gate(
    argv: list[str], spec: dict[str, Any], *, target_lang: str, cwd: str | Path | None = None, timeout_s: float = PARITY_TIMEOUT_S,
    env: dict[str, str] | None = None,
) -> int:
    """The shared negative-vector corpus (`parity_compare.negative_vectors`) against the built target: every invalid request must
    come back as a typed error. Fail-closed: any silent coercion or crash raises and the build is FAILED. Returns the corpus size."""
    run_env = env if env is not None else {"PATH": os.environ.get("PATH", ""), "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                                           "PYTHONHASHSEED": "0", "LC_ALL": "C"}
    vectors = parity_compare.negative_vectors(spec["rxn_ids"][0])

    def run(text: str) -> tuple[int, str]:
        res = run_bounded_process(argv, cwd=cwd, env=run_env, timeout_s=timeout_s, stdin=text.encode("utf-8"), label=f"{target_lang} negative vectors")
        if res.returncode not in (0, 2):
            return res.returncode, "CRASH: " + _tail(res.stderr or res.stdout)
        return res.returncode, res.stdout.decode("utf-8", "replace")

    errs = parity_compare.run_negative_vectors(vectors, run)
    if errs:
        raise RuntimeError(f"{target_lang} negative-vector conformance failed ({len(errs)}/{len(vectors)}): " + "; ".join(errs[:4]))
    return len(vectors)


# ---------------------------------------------------------------------------------------------- zip + scan
def _safe_member(name: str) -> str:
    p = Path(name)
    if p.is_absolute() or ".." in p.parts or name.startswith("/") or "\\" in name:
        raise ExportLeakDetectedError(f"unsafe archive member path '{name}'")
    return name


def write_clean_zip(files: dict[str, bytes], dest: Path, top_dir: str) -> bytes:
    """Deterministic zip (sorted members, fixed 1980-01-01 timestamps, 0644, deflate) written atomically via temp + os.replace."""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in sorted(files):
            _safe_member(rel)
            zi = zipfile.ZipInfo(f"{top_dir}/{rel}", date_time=ZIP_EPOCH)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (stat.S_IFREG | (0o755 if rel.endswith((".sh",)) else 0o644)) << 16
            zi.create_system = 3
            zf.writestr(zi, files[rel])
    data = buf.getvalue()
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".sim_zip_", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)  # mkstemp creates 0600; a downloaded / shared archive must be world-readable like any zip
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return data


def collect_dir_files(root: Path) -> dict[str, bytes]:
    """Read a directory tree for zipping; symlinks are rejected outright (they could smuggle host files)."""
    out: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            raise ExportLeakDetectedError(f"symlink '{p.relative_to(root)}' rejected from the archive")
        if p.is_file():
            out[p.relative_to(root).as_posix()] = p.read_bytes()
    return out


_STATIC_LEAKS = (b"/home/", b"/Users/", b"/root/", b"/tmp/", b"/content/", b"file://", b"C:\\Users\\")
_SECRET_RES = (
    re.compile(rb"sk-[A-Za-z0-9_\-]{20,}"), re.compile(rb"AKIA[0-9A-Z]{16}"), re.compile(rb"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(rb"xox[baprs]-[A-Za-z0-9\-]{10,}"), re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"(?i)(api[_-]?key|secret|passwd|password|authorization)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}"),
    # environment-style provider credentials, flagged even when the value is empty or short (a bundle must never carry the variable at all)
    re.compile(rb"\b(?:DEEPSEEK|ANTHROPIC|OPENAI|GEMINI|GOOGLE|MISTRAL|COHERE|GITHUB|HF|HUGGINGFACE)_(?:API_KEY|TOKEN|ACCESS_TOKEN|AUTH_TOKEN)\s*="),
)


def find_leaks(files: dict[str, bytes], extra_forbidden: list[str] | None = None) -> list[str]:
    forbidden = [s.encode("utf-8") for s in (extra_forbidden or []) if s and len(s) > 3]
    found: list[str] = []
    for rel in sorted(files):
        data = files[rel]
        for pat in (*_STATIC_LEAKS, *forbidden):
            if pat in data:
                found.append(f"{rel}: contains host path/URI '{pat.decode('utf-8', 'replace')}'")
        for rx in _SECRET_RES:
            if rx.search(data):
                found.append(f"{rel}: matches credential pattern {rx.pattern[:24].decode('ascii', 'replace')}")
    return found


def scan_archive_for_leaks(zip_path: Path, extra_forbidden: list[str] | None = None) -> None:
    """Scan every member (text AND binary) and the member table; unlink the tainted zip and raise ExportLeakDetectedError."""
    problems: list[str] = []
    files: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for zi in zf.infolist():
                mode = zi.external_attr >> 16
                if stat.S_ISLNK(mode):
                    problems.append(f"{zi.filename}: symlink member")
                    continue
                if zi.filename.startswith("/") or ".." in Path(zi.filename).parts:
                    problems.append(f"{zi.filename}: unsafe path")
                    continue
                if not zi.is_dir():
                    files[zi.filename] = zf.read(zi)
    except zipfile.BadZipFile as exc:
        problems.append(f"unreadable zip: {exc}")
    problems += find_leaks(files, extra_forbidden)
    if problems:
        with contextlib.suppress(OSError):
            zip_path.unlink()
        raise ExportLeakDetectedError("; ".join(problems[:6]) + (f" (+{len(problems) - 6} more)" if len(problems) > 6 else ""))


# ----------------------------------------------------------------------------------------------- compile
@dataclass
class BuildOutcome:
    target_lang: str
    status: str  # READY | UNSUPPORTED_TOOLCHAIN | FAILED
    detail: str = ""
    toolchain: str | None = None
    build_seconds: float = 0.0
    content_digest: str = ""
    parity: SimParityReceipt | None = None
    zip_bytes: bytes | None = None
    zip_seal: str | None = None
    zip_name: str | None = None
    timings: dict[str, float] = field(default_factory=dict)


def _write_tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def _runtime_stage(root: Path) -> Path:
    """Stable `runtime_stage/<digest>`: the vendored runtime crate, content-addressed so cargo fingerprints stay warm."""
    vend = vendored_runtime_files()
    dig = hashlib.blake2b(b"".join(k.encode() + b"\0" + v for k, v in sorted(vend.items())), digest_size=8).hexdigest()
    dest = root / "runtime_stage" / dig
    if not (dest / ".complete").is_file():
        tmp = Path(tempfile.mkdtemp(prefix=".rt_", dir=str(root)))
        try:
            for k, v in vend.items():
                if k.startswith("vendor/biofax_sim_runtime/"):
                    p = tmp / k[len("vendor/biofax_sim_runtime/"):]
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(v)
            (tmp / ".complete").write_text("ok\n")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            os.replace(tmp, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return dest


def compile_rust_bundle(files: dict[str, bytes], *, timeout_s: float | None = None, force_rebuild: bool = False) -> tuple[Path, float, str]:
    """Build the Rust bundle in a stable `crate_stage/` (path-dependency on `runtime_stage/<digest>`) under an flock on the shared
    cargo target dir. Returns (binary, seconds, toolchain). Paths are remapped so no host path is baked into the binary."""
    tc = probe_toolchains()["rust"]
    if not tc["available"]:
        raise FileNotFoundError(tc["detail"])
    root = cache_root()
    target = shared_cargo_target_dir()
    target.mkdir(parents=True, exist_ok=True)
    timeout = timeout_s or build_timeout(RUST_TIMEOUT_S)
    t0 = time.monotonic()
    with file_lock(target / ".biofax_sim_build.lock"):
        rt = _runtime_stage(root)
        if force_rebuild:  # recompile the bundle's own crates; the expensive third-party deps stay warm
            _prune_own_artifacts(target / "biofax_sim_standalone", [], root)
        stage = root / "crate_stage"
        if stage.exists():
            shutil.rmtree(stage)
        sub = {k: v for k, v in files.items() if not k.startswith("vendor/")}
        sub["Cargo.toml"] = files["Cargo.toml"].replace(b'path = "vendor/biofax_sim_runtime"', f'path = "{rt.as_posix()}"'.encode()).replace(
            b'[workspace]\nexclude = ["vendor/biofax_sim_runtime"]', b"[workspace]")
        _write_tree(stage, sub)
        env = _rust_toolchain_env({
            "CARGO_TARGET_DIR": str(target / "biofax_sim_standalone"),
            "CARGO_INCREMENTAL": "0",
            "RUSTFLAGS": f"--remap-path-prefix={stage}=/biofax_sim_standalone --remap-path-prefix={rt}=/biofax_sim_runtime"
                         f" --remap-path-prefix={Path.home()}=/cargo_home",
        })
        base = [tc["exe"], "build", "--release", "--locked", "--manifest-path", str(stage / "Cargo.toml")]
        res = run_bounded_process([*base, "--offline"], cwd=stage, env=env, timeout_s=timeout, label="cargo build")
        if res.returncode != 0:
            res = run_bounded_process(base, cwd=stage, env=env, timeout_s=timeout, label="cargo build")
        if res.returncode != 0:
            raise RuntimeError("cargo build failed: " + _tail(res.stderr, 2500))
        exe = target / "biofax_sim_standalone" / "release" / "biofax_sim_standalone"
        if not exe.is_file():
            raise RuntimeError("cargo build produced no binary")
        # copy so a later build cannot replace the binary a parity run is using
        run_dir = Path(tempfile.mkdtemp(prefix="rust_sim_", dir=str(root)))
        out = run_dir / "biofax_sim_standalone"
        try:
            shutil.copy2(exe, out)
        except BaseException:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise
    return out, time.monotonic() - t0, str(tc["toolchain"])


CPP20_STAGED_FILES = ("simulator.cpp", "model_data.hpp", "biofax_math.hpp")  # explicit allow-list of what the C++20 build may see


def compile_cpp20_bundle(files: dict[str, bytes], *, timeout_s: float | None = None) -> tuple[Path, float, str]:
    tc = probe_toolchains()["cpp20"]
    if not tc["available"]:
        raise FileNotFoundError(tc["detail"])
    root = cache_root()
    stage = Path(tempfile.mkdtemp(prefix="cpp_sim_", dir=str(root)))
    try:  # a failed / timed-out / interrupted build must never leak its staging directory
        _write_tree(stage, {k: v for k, v in files.items() if k in CPP20_STAGED_FILES})
        exe = stage / "biofax_sim_standalone"
        t0 = time.monotonic()
        argv = [tc["exe"], *CPP20_FLAGS, f"-ffile-prefix-map={stage}=.", "simulator.cpp", "-o", str(exe)]
        res = run_bounded_process(argv, cwd=stage, env=_rust_toolchain_env(), timeout_s=timeout_s or build_timeout(CPP_TIMEOUT_S), label="c++ build")
        if res.returncode != 0:
            raise RuntimeError("C++20 build failed: " + _tail(res.stderr, 2500))
        return exe, time.monotonic() - t0, str(tc["toolchain"])
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _python_argv(files: dict[str, bytes]) -> tuple[list[str], Path]:
    d = Path(tempfile.mkdtemp(prefix="py_sim_", dir=str(cache_root())))
    _write_tree(d, files)
    return [_resolve_python_exe(), "-E", "-s", "-B", str(d / "simulator.py")], d


def build_target(
    target: str, spec: dict[str, Any], requests: list[dict[str, Any]], expected: dict[str, Any], *, dest_zip: Path | None = None,
    progress: ProgressFn = _noop, forbidden_paths: list[str] | None = None, timeout_s: float | None = None, force_rebuild: bool = False,
) -> BuildOutcome:
    """emit -> (compile) -> 32-point parity gate -> clean zip -> leak scan -> seal. Fail-closed on unsupported archetypes."""
    if target not in TARGETS:
        raise ValueError(f"unknown target '{target}'")
    check_archetype_support(spec.get("archetypes", []), target, len(spec["rxn_ids"]))
    t_all = time.monotonic()
    out = BuildOutcome(target_lang=target, status="FAILED", content_digest="")
    tmp_dirs: list[Path] = []
    try:
        progress("emit", 0.05, f"emitting deterministic {target} sources")
        try:
            files = emit_bundle(target, spec, requests, expected)
        except (OSError, ValueError, KeyError) as exc:  # e.g. runtime sources missing from an install: a typed FAILED outcome, never a raw 500
            out.status, out.detail = "FAILED", f"emit failed ({type(exc).__name__}): {exc}"
            return out
        out.content_digest = bundle_content_digest(files)
        if target == "python":
            argv, d = _python_argv(files)
            tmp_dirs.append(d)
            out.toolchain = probe_toolchains()["python"]["toolchain"]
            cwd: Path = d
        else:
            tc = probe_toolchains()[target]
            if not tc["available"]:
                out.status, out.detail = "UNSUPPORTED_TOOLCHAIN", str(tc["detail"])
                return out
            progress("compile", 0.2, f"compiling {target} standalone simulator")
            if target == "rust":
                exe, secs, toolchain = compile_rust_bundle(files, timeout_s=timeout_s, force_rebuild=force_rebuild)
            else:
                exe, secs, toolchain = compile_cpp20_bundle(files, timeout_s=timeout_s)
            tmp_dirs.append(exe.parent)
            out.timings["compile_s"] = secs
            out.toolchain = toolchain
            argv, cwd = [str(exe)], exe.parent
        progress("parity", 0.7, "running the 32-point differential parity gate in an isolated subprocess")
        t_par = time.monotonic()
        out.parity = run_multi_function_parity_gate(argv, requests, expected, target_lang=target, cwd=cwd, timeout_s=timeout_s or PARITY_TIMEOUT_S)
        out.timings["parity_s"] = time.monotonic() - t_par
        if out.parity.passed:
            progress("negative", 0.82, "running the negative-vector conformance corpus (strict argument contract)")
            run_negative_vector_gate(argv, spec, target_lang=target, cwd=cwd, timeout_s=timeout_s or PARITY_TIMEOUT_S)
        if not out.parity.passed:
            out.status, out.detail = "FAILED", f"parity gate failed: max|dv|={out.parity.max_abs_err:.3g}, status {out.parity.status_match}/{out.parity.status_total}"
            return out
        progress("zip", 0.9, "writing clean deterministic zip and scanning for leaks")
        name = f"sim_{target}.zip"
        zip_path = dest_zip or (Path(tempfile.mkdtemp(prefix="sim_zip_", dir=str(cache_root()))) / name)
        data = write_clean_zip(files, zip_path, f"biofax_sim_{target}")
        scan_archive_for_leaks(zip_path, [*(forbidden_paths or []), str(cache_root())])
        out.zip_bytes, out.zip_name = data, name
        out.zip_seal = seal_bytes(SealTag.SIM_EXPORT_BUNDLE, data)
        out.status = "READY"
        return out
    except FileNotFoundError as exc:
        out.status, out.detail = "UNSUPPORTED_TOOLCHAIN", str(exc)
        return out
    finally:
        out.build_seconds = time.monotonic() - t_all
        for d in tmp_dirs:
            shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------------------------------------- cache gc
TEMP_PREFIXES = ("rust_sim_", "cpp_sim_", "py_sim_", "sim_zip_", ".rt_")
TEMP_MAX_AGE_S = 600.0


def _dir_bytes(p: Path) -> int:
    total = 0
    for root, _dirs, names in os.walk(p, followlinks=False):
        for n in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, n)).st_size
    return total


_OWN_ARTIFACT_GLOBS = (
    "release/biofax_sim_standalone", "release/deps/biofax_sim_standalone*", "release/deps/libbiofax_sim_runtime*",
    "release/.fingerprint/biofax_sim_standalone-*", "release/.fingerprint/biofax_sim_runtime-*", "release/incremental",
)


def _prune_own_artifacts(standalone: Path, removed: list[str], root: Path) -> None:
    """Drop only the bundle's own compiled crates (standalone bin + runtime rlib + fingerprints); `release/deps/<third-party>` stays."""
    for pat in _OWN_ARTIFACT_GLOBS:
        for p in standalone.glob(pat):
            try:
                shutil.rmtree(p) if p.is_dir() else p.unlink()
                removed.append(f"<target>/{p.relative_to(standalone).as_posix()}")
            except OSError:
                continue


def gc_build_cache(max_cache_mb: float = 512.0, *, now: float | None = None) -> dict[str, Any]:
    """Prune stale simulator build stages/caches under the same flock the builders use, so an active build is never corrupted.

    Only ever touches `cache_root()` children and `<cargo target>/biofax_sim_standalone`; the shared `biofax_sim_cli` binary, project
    workspaces and their sealed `sim_archive/*.zip` files are never removed. Order: stale temp dirs -> superseded runtime stages ->
    crate stage -> the bundle's own compiled crates (third-party deps stay warm) -> the whole standalone target dir (cold rebuild, last resort).
    """
    root = cache_root()
    target = shared_cargo_target_dir()
    standalone = target / "biofax_sim_standalone"
    clock = now if now is not None else time.time()
    removed: list[str] = []

    def size_mb() -> float:
        return (_dir_bytes(root) + (_dir_bytes(standalone) if not str(standalone).startswith(str(root)) else 0)) / 1048576.0

    before = size_mb()

    def rm(path: Path) -> None:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(str(path.relative_to(root)) if str(path).startswith(str(root)) else f"<target>/{path.name}")

    target.mkdir(parents=True, exist_ok=True)
    with file_lock(root / ".gc.lock"), file_lock(target / ".biofax_sim_build.lock"):
        for child in sorted(root.iterdir()):
            if child.is_dir() and child.name.startswith(TEMP_PREFIXES) and clock - child.stat().st_mtime > TEMP_MAX_AGE_S:
                rm(child)
        stages = sorted((root / "runtime_stage").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True) if (root / "runtime_stage").is_dir() else []
        for old in stages[1:]:
            rm(old)
        if size_mb() > max_cache_mb:
            rm(root / "crate_stage")
        if size_mb() > max_cache_mb:
            _prune_own_artifacts(standalone, removed, root)  # cheap to rebuild; keeps the expensive third-party deps warm
        if size_mb() > max_cache_mb:
            rm(standalone)  # last resort: the next Rust compile is cold
        if size_mb() > max_cache_mb:
            rm(root / "runtime_stage")
    after = size_mb()
    return {"cache_root": str(root), "before_mb": round(before, 1), "after_mb": round(after, 1), "max_cache_mb": max_cache_mb, "removed": removed,
            "within_budget": after <= max_cache_mb}


__all__ = [
    "BuildOutcome", "ProcResult", "SimArchetypeUnsupportedError", "build_target", "cache_root", "collect_dir_files", "compile_cpp20_bundle",
    "compile_rust_bundle", "file_lock", "find_leaks", "gc_build_cache", "probe_toolchains", "run_bounded_process", "run_multi_function_parity_gate", "run_negative_vector_gate",
    "scan_archive_for_leaks", "shared_cargo_target_dir", "write_clean_zip", "blake3_hex", "rust_main_source",
]
