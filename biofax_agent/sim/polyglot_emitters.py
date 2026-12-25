"""Layer 2 deterministic emitters for standalone `python`, `rust` and `cpp20` simulators + the fail-closed archetype matrix.

Every bundle is a `dict[relative path -> bytes]` that is byte-for-byte reproducible from (model spec, parity set):
no timestamps, no host paths, sorted JSON. Each bundle ships `model_spec.json`, a parity request/expectation pair,
`verify_parity.py` (stdlib only), a README and a plain-BLAKE3 `MANIFEST.blake3` (checkable with `b3sum -c`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import blake3

from biofax_agent.schemas.errors import SimArchetypeUnsupportedError
from biofax_agent.sim import parity_compare, portable_math, sim_core
from biofax_agent.sim.archive_runtime import model_spec_bytes

TEMPLATES = Path(__file__).resolve().parent / "templates"
RUNTIME_CRATE = Path(__file__).resolve().parent / "rust_runtime"  # packaged with the wheel (setuptools package-data), also a cargo workspace member
CPP20_MAX_REACTIONS = 128
TARGETS = ("python", "rust", "cpp20")

SUPPORTED = "SUPPORTED"
# archetype -> target -> SUPPORTED | FAIL_CLOSED:<reason>.  ALGEBRAIC_CLOSURE .. EXACT_RATIONAL_CONSERVATION, CONIC_LP_FLUX and
# PARAM_SWEEP are all served by the LP-based 7-function ABI; ODE_PDE adds `trajectory` and CONVEX_ECM_ALLOCATION adds the
# `ecm` block of `probe` (Python/Rust only).
ARCHETYPE_TARGET_SUPPORT: dict[str, dict[str, str]] = {
    "ALGEBRAIC_CLOSURE": {"python": SUPPORTED, "rust": SUPPORTED, "cpp20": SUPPORTED},
    "PARAM_SWEEP": {"python": SUPPORTED, "rust": SUPPORTED, "cpp20": SUPPORTED},
    "ODE_PDE": {"python": SUPPORTED, "rust": SUPPORTED, "cpp20": SUPPORTED},
    "FIXED_POINT": {"python": SUPPORTED, "rust": SUPPORTED, "cpp20": SUPPORTED},
    "MONTE_CARLO": {"python": SUPPORTED, "rust": SUPPORTED, "cpp20": SUPPORTED},
    "EXACT_RATIONAL_CONSERVATION": {"python": SUPPORTED, "rust": SUPPORTED, "cpp20": SUPPORTED},
    "CONIC_LP_FLUX": {"python": SUPPORTED, "rust": SUPPORTED, "cpp20": SUPPORTED},
    "MILP_THERMO_LOOPLESS": {
        "python": "FAIL_CLOSED:no bundled SCIP/VIPR exact MILP solver",
        "rust": "FAIL_CLOSED:no MILP branch-and-bound in the runtime",
        "cpp20": "FAIL_CLOSED:no MILP solver in the zero-dependency C++20 target",
    },
    "CONVEX_ECM_ALLOCATION": {
        "python": SUPPORTED,
        "rust": SUPPORTED,
        "cpp20": "FAIL_CLOSED:the zero-dependency C++20 target omits the enzyme-cost / osmotic evaluation",
    },
    "CHEMO_GRAPH_RULE_CHECK": {
        "python": "FAIL_CLOSED:no native RDKit SMARTS engine in a standalone archive",
        "rust": "FAIL_CLOSED:no RDKit SMARTS engine",
        "cpp20": "FAIL_CLOSED:no RDKit SMARTS engine",
    },
}


def check_archetype_support(archetypes: list[str] | tuple[str, ...], target_lang: str, n_reactions: int | None = None) -> None:
    """Fail closed (`SimArchetypeUnsupportedError` -> HTTP 422) instead of emitting a degraded approximation."""
    if target_lang not in TARGETS:
        raise ValueError(f"Unknown simulator language '{target_lang}'")
    bad: list[str] = []
    for a in archetypes:
        verdict = ARCHETYPE_TARGET_SUPPORT.get(a, {}).get(target_lang, "FAIL_CLOSED:archetype not in the support matrix")
        if verdict != SUPPORTED:
            bad.append(f"{a} ({verdict.split(':', 1)[1]})")
    if target_lang == "cpp20" and n_reactions is not None and n_reactions > CPP20_MAX_REACTIONS:
        bad.append(f"{n_reactions} reactions exceeds the {CPP20_MAX_REACTIONS}-reaction limit of the dense two-phase simplex")
    if bad:
        raise SimArchetypeUnsupportedError(
            f"{target_lang} standalone simulator unavailable: " + "; ".join(bad), target=target_lang, archetypes=tuple(archetypes)
        )


def support_matrix_for(archetypes: list[str], n_reactions: int) -> dict[str, str | None]:
    """target -> None when emittable, else the fail-closed reason (shown in the UI as UNSUPPORTED_ARCHETYPE)."""
    out: dict[str, str | None] = {}
    for t in TARGETS:
        try:
            check_archetype_support(archetypes, t, n_reactions)
            out[t] = None
        except SimArchetypeUnsupportedError as exc:
            out[t] = exc.detail
    return out


# ----------------------------------------------------------------------------------------------- helpers
def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, sort_keys=True, indent=1, allow_nan=False) + "\n").encode("utf-8")


def blake3_hex(data: bytes) -> str:
    return blake3.blake3(data).hexdigest()


def manifest_blake3(files: dict[str, bytes]) -> bytes:
    lines = [f"{blake3_hex(files[p])}  {p}" for p in sorted(files) if p != "MANIFEST.blake3"]
    return ("\n".join(lines) + "\n").encode("utf-8")


def bundle_content_digest(files: dict[str, bytes]) -> str:
    h = blake3.blake3()
    for p in sorted(files):
        h.update(p.encode("utf-8") + b"\0" + blake3_hex(files[p]).encode("ascii") + b"\n")
    return h.hexdigest()


def _common_files(spec: dict[str, Any], requests: list[dict[str, Any]], expected: dict[str, Any], target: str) -> dict[str, bytes]:
    verify = parity_compare.__file__ and Path(parity_compare.__file__).read_text(encoding="utf-8")
    driver = (TEMPLATES / "verify_parity_driver.py").read_text(encoding="utf-8").replace("@@TARGET@@", target)
    return {
        "model_spec.json": model_spec_bytes(spec),
        "parity_requests.json": _json_bytes({"function": "batch", "args": {"requests": requests}}),
        "parity_expected.json": _json_bytes(expected),
        "verify_parity.py": (str(verify) + "\n\n" + driver).encode("utf-8"),
    }


_README = """# Biofax verified simulator ({target_title})

