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
        res = _run([cargo, "build", "--release", "--locked", "--offline", "--target-dir", tdir], timeout=TIMEOUT_S)
        if res.returncode != 0:
            res = _run([cargo, "build", "--release", "--locked", "--target-dir", tdir], timeout=TIMEOUT_S)  # needs crates.io unless the cargo cache is warm
        if res.returncode != 0:
            sys.exit("BUILD FAILED (cargo, exit %d):\n%s" % (res.returncode, res.stderr.decode("utf-8", "replace")))
        return [os.path.join(HERE, "target", "release", "biofax_sim_standalone")]
    cxx = os.environ.get("CXX") or shutil.which("g++") or shutil.which("clang++")
    if cxx is None:
        sys.exit("SKIP: no C++20 compiler (g++ / clang++) found")
    res = _run([cxx, "-std=c++20", "-O2", "-fno-fast-math", "-ffp-contract=off", "simulator.cpp", "-o", exe], timeout=TIMEOUT_S)
    if res.returncode != 0:
        sys.exit("BUILD FAILED (%s, exit %d):\n%s" % (cxx, res.returncode, res.stderr.decode("utf-8", "replace")))
    return [exe]


def check_manifest():
    """"OK" | "FAILED" | "SKIPPED" -- a skipped integrity check is NOT a pass (see --allow-skip-integrity)."""
    try:
        import blake3
    except ImportError:
        print("manifest: SKIPPED (python 'blake3' module not installed; run `b3sum -c MANIFEST.blake3` or `pip install blake3`)")
        return "SKIPPED"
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
    return "OK" if ok else "FAILED"


def _env():
    return {"PATH": os.environ.get("PATH", ""), "OMP_NUM_THREADS": "1"}


def negative_conformance(argv):
    """The shared negative-vector corpus: every invalid request must be rejected with a typed error (never coerced)."""
    with open(os.path.join(HERE, "model_spec.json"), encoding="utf-8") as fh:
        rxn = json.load(fh)["rxn_ids"][0]
    vectors = negative_vectors(rxn)

    def run(text):
        res = subprocess.run(argv, input=text.encode("utf-8"), capture_output=True, timeout=TIMEOUT_S, cwd=HERE, env=_env())
        if res.returncode not in (0, 2):  # a crash (signal / abort / uncaught exception) is itself a contract violation
            return res.returncode, "CRASH: " + res.stderr.decode("utf-8", "replace")
        return res.returncode, res.stdout.decode("utf-8", "replace")

    errs = run_negative_vectors(vectors, run)
    print("negative vectors: %d/%d rejected as specified" % (len(vectors) - len(errs), len(vectors)))
    return errs


def main():
    allow_skip = "--allow-skip-integrity" in sys.argv[1:]
    manifest = check_manifest()
    argv = build()
    with open(os.path.join(HERE, "parity_requests.json"), encoding="utf-8") as fh:
        req = json.load(fh)
    with open(os.path.join(HERE, "parity_expected.json"), encoding="utf-8") as fh:
        exp = json.load(fh)
    res = subprocess.run(argv, input=json.dumps(req).encode("utf-8"), capture_output=True, timeout=TIMEOUT_S, cwd=HERE, env=_env())
    if res.returncode != 0:
        sys.exit("SIMULATOR FAILED (exit %d)\n--- stdout ---\n%s\n--- stderr ---\n%s" % (
            res.returncode, res.stdout.decode("utf-8", "replace"), res.stderr.decode("utf-8", "replace")))
    st = compare_batches(exp, json.loads(res.stdout.decode("utf-8")))
    print("target=%s probes=%d (in=%d, out=%d) sweep_points=%d bound_scan_cells=%d" % (
        TARGET, st["n_probe"], st["n_in_domain"], st["n_out_of_domain"], st["n_sweep_points"], st["n_bound_scan_cells"]))
    print("status %d/%d  domain %d/%d  non_finite=%d  max|dv|=%.3g (tol 1e-4)  trajectory=%.3g" % (
        st["status_match"], st["status_total"], st["domain_match"], st["domain_total"], st["non_finite"], st["max_abs_err"], st["traj_max_abs_err"]))
    neg = negative_conformance(argv)
    problems = list(st["errors"]) + neg
    passed = st["passed"] and not neg and manifest != "FAILED"
    if manifest == "SKIPPED" and not allow_skip:
        print("INTEGRITY_SKIPPED: the BLAKE3 manifest was not verified; install `blake3` (or check with b3sum) or re-run with --allow-skip-integrity")
        return 3
    if manifest == "SKIPPED":
        print("manifest: SKIPPED (explicitly allowed by --allow-skip-integrity)")
    print("PARITY " + ("PASS" if passed else "FAIL") + (": " + "; ".join(problems) if problems else ""))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
