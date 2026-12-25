import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = "@@TARGET@@"
TIMEOUT_S = 900


def _run(cmd, **kw):
    return subprocess.run(cmd, cwd=HERE, capture_output=True, **kw)


def build():
    """Return the argv that runs the simulator (building it first for rust / cpp20)."""
    if TARGET == "python":
        return [sys.executable, "-E", "-s", "-B", os.path.join(HERE, "simulator.py")]
    exe = os.path.join(HERE, "biofax_sim_standalone")
    if TARGET == "rust":
        cargo = shutil.which("cargo")
        if cargo is None:
            sys.exit("SKIP: cargo not found (needed to build the rust simulator)")
        tdir = os.path.join(HERE, "target")  # explicit, so a user-level CARGO_TARGET_DIR cannot redirect the binary
        res = _run([cargo, "build", "--release", "--offline", "--target-dir", tdir], timeout=TIMEOUT_S)
        if res.returncode != 0:
            res = _run([cargo, "build", "--release", "--target-dir", tdir], timeout=TIMEOUT_S)
        if res.returncode != 0:
            sys.exit("BUILD FAILED:\n" + res.stderr.decode("utf-8", "replace")[-2000:])
        return [os.path.join(HERE, "target", "release", "biofax_sim_standalone")]
    cxx = os.environ.get("CXX") or shutil.which("g++") or shutil.which("clang++")
    if cxx is None:
        sys.exit("SKIP: no C++20 compiler (g++ / clang++) found")
    res = _run([cxx, "-std=c++20", "-O2", "-fno-fast-math", "-ffp-contract=off", "simulator.cpp", "-o", exe], timeout=TIMEOUT_S)
    if res.returncode != 0:
        sys.exit("BUILD FAILED:\n" + res.stderr.decode("utf-8", "replace")[-2000:])
    return [exe]


def check_manifest():
    try:
        import blake3
    except ImportError:
        print("manifest: SKIPPED (python 'blake3' module not installed; use `b3sum -c MANIFEST.blake3`)")
        return True
    ok = True
    with open(os.path.join(HERE, "MANIFEST.blake3"), encoding="utf-8") as fh:
        for line in fh:
            digest, _, rel = line.rstrip("\n").partition("  ")
            if not rel:
                continue
            with open(os.path.join(HERE, rel), "rb") as f:
                if blake3.blake3(f.read()).hexdigest() != digest:
                    print("manifest: MISMATCH " + rel)
                    ok = False
    print("manifest: " + ("OK" if ok else "FAILED"))
    return ok


def main():
    manifest_ok = check_manifest()
    argv = build()
    with open(os.path.join(HERE, "parity_requests.json"), encoding="utf-8") as fh:
        req = json.load(fh)
    with open(os.path.join(HERE, "parity_expected.json"), encoding="utf-8") as fh:
        exp = json.load(fh)
    res = subprocess.run(argv, input=json.dumps(req).encode("utf-8"), capture_output=True, timeout=TIMEOUT_S, cwd=HERE,
                         env={"PATH": os.environ.get("PATH", ""), "OMP_NUM_THREADS": "1"})
    if res.returncode != 0:
        sys.exit("SIMULATOR FAILED (exit %d): %s" % (res.returncode, res.stdout.decode("utf-8", "replace")[:400]))
    st = compare_batches(exp, json.loads(res.stdout.decode("utf-8")))
    print("target=%s probes=%d (in=%d, out=%d) sweep_points=%d bound_scan_cells=%d" % (
        TARGET, st["n_probe"], st["n_in_domain"], st["n_out_of_domain"], st["n_sweep_points"], st["n_bound_scan_cells"]))
    print("status %d/%d  domain %d/%d  non_finite=%d  max|dv|=%.3g (tol 1e-4)  trajectory=%.3g" % (
        st["status_match"], st["status_total"], st["domain_match"], st["domain_total"], st["non_finite"], st["max_abs_err"], st["traj_max_abs_err"]))
    passed = st["passed"] and manifest_ok
    print("PARITY " + ("PASS" if passed else "FAIL") + (": " + "; ".join(st["errors"]) if st["errors"] else ""))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