Standalone, deterministic multi-function simulator of a **cryptographically sealed Biofax-Agent model**
(`biofax.sim_archive.v1`). It answers the same JSON requests as the in-app Simulator Workbench, offline, with zero LLM tokens.

* BioIR seal (BLAKE3 0x01): `{bioir_seal}`
* INIT_LOCK seal (BLAKE3 0x07): `{init_lock_seal}`
* Certified domain: glucose_uptake in [0, {uptake_max:g}] mmol/gDW/h, mu_min >= {mu_min:g} 1/h, no widened sealed reaction bound.
  Any request outside it is still answered but is flagged `"domain_status": "OUT_OF_CERTIFIED_DOMAIN"` with the violated bounds.
* Active archetypes: {archetypes}

## Run

{run_instructions}

Request: `{{"function": "probe", "args": {{"glucose_uptake": 8.0, "mu_min": 0.2}}}}` on stdin, response JSON on stdout.
Functions: `info`, `probe`, `sweep_1d`, `sweep_2d`, `sensitivity`, `bound_scan`, `trajectory` (ODE_PDE only), `pareto_query`, `batch`.

## Verify (clean room)

```
python3 verify_parity.py
```

runs the 32 SplitMix64 probe points (26 in-domain + 6 out-of-domain), a 7-point 1D sweep and a bound scan through this
simulator and compares them with the sealed in-app oracle (status, domain flag, finite values, |dv| <= 1e-4).
`MANIFEST.blake3` lists the plain BLAKE3 digest of every file (`b3sum -c MANIFEST.blake3`).

Scope: a probe or sweep is evidence about the LP model sealed in this archive, not a new certification.
"""

_RUN = {
    "python": "```\npython3 -E -s -B simulator.py < request.json     # needs numpy and scipy\n```",
    "rust": (
        "```\ncargo build --release --locked        # pinned by the bundled runtime-only Cargo.lock\n./target/release/biofax_sim_standalone < request.json\n```\n\n"
        "**Network:** the `biofax_sim_runtime` crate is vendored (`vendor/`), but its ~40 third-party dependencies (clarabel, serde_json, ...) are "
        "fetched from **crates.io** on the first build; a warm `~/.cargo` registry cache is enough for `--offline`. For an air-gapped machine run "
        "`cargo vendor` once on a connected one and point `.cargo/config.toml` at it. No path outside this directory is read."
    ),
    "cpp20": "```\ng++ -std=c++20 -O2 -fno-fast-math -ffp-contract=off simulator.cpp -o biofax_sim_standalone\n./biofax_sim_standalone < request.json\n```",
}
_TITLE = {"python": "Python", "rust": "Rust", "cpp20": "C++20"}


def _readme(spec: dict[str, Any], target: str) -> bytes:
    lock = spec["lock"]
    return _README.format(
        target_title=_TITLE[target], bioir_seal=spec.get("bioir_seal"), init_lock_seal=spec.get("init_lock_seal"),
        uptake_max=float(lock["uptake_max"]), mu_min=float(lock["mu_min"]), archetypes=", ".join(spec.get("archetypes", [])) or "none",
        run_instructions=_RUN[target],
    ).encode("utf-8")


def _finish(files: dict[str, bytes], spec: dict[str, Any], target: str) -> dict[str, bytes]:
    files["README.md"] = _readme(spec, target)
    files["MANIFEST.blake3"] = manifest_blake3(files)
    return files


# ------------------------------------------------------------------------------------------------ python
def emit_python_bundle(spec: dict[str, Any], requests: list[dict[str, Any]], expected: dict[str, Any]) -> dict[str, bytes]:
    check_archetype_support(spec.get("archetypes", []), "python", len(spec["rxn_ids"]))
    files = _common_files(spec, requests, expected, "python")
    files["biofax_sim_core.py"] = Path(sim_core.__file__).read_bytes()
    files["biofax_portable_math.py"] = Path(portable_math.__file__).read_bytes()
    files["simulator.py"] = (
        '"""Standalone Biofax verified simulator (python target): JSON request on stdin -> JSON response on stdout."""\n'
        "import json\nimport os\nimport sys\n\n"
        "HERE = os.path.dirname(os.path.abspath(__file__))\nsys.path.insert(0, HERE)\n\n"
        "import biofax_sim_core as core  # noqa: E402\n\n\n"
        "def main():\n"
        '    with open(os.path.join(HERE, "model_spec.json"), encoding="utf-8") as fh:\n'
        "        spec = json.load(fh)\n"
        "    return core.run_stdio(spec)\n\n\n"
        'if __name__ == "__main__":\n    sys.exit(main())\n'
    ).encode("utf-8")
    return _finish(files, spec, "python")


# -------------------------------------------------------------------------------------------------- rust
_emitter_version_memo: list[str] = []


def emitter_version() -> str:
    """Digest of every file that shapes an emitted bundle (shared numerics, comparison gate, emitter, templates, Rust runtime sources).
    Part of the compile cache key: any emitter / runtime change invalidates previously built targets."""
    if _emitter_version_memo:
        return _emitter_version_memo[0]
    h = blake3.blake3()
    paths = [Path(sim_core.__file__), Path(portable_math.__file__), Path(parity_compare.__file__), Path(__file__), *sorted(TEMPLATES.glob("*"))]
    try:
        root = runtime_crate_dir()
        paths += [root / "Cargo.toml", *sorted((root / "src").glob("*.rs"))]
    except FileNotFoundError:
        pass
    for p in paths:
        h.update(p.name.encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
    _emitter_version_memo.append(h.hexdigest()[:32])
    return _emitter_version_memo[0]


def runtime_crate_dir() -> Path:
    """The `biofax_sim_runtime` crate shipped inside the installed package (no dependence on a repo checkout)."""
    if not (RUNTIME_CRATE / "Cargo.toml").is_file():
        raise FileNotFoundError("biofax_sim_runtime sources are missing from the installed biofax_agent package (cannot vendor the Rust runtime)")
    return RUNTIME_CRATE


def runtime_source_names() -> list[str]:
    """Library sources of the runtime crate: every top-level `src/*.rs` (the `bin/` helper CLI is not part of a bundle)."""
    return sorted(p.name for p in (runtime_crate_dir() / "src").glob("*.rs"))


def vendored_runtime_files() -> dict[str, bytes]:
    """The `biofax_sim_runtime` library sources (no binaries) keyed by their path inside a bundle, plus the pruned runtime-only
    `Cargo.lock` (`templates/standalone_rust.Cargo.lock`: no monorepo / `biofax_hypo_native` entries) so `cargo build --locked` works."""
    root = runtime_crate_dir()
    out = {"vendor/biofax_sim_runtime/Cargo.toml": (root / "Cargo.toml").read_bytes()}
    for name in runtime_source_names():
        out[f"vendor/biofax_sim_runtime/src/{name}"] = (root / "src" / name).read_bytes()
    out["Cargo.lock"] = (TEMPLATES / "standalone_rust.Cargo.lock").read_bytes()
    return out


_RUST_CARGO = """[package]
name = "biofax_sim_standalone"
version = "0.1.0"
edition = "2021"
publish = false

[[bin]]
name = "biofax_sim_standalone"
path = "src/main.rs"

[dependencies]
biofax_sim_runtime = { path = "vendor/biofax_sim_runtime" }
serde_json = { version = "1.0", features = ["float_roundtrip"] }

[profile.release]
opt-level = 3

[workspace]
exclude = ["vendor/biofax_sim_runtime"]
"""


def rust_main_source() -> bytes:
    return (TEMPLATES / "standalone_main.rs").read_bytes()


def emit_rust_bundle(spec: dict[str, Any], requests: list[dict[str, Any]], expected: dict[str, Any]) -> dict[str, bytes]:
    check_archetype_support(spec.get("archetypes", []), "rust", len(spec["rxn_ids"]))
    files = _common_files(spec, requests, expected, "rust")
    files.update(vendored_runtime_files())
    files["Cargo.toml"] = _RUST_CARGO.encode("utf-8")
    files["src/main.rs"] = rust_main_source()
    return _finish(files, spec, "rust")


# ------------------------------------------------------------------------------------------------- cpp20
CPP20_FLAGS = ("-std=c++20", "-O2", "-fno-fast-math", "-ffp-contract=off")


def model_data_hpp(spec: dict[str, Any]) -> bytes:
    body = model_spec_bytes(spec).decode("utf-8")
    if ')BFXSPEC"' in body:
        raise ValueError("model spec collides with the raw-string delimiter")
    return ('#pragma once\n// Generated from model_spec.json (do not edit).\nstatic const char* const BIOFAX_MODEL_SPEC_JSON = R"BFXSPEC(' + body + ')BFXSPEC";\n').encode("utf-8")


def emit_cpp20_bundle(spec: dict[str, Any], requests: list[dict[str, Any]], expected: dict[str, Any]) -> dict[str, bytes]:
    check_archetype_support(spec.get("archetypes", []), "cpp20", len(spec["rxn_ids"]))
    files = _common_files(spec, requests, expected, "cpp20")
    files["simulator.cpp"] = (TEMPLATES / "standalone_sim.cpp").read_bytes()
    files["biofax_math.hpp"] = (TEMPLATES / "biofax_math.hpp").read_bytes()
    files["model_data.hpp"] = model_data_hpp(spec)
    return _finish(files, spec, "cpp20")


def emit_bundle(target: str, spec: dict[str, Any], requests: list[dict[str, Any]], expected: dict[str, Any]) -> dict[str, bytes]:
    return {"python": emit_python_bundle, "rust": emit_rust_bundle, "cpp20": emit_cpp20_bundle}[target](spec, requests, expected)
