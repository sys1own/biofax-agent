# Verified Multi-Function Numerical Simulator Archiving Specification (`biofax.sim_archive.v1`)

> **Status:** Prototype-Verified Specification (validated on isolated temporary clone of `sys1own/biofax-agent@b0bfc33` alongside audits of `sys1own/invar-agent@5a7cfb2` and `sys1own/artifax-agent@c31a193`).
> **Frozen Core Invariant:** `biofax_agent/hypo_verify/` is **untouched** (`FROZEN_CORE.lock` Merkle BLAKE3 verified 100%).
> **Target Schema:** `biofax.sim_archive.v1` | **BLAKE3 Domain Tags:** `0x30–0x34` (zero collision with existing `0x01–0x24`).

> **Implementation status (reconciled with `origin/main` @ `2002eb1` before this work; all 5 milestones landed).** The sections below are the
> original prototype-verified design. Where the shipped code differs, **Section 9 (Reconciliation with HEAD)** is authoritative; the prose
> above it has been left intact so the design rationale stays reviewable.

---

## 1. Executive Decision & Empirical Benchmark Evidence

### 1.1 Recommendation: **Option C — Two-Tier Hybrid Archival**

We recommend **Option C (Two-Tier Hybrid Archival)** as the default architecture for `biofax-agent`:

1. **Tier 1 (Automatic on Certified Completion, `< 2s` SLA):**
   - Immediately upon any certified feasible run passing offline BLAKE3 `audit_workspace()`, seal an immutable `sim_archive/SIM_ARCHIVE_MANIFEST.json` (`0x30`) binding `BioIR` (`0x01`), `SystemModelIR` (`0x02`), `INIT_LOCK` (`0x07`), `PATHWAY_DOSSIER.md` (`0x16`), `DATA_PACKS.lock` (`0x24`), and `assumptions_ledger` digest to the already-compiled `biofax_sim_cli` runtime.
   - Emit and 32-point parity-verify (in a single batched isolated Python subprocess `-E -s -B`) the pure-Python multi-function simulator package (`sim_archive/python/` + deterministic leak-scanned `sim_archive/sim_python.zip`).
   - Result: every certified project is **immediately runnable** in the UI (`30–142 ms` per operation, zero LLM tokens) and immediately downloadable as a verified Python `.zip` archive in **`1.15 s`** (`37.5 KiB` disk, `188.1 MiB` peak RSS).
2. **Tier 2 (On-Demand + Opt-In Bounded Background Queue):**
   - Compile standalone portable **Rust** (`sim_rust.zip`, vendoring `biofax_sim_runtime`) and **C++20** (`sim_cpp20.zip`, zero external solver dependencies) archives on demand via `/api/v1/projects/{id}/simulator/compile` or via an opt-in server flag `--auto-compile-sim none|python|all` (default `python`).
   - All Tier-2 builds run through a **bounded worker queue** (`max_workers=1` default), a **`flock`-serialized shared `CARGO_TARGET_DIR`** with stable `runtime_stage/` + `crate_stage/` paths, explicit killable wall-clock timeouts (`os.killpg(..., SIGKILL)`), crash-resumable SQLite WAL job state (`sim_compile_jobs`), and SSE v2.0 progress streaming.

### 1.2 Measured Benchmark Results (Isolated Clone, 4 vCPU Intel Xeon @ 2.0 GHz, 15 GiB RAM, Ubuntu 24.04)

Host toolchain probed directly on the test environment:
- Python `3.12.16` | `biofax_sim_runtime 0.1.0` (`biofax_sim_cli` release binary: `953 KiB`)
- `cargo 1.100.0` / `rustc 1.100.0` | `g++ 13.3.0` | `clang++ 18.1.3`

| Workload / Metric | Wall Time | Peak Tree RSS | Disk Footprint | 32-Pt Parity `max |Δ|` |
|---|---:|---:|---:|---:|
| Cold `biofax_sim_cli` release build (baseline workspace) | `20.20 s` | `789.4 MiB` | `126 MiB` (`target/`) / `953 KiB` bin | — |
| **Tier-1 Auto-Seal** (unbatched 34× Python spawns — *rejected*) | `23.15 s` | `190.1 MiB` | `37.2 KiB` | `0.0` |
| **Tier-1 Auto-Seal (batched 1× isolated Python subprocess)** | **`1.15 s`** | **`188.1 MiB`** | **`37.5 KiB`** (`6.3 KiB` zip) | **`0.0`** |
| In-app `probe` (`biofax_sim_cli:clarabel` + HiGHS + MDF) | `30.2 ms` | — | `0 B` | `0.0` |
| In-app `sensitivity` (4-point finite diff + MDF shadow prices) | `39.7 ms` | — | `0 B` | `0.0` |
| In-app `sweep_2d` (5×5 = 25 points, single native batch) | `98.7 ms` | — | `0 B` | `0.0` |
| In-app `sweep_1d` (25 points, single native batch) | `99.3 ms` | — | `0 B` | `0.0` |
| In-app `bound_scan` (all active internal rxns × 3 levels) | `141.9 ms` | — | `0 B` | `0.0` |
| **Tier-2 Rust** cold first build (shared `CARGO_TARGET_DIR`) | `16.70 s` | `889.7 MiB` | `124.6 MiB` shared + `20.5 KiB` zip | `0.0` |
| **Tier-2 Rust** warm new project (naive ephemeral dir — *rejected*) | `17.03 s` | `863.5 MiB` | `124.5 MiB` | `0.0` |
| **Tier-2 Rust** warm new project (**stable `runtime_stage` + `crate_stage`**) | **`2.01 s`** | **`260.9 MiB`** | **`+20.5 KiB` zip** | **`0.0`** |
| **Tier-2 Rust** cached hit (digest + BLAKE3 stamp verified) | `0.032 s` | — | `+0 B` | `0.0` |
| **Tier-2 C++20** (`g++ 13.3 -O2 -fno-fast-math -ffp-contract=off`) | `2.49 s` | `247.7 MiB` | `8.7 KiB` zip | `0.0` |
| **Tier-2 C++20** (`clang++ 18.1 -O2 -fno-fast-math -ffp-contract=off`) | `2.05 s` | `259.8 MiB` | `8.7 KiB` zip | `0.0` |
| **Concurrency: 2× Rust** uncoordinated isolated `target/` dirs | `31.13 s` | **`1,594.5 MiB`** | `249.1 MiB` | `0.0` |
| **Concurrency: 2× Rust** `flock`-serialized shared `CARGO_TARGET_DIR` | **`1.71 s`** | **`262.5 MiB`** | **`124.6 MiB` total** | `0.0` |

### 1.3 Strategy Comparison & 50-Project Disk Projection

| Strategy | Time to First Interactive Sim | Peak RAM on First Certified Run | 50-Project Disk Footprint | Operational Risk |
|---|---|---|---|---|
| **Option A (Auto Background All 3 Targets)** | `1.15 s` (UI) + `19.2 s` cold / `4.5 s` warm bg | **`889.7 MiB`** (`1,594 MiB` if 2 runs finish together!) | `6,230.7 MiB` (unshared) / `127.7 MiB` (shared) | High OOM risk on 2–4 GiB laptops/Colab; fails noisily when `g++`/`cargo` absent even if user never exports Rust/C++20. |
| **Option B (Pure On-Demand)** | Instant (in-app only), `1.15 s` wait on first Python export | `~120 MiB` | `1.0 MiB` (0 exports) | No standalone verified simulator archive sealed at completion; delayed discovery of parity/hygiene regressions until export time. |
| **Option C (Two-Tier Hybrid — Recommended)** | **`1.15 s`** (in-app + sealed `sim_python.zip` ready) | **`188.1 MiB`** (Tier 1); `260.9 MiB` warm Tier 2 | **`1.79 MiB`** (50 Tier-1 projects) / **`126.5 MiB`** (50 Tier-1 + 5 Rust & C++20 exports) | **Lowest risk:** immediate verification, `< 2s` archival, zero wasted Rust/C++ builds on constrained machines, `2.0s` warm on-demand Rust/C++20 when needed. |

**Key Empirical Insights That Drove the Design:**
1. **Batched Parity ABI is mandatory for `< 2s` Tier-1:** Spawning 34 individual Python subprocesses incurs `~0.65 s × 34 = 22.1 s` of repeated `scipy` cold-import overhead. Adding `"function": "batch"` to the canonical simulator ABI reduced Tier-1 archival from `23.15 s` to **`1.15 s`** (`20×` speedup) while maintaining full OS process isolation (`python3 -E -s -B`).
2. **Stable Rust staging is mandatory for warm caching:** Building in randomized `/tmp/...` directories changes both the `biofax_sim_runtime` path and `RUSTFLAGS --remap-path-prefix=<dir>=.`, busting Cargo's dependency cache and forcing `17.0 s` (`863 MiB`) full recompiles on every project. Staging `runtime_stage/<digest>` and `crate_stage/` at fixed paths inside the `flock`-locked `shared_target_dir` cut warm new-project Rust builds from `17.03 s` to **`2.01 s`** (`8.5×` faster) and peak RSS from `863.5 MiB` to **`260.9 MiB`** (`3.3×` lower).

---

## 2. Sister-Repository Codebase Audit & Transfer Matrix

All mechanisms were audited directly against live source code (`biofax-agent@b0bfc33`, `invar-agent@5a7cfb2`, `artifax-agent@c31a193`).

| Mechanism / Capability | Source Reference (`repo:file:line`) | Disposition | Biofax Target Layer & File | Domain-Isolation Notes |
|---|---|---|---|---|
| Existing `biofax_sim_cli` JSON batch bridge & precedence resolver | `biofax:biofax_agent/sim/native_runtime.py:20-139` | **REUSE** | Layer 2 (`sim/native_runtime.py`) | Zero changes to discovery precedence; fix `--version` stdin ordering in `biofax_agent/sim/rust_runtime/src/bin/biofax_sim_cli.rs:8-16`. |
| HiGHS LP, exact-Q residual, Farkas ray, MDF solver | `biofax:biofax_agent/sim/network_lp.py:33-358`, `sim/python_oracle.py:14-158` | **REUSE** | Layer 2 (`sim/network_lp.py`, `sim/python_oracle.py`) | Reference oracle for multi-function differential parity. |
| Offline BLAKE3 workspace audit (`0x01`, `0x07`, `0x10`, `0x16`, `0x24`) | `biofax:biofax_agent/service/audit.py:20-95` | **REUSE** | Layer 5 (`service/audit.py`) | Called unconditionally inside `verify_archive_eligibility()`. |
| RFC 8785 JCS + 1-byte domain-separated BLAKE3 sealing | `biofax:biofax_agent/storage/sealing.py:12-88` | **REUSE + EXTEND** | Layer 0 (`storage/sealing.py`) | Allocate tags `0x30–0x34`; never reuse `0x18` (`STANDALONE_SIM` in biofax, `SHBT` in artifax). |
| Scrubbed env & POSIX rlimits | `biofax:biofax_agent/sandbox/limits.py:10-47` | **REUSE** | Layer 1 (`sandbox/limits.py`) | Keep runtime env strictly scrubbed; forward non-secret `CARGO_HOME`/`RUSTUP_HOME`/`RUSTUP_TOOLCHAIN` only during `cargo` build. |
| SSE v2.0 monotonic IDs, `Last-Event-ID` replay, 15s keepalive | `biofax:biofax_agent/service/sse_v2.py:25-136` | **REUSE** | Layer 5 (`service/sse_v2.py`) | Reuse for `sim_compile_*` streaming events. |
| Two-tier BLAKE3 file sync + `flock` shared `CARGO_TARGET_DIR` + build stamp + `[workspace]` isolation | `artifax:artifax_agent/sim/cargo_driver.py:52-197`, `sim/rust_emitter.py:74-163` | **ADAPT** | Layer 2 (`sim/archive_builder.py`, `sim/polyglot_emitters.py`) | Strip all `artifax` names/env vars (`ARTIFAX_*`, `artifax_sim`); add stable `crate_stage` for warm builds. |
| Isolated Python subprocess invocation (`-E -s -B`) without in-process import | `artifax:artifax_agent/sim/py_oracle.py:93-99` | **ADAPT** | Layer 2 (`sim/archive_builder.py`), Layer 5 (`service/sim_archive_service.py`) | Zero `eval`/`exec`/`sympify`; preserves `test_domain_isolation.py`. |
| 32-point SplitMix64 differential parity with status + numerical checks | `artifax:artifax_agent/sim/differential.py:22-135`, `biofax:sim/parity_32pt.py:20-52` | **ADAPT** | Layer 2 (`sim/archive_builder.py`) | Extend to multi-function (`probe` + `sweep_1d` + `bound_scan`) + `OUT_OF_CERTIFIED_DOMAIN` flag parity. |
| Certified-only ZIP export + double text/binary leak scanner + symlink rejection | `artifax:artifax_agent/web/exporter.py:57-124, 303-392`, `invar:invar_agent/builder/export_utils.py:24-203` | **ADAPT** | Layer 2 (`sim/archive_builder.py`) | Upgrade with fixed `1980-01-01` `ZipInfo` timestamps (fixing `invar`'s non-determinism gap) and broader secret regexes. |
| Strict IEEE-754 C++20 flags (`-std=c++20 -O2 -fno-fast-math -ffp-contract=off`) + `-ffile-prefix-map` / `--remap-path-prefix` | `invar:invar_agent/_native/src/kernel_compiler.rs:691-696`, `builder/emitters/hybrid_compute.py:981-1002`, `artifax:sim/cpp20_exporter.py:29-82` | **ADAPT** | Layer 2 (`sim/archive_builder.py`, `sim/polyglot_emitters.py`) | Deliberately omit `-march=native` (`invar:runtime/cabi_bridge.py:525`) to preserve portability. |
| Killable process-group timeouts (`setsid` + `os.killpg(..., SIGKILL)`) | `invar:invar_agent/runtime/killable.py:35, 243-270`, `artifax:sandbox/os_runner.py:68-109` | **ADAPT** | Layer 2 (`sim/archive_builder.py`) | Guarantees zero orphan `rustc`/`g++` children on timeout. |
| Pre-parse manifest verification + out-of-domain unverified-state tagging | `invar:invar_agent/research/vault.py:130-168`, `builder/ingestion/pipeline.py:63-120`, `artifax:crates/artifax_sim_runtime/src/system.rs:461-537` | **ADAPT** | Layer 0 (`schemas/sim_archive.py`), Layer 2 (`sim/archive_runtime.py`), Layer 5 (`service/sim_archive_service.py`) | Map domain violations to explicit `OUT_OF_CERTIFIED_DOMAIN` tags in both JSON responses and UI plots. |
| Multi-function metabolic ABI (`probe`, `sweep_1d`, `sweep_2d`, `sensitivity`, `bound_scan`, `trajectory`, `pareto_query`) + self-contained C++20 two-phase simplex | — | **BUILD NEW** | Layer 0 (`schemas/sim_archive.py`), Layer 2 (`sim/archive_runtime.py`, `sim/polyglot_emitters.py`), Layer 5 (`service/sim_archive_service.py`) | Tailored natively to Biofax's `BioIR`, `SystemModelIR`, `INIT_LOCK`, and 10 archetypes. |
| SHBT extended-physics packs, `physics_stage.py`, `gate_l3_physics.py` conservation laws, `FidelityTier`, `physics_profile`, `ScopeBadge` | `artifax:extensions/shbt/**`, `data/shbt_pack/**`, `web/physics_stage.py:1-192`, `consistency/gate_l3_physics.py:267-304`, `schemas/system_ir.py:37-41, 97-99` | **EXCLUDE** | — | Hard domain-isolation boundary (`tests/test_domain_isolation.py`, `tests/test_web_api_and_sse.py`). |
| `invar_agent.builder` (36 files), `builder_uast.rs`, `goi_wavefront.rs`, PTY terminal (`invar_agent/terminal/**`), `xterm` vendor JS, `invar_agent/copilot/**` | `invar:invar_agent/builder/**`, `terminal/**`, `copilot/**`, `static/vendor/xterm*` | **EXCLUDE** | — | Explicitly excluded by domain-isolation rules; zero builder studio or interactive shell surfaces in `biofax-agent`. |
| `invar_agent/uast` SymPy `sympify`/in-process `exec` paths & `artifax` `DiscreteTimeSystem`/`ImplicitMidpoint` symbols | `invar:builder/emitters/hybrid_compute.py:693-723` | **EXCLUDE** | — | Violates `test_domain_isolation.py` (`FORBIDDEN_CALLS = {"eval", "exec", "sympify"}`). |

---

## 3. Layer-by-Layer Architecture & File Map (Layers 0–5)

`biofax-agent` enforces a strict downward-only import DAG in `tests/test_import_dag.py:12-28`:

```
Layer 0 (DAG 0): schemas, storage
Layer 1 (DAG 1): sandbox, data_packs
Frozen  (DAG 2): hypo_verify                  <-- NEVER MODIFIED (FROZEN_CORE.lock)
Layer 2 (DAG 3): falsum_seam, composition, sim
Layer 3 (DAG 4): governance, consistency
Layer 4 (DAG 5): control
Layer 5 (DAG 6): docs_writer, service, web, cli
```

### 3.1 File Map & Import Edges

| Layer | File | Status | Imports (strictly `<=` own layer) | Responsibility |
|---|---|---|---|---|
| **Layer 0** | `biofax_agent/storage/sealing.py` | Modified | stdlib, `blake3` | Add `SealTag` `0x30–0x34` (`SIM_ARCHIVE_MANIFEST`, `SIM_ARCHIVE_ARTIFACT`, `SIM_PARITY_RECEIPT`, `SIM_BUILD_JOB`, `SIM_EXPORT_BUNDLE`). |
| **Layer 0** | `biofax_agent/schemas/errors.py` | Modified | stdlib | Add `ArchiveAdmissionError`, `SimArchetypeUnsupportedError`, `SimBuildTimeoutError`, `ExportLeakDetectedError`. |
| **Layer 0** | `biofax_agent/schemas/sim_archive.py` | **New** | `pydantic`, `storage.sealing` | Frozen Pydantic v2 models for `biofax.sim_archive.v1` (`SimArchiveManifest`, `SimFunctionSpec`, `CertifiedDomainBox`, `DomainCheckResult`, `SimParityReceipt`, `SimTargetBuildState`, `SimCompileJobRecord`, `CERTIFIED_SIM_VERDICTS`). |
| **Layer 0** | `biofax_agent/storage/state_db.py` | Modified | `storage.hash_chain`, `storage.sealing` | Add `sim_compile_jobs` SQLite WAL table + `upsert_sim_compile_job()`, `list_sim_compile_jobs()`, `recover_interrupted_sim_jobs()`. |
| **Layer 2** | `biofax_agent/sim/archive_runtime.py` | **New** | `schemas.*`, `sim.native_runtime`, `sim.network_lp` | Canonical 7-function simulator executor (`probe`, `sweep_1d`, `sweep_2d`, `sensitivity`, `bound_scan`, `trajectory`, `pareto_query`) + `build_certified_domain_box()` + `check_certified_domain()` + `derive_supported_functions()`. |
| **Layer 2** | `biofax_agent/sim/polyglot_emitters.py` | **New** | `schemas.*`, `storage.sealing`, `sim.archive_runtime`, `sim.network_lp` | 10-archetype fail-closed matrix (`ARCHETYPE_TARGET_SUPPORT`, `check_archetype_support()`) + deterministic `emit_python_bundle()`, `emit_rust_bundle()`, `emit_cpp20_bundle()` + `model_spec.json` + `verify_parity.py` + `README.md` + `MANIFEST.blake3`. |
| **Layer 2** | `biofax_agent/sim/archive_builder.py` | **New** | `sandbox.limits`, `schemas.*`, `storage.sealing`, `sim.archive_runtime`, `sim.native_runtime` | `probe_toolchains()`, `run_bounded_process()` (process-group `SIGKILL`), `compile_rust_bundle()` (`flock` + stable `runtime_stage`/`crate_stage` + `--remap-path-prefix`), `compile_cpp20_bundle()`, `run_multi_function_parity_gate()`, `write_clean_zip()` + `scan_archive_for_leaks()`. |
| **Rust** | `biofax_agent/sim/rust_runtime/src/bin/biofax_sim_cli.rs` | Modified | `biofax_sim_runtime` | Check `--version` before `stdin.read_to_string()` (prevents interactive hang discovered during Phase 2). |
| **Layer 5** | `biofax_agent/service/sim_archive_service.py` | **New** | `schemas.*`, `storage.*`, `sim.*`, `service.audit`, `service.sse_v2` | Admission gate (`verify_archive_eligibility`), `seal_tier1_archive`, `verify_sim_archive_manifest`, `run_archived_simulator`, `compile_polyglot_target`, `simulator_summary_for_rail`, `BoundedSimCompileQueue`. |
| **Layer 5** | `biofax_agent/service/run_manager.py` | Modified | existing + `service.sim_archive_service`, `schemas.sim_archive` | Persist `model/system_ir.json`; add `"sim_archive"` to `RUN_ARTIFACTS`; auto-seal Tier-1 archive inside `write_artifacts()` for certified feasible verdicts. |
| **Layer 5** | `biofax_agent/service/project_service.py` | Modified | existing + `service.sim_archive_service` | Surface `simulator` rail metadata in `_read_meta()`; add `get_simulator()`, `run_simulator()`, `compile_simulator()`, `download_simulator_zip()`. |
| **Layer 5** | `biofax_agent/web/app.py` | Modified | existing + `schemas.errors` | Map `ArchiveAdmissionError` & `SimArchetypeUnsupportedError` to HTTP `422`, `SimBuildTimeoutError` to `504`, `ExportLeakDetectedError` to `409`; add `/api/v1/projects/{id}/simulator/*` routes. |
| **Layer 5** | `biofax_agent/cli.py` | Modified | existing + `service.sim_archive_service` | Add `biofax sim-archive {seal,run,compile}` subcommands and `--auto-compile-sim none\|python\|all` on `biofax serve`. |

### 3.2 BLAKE3 Domain Tag Allocations (`biofax_agent/storage/sealing.py`)

| Hex Tag | Enum Name | Payload Format |
|---|---|---|
| `0x30` | `SealTag.SIM_ARCHIVE_MANIFEST` | `BLAKE3(0x30 \|\| JCS(SimArchiveManifest excluding manifest_seal))` |
| `0x31` | `SealTag.SIM_ARCHIVE_ARTIFACT` | `BLAKE3(0x31 \|\| raw_file_bytes)` for every source/spec/parity file in `sim_archive/` |
| `0x32` | `SealTag.SIM_PARITY_RECEIPT` | `BLAKE3(0x32 \|\| JCS(SimParityReceipt excluding seal_hex))` |
| `0x33` | `SealTag.SIM_BUILD_JOB` | `BLAKE3(0x33 \|\| "{job_id}\|{status}\|{content_digest}\|{payload_jcs}")` |
| `0x34` | `SealTag.SIM_EXPORT_BUNDLE` | `BLAKE3(0x34 \|\| raw_zip_bytes)` for `sim_{python,rust,cpp20}.zip` |

### 3.3 SQLite WAL Schema Extension (`biofax_agent/storage/state_db.py`)

```sql
CREATE TABLE IF NOT EXISTS sim_compile_jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    target_lang TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    status TEXT NOT NULL,          -- QUEUED | COMPILING | PARITY_CHECKING | READY | FAILED | TIMEOUT | UNSUPPORTED_TOOLCHAIN | INTERRUPTED
    payload_jcs TEXT NOT NULL,
    seal_hex TEXT NOT NULL,        -- BLAKE3 tag 0x33
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
```

On server startup or project open, `StateDB.recover_interrupted_sim_jobs()` transitions any stale `QUEUED`/`COMPILING`/`PARITY_CHECKING` rows left by an abrupt process kill to `INTERRUPTED` (`error_code = "BUILD_INTERRUPTED"`), allowing immediate safe retry.

### 3.4 Canonical Multi-Function ABI & `SimArchiveManifest` (`biofax.sim_archive.v1`)

Every execution surface (in-app REST `/simulator/run`, CLI `biofax sim-archive run`, and standalone `python`/`rust`/`cpp20` archives over stdin/stdout JSON) speaks one canonical contract:

- **Request:** `{"function": "info" | "probe" | "sweep_1d" | "sweep_2d" | "sensitivity" | "bound_scan" | "trajectory" | "pareto_query" | "batch", "args": {...}}`
- **Domain Guard (all responses):** Every evaluation checks inputs against `CertifiedDomainBox` (`0 <= glucose_uptake <= lock.uptake_max`, `mu_min >= lock.mu_min`, no widened reaction bounds) and stamps:
  - `"domain_status": "IN_CERTIFIED_DOMAIN" | "OUT_OF_CERTIFIED_DOMAIN"`
  - `"domain_check": {"in_certified_domain": bool, "status_tag": ..., "violations": [...]}`
- **Admitted Verdicts:** `CERTIFIED_SIM_VERDICTS = {"CERTIFIED_FEASIBLE", "GOAL_ACHIEVED_CERTIFIED", "PARETO_CONVERGED_CERTIFIED", "FRONTIER_EXHAUSTED_CERTIFIED"}` (covering both the live frozen `AbsorbingVerdict` values in `biofax_agent/hypo_verify/fsm/total_fsm.py:10-16` and canonical feasible aliases). `DEFINITIVE_INFEASIBILITY_CERTIFIED`, `VERIFIED_FALSIFICATION`, `INCONCLUSIVE_UNVERIFIED`, `REFUSED_UNSUITABLE`, `DRAFT`, `RUN_FAILED`, and any audit failure are rejected with **HTTP 422**.

---

## 4. Polyglot Target Support Matrix (All 10 Biofax Archetypes)

Every emitter calls `check_archetype_support(bioir, target_lang)` before generating code. Unsupported combinations **fail closed** (`SimArchetypeUnsupportedError`, HTTP 422) rather than emitting degraded approximations.

| # | `UniversalArchetype` (`hypo_verify/ir/capabilities.py`) | In-App Runtime (`biofax_sim_cli` + Oracle) | Standalone `python` (`sim_python.zip`) | Standalone `rust` (`sim_rust.zip`) | Standalone `cpp20` (`sim_cpp20.zip`) | Parity Tol & Gate Boundary |
|---|---|---|---|---|---|---|
| 1 | `ALGEBRAIC_CLOSURE` | **Supported** (exact Q + HiGHS/Clarabel) | **Supported** (stdlib + SciPy) | **Supported** (`biofax_sim_runtime`) | **Supported** (`-fno-fast-math -ffp-contract=off`) | `<= 1e-4` (32-pt + domain flag) |
| 2 | `PARAM_SWEEP` | **Supported** (batched `biofax_sim_cli`) | **Supported** (SciPy HiGHS) | **Supported** (`biofax_sim_runtime`) | **Supported** (two-phase simplex) | `<= 1e-4` (`probe` + `sweep_1d`) |
| 3 | `ODE_PDE` | **Supported** (`MPRK22(1.0)` / `ROS2(γ₊)`, $\rho_{\text{conv}}$) | **Supported** (pure-Python `MPRK22(1.0)`) | **Supported** (`ode_mprk_ros2.rs`) | **Supported** (header-only `MPRK22`) | `<= 1e-6`, positivity `> 0`, $\rho_{\text{conv}} > 0.05$ |
| 4 | `FIXED_POINT` | **Supported** (Deuflhard Newton + Krawczyk-Hurwitz) | **Supported** (damped Newton + Hurwitz) | **Supported** (`fixed_point_krawczyk.rs`) | **Supported** (header-only Newton) | `<= 1e-8`, Hurwitz bool parity |
| 5 | `MONTE_CARLO` | **Supported** (SplitMix64 + Clopper-Pearson) | **Supported** (SplitMix64) | **Supported** (SplitMix64) | **Supported** (SplitMix64) | Exact seed reproducibility |
| 6 | `EXACT_RATIONAL_CONSERVATION` | **Supported** (Frozen Pass-3 `E·S=0`, exact Farkas) | **Supported** (`fractions.Fraction` residual) | **Supported** (`num-rational Ratio<i128>`) | **Supported** (checked `f64` residual + sealed spec) | Residual `<= 1e-9` |
| 7 | `CONIC_LP_FLUX` | **Supported** (HiGHS + Clarabel.rs) | **Supported** (SciPy HiGHS LP + MDF) | **Supported** (`biofax_sim_runtime` Clarabel / opt. `highs-ffi`) | **Supported** (self-contained two-phase simplex, **`<= 128` rxns**; fail-closed above 128) | `<= 1e-4`, 32/32 status & domain parity |
| 8 | `MILP_THERMO_LOOPLESS` | **Supported** (`sandbox/scip_worker.py` SCIP/VIPR) | **Fail-Closed** (no bundled SCIP/VIPR) | **Fail-Closed** (no MILP branch-and-bound) | **Fail-Closed** (no MILP solver) | Returns HTTP `422 SIM_ARCHETYPE_UNSUPPORTED` |
| 9 | `CONVEX_ECM_ALLOCATION` | **Supported** (Clarabel.rs $K_{\text{exp}}$ + HiGHS MDF/ECM) | **Supported** (SciPy HiGHS MDF + ECM osmotic check) | **Supported** (`conic_clarabel.rs`) | **Fail-Closed** (zero-dep header omits $K_{\text{exp}}$ cone solver) | `<= 1e-4` on `python`/`rust`; `422` on `cpp20` |
| 10 | `CHEMO_GRAPH_RULE_CHECK` | **Supported** (`sandbox/rdkit_worker.py` RDKit SMARTS) | **Fail-Closed** (omits native RDKit binary) | **Fail-Closed** (no RDKit engine) | **Fail-Closed** (no RDKit engine) | Returns HTTP `422 SIM_ARCHETYPE_UNSUPPORTED` |

### Differential Multi-Function 32-Point Parity Gate (`sim/archive_builder.py`)
Every emitted target (`python`, `rust`, `cpp20`) MUST pass `run_multi_function_parity_gate()` in an isolated subprocess before entering `SIM_ARCHIVE_MANIFEST.json`:
1. **32 SplitMix64 `probe` points** seeded from `bioir_seal[:16]`: 26 in-domain + 6 out-of-domain (`uptake > uptake_max` and `mu_min < lock.mu_min`).
2. **`sweep_1d`** (7 points crossing the certified box boundary).
3. **`bound_scan`** (capacity attenuation at `0%`, `25%`, `50%` across all active internal reactions).
4. **Hard assertions:** 100% `fba_status` match, 100% `domain_status` (`IN_CERTIFIED_DOMAIN` / `OUT_OF_CERTIFIED_DOMAIN`) match, zero non-finite (`NaN`/`Inf`) silent coercion, and `max |v_oracle - v_target| <= 1e-4`. Sealed under BLAKE3 tag `0x32`.

---

## 5. Researcher UI/UX & API Specification

### 5.1 REST & SSE v2.0 API Surface (`biofax_agent/web/app.py`)

| Method & Endpoint | Status Codes | Behavior |
|---|---|---|
| `GET /api/v1/projects` | `200` | Enriches every project item with `simulator: {ready, manifest_seal, functions_enabled, targets}` for Projects Rail badges. |
| `GET /api/v1/projects/{id}/simulator` | `200`, `404`, **`422`** | Runs `verify_archive_eligibility()` + `verify_sim_archive_manifest()` (auto-seals Tier-1 if eligible legacy project). Rejects infeasible/inconclusive/draft/tampered with typed HTTP `422`. |
| `POST /api/v1/projects/{id}/simulator/run` | `200`, `400`, `404`, **`422`** | Body: `{"function": "...", "args": {...}}`. Zero-token execution against verified model; returns result + `domain_status` + `domain_check` + `manifest_seal`. Returns `422` if function unsupported for active archetypes or audit fails. |
| `POST /api/v1/projects/{id}/simulator/compile` | `200`, `400`, `404`, **`422`**, **`504`** | Body: `{"target_lang": "python"\|"rust"\|"cpp20", "timeout_s": 120, "force_rebuild": false}`. Compiles, runs 32-pt parity, packages leak-scanned `.zip`, emits SSE v2.0 events (`sim_compile_started`, `sim_compile_progress`, `sim_compile_completed` / `sim_compile_failed`) on returned `stream_id`. |
| `GET /api/v1/projects/{id}/simulator/download/{lang}` | `200`, `400`, `404`, **`422`**, **`409`** | Streams verified `application/zip` (`{id}_sim_{lang}.zip`) after manifest & leak-scan verification. |
| `GET /api/v1/runs/{stream_id}/events` | `200`, `404` | Existing SSE v2.0 endpoint seamlessly streams `sim_compile_*` events with `Last-Event-ID` replay and 15s keepalives. |

*(Backward compatibility: existing `/api/v1/projects/{id}/probe` and `/export/sim?lang=...` remain untouched during migration so all existing tests stay 100% green; in Milestone 4, `/export/sim` can optionally redirect or delegate to `/simulator/download/{lang}` once UI cards migrate.)*

### 5.2 Researcher UI/UX Design (Zero-Bundler, Strict Localhost CSP)

Preserves Biofax-Agent's Obsidian (`#070B12` / `#101829`) + Bio-Teal (`#2DD4BF`) clinical instrument aesthetic and strict epistemic color walls:
- **Sealed `PATHWAY_DOSSIER.md` & Certified In-Domain:** Bio-Teal (`--verdict-ok-fg: #2DD4BF`)
- **Unsealed `METABOLIC_SPEC.md` & `OUT_OF_CERTIFIED_DOMAIN`:** Amber (`--verdict-warn-fg: #F59E0B`)
- **`DEFINITIVE_INFEASIBILITY_CERTIFIED`:** Proof Indigo (`--verdict-proof-fg: #818CF8`)

**Component Layout & Workbench Decision:**
- **Decision: Evolve the existing 4th Inspector tab (`Pareto & Probe` -> `Simulator Workbench`)** rather than adding a 6th tab. Keeping the 5-tab Inspector (`Pathway Dossier`, `Metabolic Spec`, `Progress & Tree Log`, `Simulator Workbench`, `Audit & Export`) avoids tab-bar crowding on 1280px viewports and puts the Pareto frontier right alongside interactive sweeps and probes.
- **Projects Rail (`index.html:43-64`, `app.js:329-371`):** Add a compact monospace Bio-Teal pill `SIM READY` on certified archived project cards (`p.simulator && p.simulator.ready === true`) with tooltip showing `manifest_seal[:12]` and enabled operation count. Infeasible/inconclusive cards never show `SIM READY`.
- **Simulator Workbench Mode Switcher (inside `#tab-pareto`):** Segmented mode control (pure HTML `<button>` + `addEventListener`, zero inline handlers) dynamically enabling/disabling modes from `GET /simulator`'s `functions[]`:
  1. **Point Probe:** Inputs for `glucose_uptake`, `mu_min`, optional reaction bound override; live `v_prod_max`, exact residual, MDF, and Rust/Python parity delta.
  2. **1D / 2D Sweep:** Inline SVG line plot (1D) or SVG heatmap grid (2D) rendered purely via DOM/SVG APIs (zero external chart CDNs); infeasible cells hatched dark slate; out-of-certified-domain regions shaded with an **Amber border + vertical/horizontal dashed `INIT_LOCK` boundary line**.
  3. **Bound Scan Matrix:** Reaction × attenuation (`0%`, `25%`, `50%`) heatmap table highlighting essential knockouts in coral/rose (`--verdict-stall-fg`) and retention ratios in Bio-Teal.
  4. **Sensitivity & Shadow Prices:** Ranked horizontal SVG bars for $\partial v_{\text{prod}} / \partial u_{\text{feed}}$, $\partial v_{\text{prod}} / \partial \mu_{\min}$, active binding constraints, and MDF thermodynamic shadow prices.
  5. **Trajectory (conditional):** Enabled with live badge only when `ODE_PDE` is in `active_archetypes`; plots `MPRK22(1.0)` timecourse + `min_rho_conv` indicator; otherwise clearly disabled with reason tooltip.
  6. **Polyglot Export & Build Status Strip:** Three target cards (`Python`, `Rust`, `C++20`) displaying live status (`READY` / `NOT_BUILT` / `COMPILING` / `UNSUPPORTED_TOOLCHAIN` / `UNSUPPORTED_ARCHETYPE`), build duration, 32-point parity badge (`32/32 · Δ=0.0`), and one-click `Compile` / `Download .zip` buttons wired to SSE `sim_compile_*` events.
- **Out-of-Certified-Domain Banner (Mandatory Guardrail):** Whenever `domain_status === "OUT_OF_CERTIFIED_DOMAIN"`, render a prominent Amber alert banner directly above the plot/output:
  - Lists exact violated bounds (`glucose_uptake=18 > 10.0 mmol/gDW/h`).
  - Provides two one-click actions:
    1. **`Reset to Certified Bounds`** (restores `INIT_LOCK` defaults immediately, zero tokens).
    2. **`Start New Verification Run with These Bounds`** (prefills the 6-field `Plan with Flash` form with the user's explored bounds so they can formally verify the expanded domain).
- **Zero-Token Slash Commands (`app.js:439-472`):** Extend the slash bar with:
  - `/sim status` -> fetches `GET /simulator` and prints seal, enabled functions, and target statuses
  - `/sim compile python|rust|cpp20` -> invokes `POST /simulator/compile` and streams progress into the docked Processing Log
  - `/sim sweep <axis> <start> <stop> [steps]` -> executes `sweep_1d` and switches to Simulator Workbench
  - `/sim scan [0,0.25,0.5]` -> executes `bound_scan` and displays essential reactions
- **Strict CSP Compliance (`web/app.py:26-35`):** Zero external CDNs, zero inline `<script>` tags, zero `on*=` attributes, all plots rendered via local SVG/DOM construction (verified by `tests/test_live_run_pipeline.py:479-491` and `tests/test_web_api_and_sse.py:38-44`).

---

## 6. Reliability & Failure-Mode Matrix

| Failure Mode | Detection Mechanism | Mitigation & Recovery Behavior | Verified in Prototype? |
|---|---|---|---|
| **Infeasible / inconclusive / draft project attempts archival** | `verify_archive_eligibility()` checks `verdict in CERTIFIED_SIM_VERDICTS` | Fail-closed HTTP **`422 NOT_CERTIFIED`** (or `AUDIT_FAILED` when the offline audit fails); zero `sim_archive/` directory created. | Yes (`test_sim_archive.py`) |
| **Tampered `PATHWAY_DOSSIER.md`, `bioir.json`, `SIM_ARCHIVE_MANIFEST.json`, or `.zip`** | Offline `audit_workspace()` + `verify_sim_archive_manifest()` recomputing BLAKE3 tags `0x01/0x07/0x10/0x16/0x24/0x30/0x31/0x34` | Fail-closed HTTP **`422 AUDIT_FAILED`** (workspace files) or **`422 ARCHIVE_TAMPERED`** (anything under `sim_archive/`: manifest, `model_spec.json`, the sealed zips, or a manifest whose bytes differ from its canonical serialization) before any simulation or download proceeds; `biofax audit` exits `6`, `/audit` answers `ok:false`, and `/export/bundle` answers `409`. | Yes (`test_sim_archive.py`) |
| **Build or parity hang / infinite loop** | `run_bounded_process()` enforces monotonic wall-clock `timeout_s` inside `start_new_session=True` | Kills entire process group (`os.killpg(pid, SIGKILL)`), records `TIMEOUT` in SQLite `sim_compile_jobs`, updates manifest, emits SSE `sim_compile_failed`, returns HTTP **`504 SIM_BUILD_TIMEOUT`**. | Yes (`test_sim_archive.py`) |
| **Missing host C++20 compiler (`g++`/`clang++`) or `cargo`** | `probe_toolchains()` + `shutil.which()` check per target | Graceful per-target `UNSUPPORTED_TOOLCHAIN` status recorded in manifest & SQLite; other targets (`python`, in-app) remain 100% operational. | Yes (`test_sim_archive.py`) |
| **Rustup shim fails under scrubbed env (`/opt/cargo`, `/opt/rustup`)** | Discovered empirically during Phase 2 benchmarks | `_rust_toolchain_env()` forwards non-secret `CARGO_HOME`, `RUSTUP_HOME`, `RUSTUP_TOOLCHAIN` strictly to `cargo`/`rustc` compiler invocations while keeping simulator runtime envs fully scrubbed. | Yes (fixed & verified) |
| **Mid-build server crash / SIGKILL** | Stale `QUEUED`/`COMPILING`/`PARITY_CHECKING` rows in `sim_compile_jobs` (SQLite WAL `synchronous=FULL`) | `StateDB.recover_interrupted_sim_jobs()` marks orphaned jobs `INTERRUPTED` (`BUILD_INTERRUPTED`); atomic temp-file + `os.replace()` writes guarantee zero half-written manifests or ZIPs. | Yes (`test_sim_archive.py`) |
| **Concurrent Rust builds exhausting RAM (laptop / Colab)** | `BoundedSimCompileQueue(max_workers=1)` + `fcntl.flock` on `shared_target_dir/.biofax_sim_build.lock` | Serializes Cargo access cleanly, capping 2× concurrent Rust peak RSS at **`262.5 MiB`** (vs. `1,594.5 MiB` uncoordinated — `6.1×` RAM reduction). | Yes (`bench_archive.py`) |
| **Disk bloat across 50+ projects** | Single shared `CARGO_TARGET_DIR` (`124.6 MiB` total) + ephemeral `TemporaryDirectory` per build; only compact `.zip` (`6–21 KiB`) retained in `sim_archive/` | 50 Tier-1 projects consume **`1.79 MiB`** total; 50 projects + 5 Rust/C++20 exports consume **`126.5 MiB`** (vs. `6.23 GiB` unshared). | Yes (`bench_archive.py`) |
| **Host path / env var / symlink leak in `.zip`** | `--remap-path-prefix` / `-ffile-prefix-map` + `write_clean_zip()` fixed-1980 `ZipInfo` + `scan_archive_for_leaks()` across all text & binary members | Blocks symlinks, `/home/`, `/Users/`, `/root/`, drive paths, `file://`, workspace literal, `sk-*`, `DEEPSEEK_API_KEY=`, etc.; unlinks tainted archive and raises `ExportLeakDetectedError` (HTTP `409`). | Yes (`test_sim_archive.py`) |
| **Mocked or relocated `sys.executable` in worker subprocess** | Discovered empirically via `test_native_runtime_discovery.py` | `_resolve_python_exe()` checks `sys.executable`, then module-import-time `_DEFAULT_PYTHON_EXE`, then `shutil.which("python3")`. | Yes (fixed & verified) |
| **`biofax_sim_cli --version` interactive hang** | Discovered empirically in `biofax_agent/sim/rust_runtime/src/bin/biofax_sim_cli.rs:8-16` | Check `--version` CLI argument before calling `stdin().read_to_string()`. | Yes (fixed & verified) |

---

## 7. Prototype Verification Evidence (Temporary Clone)

All verification commands were executed on `/tmp/biofax_sim_archive_design/biofax-agent` (with `/home/antigravity/sys1own/biofax-agent` verified completely unmodified via `git status --short`).

| Verification Gate | Exact Command | Observed Result |
|---|---|---|
| **Core Invariants** | `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/test_domain_isolation.py -v` | **`4 passed in 0.54s`** (DAG acyclic, `FROZEN_CORE.lock` exact match, zero legacy symbols, zero `eval`/`exec`/`sympify`) |
| **New Simulator Archive Suite** | `pytest tests/test_sim_archive.py -v` | **`11 passed in 54.19s`** (Tier-1 auto-seal, HTTP 422 rejections, multi-function + `OUT_OF_CERTIFIED_DOMAIN`, `python`/`rust`/`cpp20` compile + 32-pt parity + clean-room unzip, leak scanner, fail-closed archetypes, missing `g++` fallback, process-group timeout HTTP 504, SQLite crash recovery, CLI `sim-archive`) |
| **Full Offline Regression Suite** | `pytest -m "not live" -q` | **`88 passed, 2 deselected in 87.80s`** (all 77 existing tests + 11 new tests, 0 failures) |
| **Rust Runtime & CLI Tests** | `cargo test --release -p biofax_sim_runtime` | **`8 passed; 0 failed`** (`batch`, `conic_clarabel`, `exact_farkas`, `fixed_point_krawczyk`, `lp_highs`, `nsga2_pareto`, `ode_mprk_ros2`) |
| **Linter** | `ruff check biofax_agent tests` | **`All checks passed!`** (0 errors) |
| **User Checkout Safety** | `git -C /home/antigravity/sys1own/biofax-agent status --short` | Empty output (zero modifications to user checkout; zero remote pushes) |

---

## 8. Sequenced Implementation Plan for `main`

To land this feature cleanly onto `sys1own/biofax-agent` `main` in a follow-up PR sequence:

### Milestone 1 — Layer 0 Contracts, BLAKE3 Tags, SQLite Job Table & Rust CLI Fix
- **Files:** `storage/sealing.py`, `schemas/errors.py`, `schemas/sim_archive.py`, `storage/state_db.py`, `biofax_agent/sim/rust_runtime/src/bin/biofax_sim_cli.rs`.
- **Exit Criteria:** `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/test_domain_isolation.py` green; `cargo test --release` green; `biofax_sim_cli --version` exits in `< 50 ms` without stdin EOF; SQLite WAL job recovery unit tests pass.

### Milestone 2 — Layer 2 Multi-Function Runtime, Polyglot Emitters & Bounded Build Driver
- **Files:** `biofax_agent/sim/archive_runtime.py`, `biofax_agent/sim/polyglot_emitters.py`, `biofax_agent/sim/archive_builder.py`.
- **Exit Criteria:** All 7 simulator functions verified against HiGHS oracle (`max |Δ| <= 1e-4`); 32-point differential parity + `OUT_OF_CERTIFIED_DOMAIN` flag parity pass across `python`, `rust`, and `cpp20`; clean-room unzip `verify_parity.py` passes; leak scanner blocks host paths/secrets/symlinks; Tier-1 seal completes in `< 2.0 s`; warm Rust build completes in `< 4.0 s`.

### Milestone 3 — Layer 5 Service, REST/SSE API & CLI Integration
- **Files:** `service/sim_archive_service.py`, `service/run_manager.py`, `service/project_service.py`, `web/app.py`, `cli.py`, `tests/test_sim_archive.py`.
- **Exit Criteria:** Certified completion automatically seals `sim_archive/` + `model/system_ir.json`; HTTP `422` enforced for infeasible, inconclusive, draft, and checksum-tampered projects; HTTP `504` enforced on build timeouts; `pytest -m "not live"` (`>= 88 passed`), `ruff check` clean.

### Milestone 4 — Researcher UI Workbench & Slash Commands (Zero-Bundler, Strict CSP)
- **Files:** `biofax_agent/static/index.html`, `biofax_agent/static/app.js`, `biofax_agent/static/styles.css`, plus UI CSP & functional tests in `tests/test_web_api_and_sse.py` and `tests/test_live_run_pipeline.py`.
- **Exit Criteria:** Projects Rail displays `SIM READY` badge on certified archived projects; `Simulator Workbench` renders Point Probe, 1D/2D SVG Sweeps, Bound Scan Matrix, Sensitivity bars, conditional Trajectory plot, Amber `OUT_OF_CERTIFIED_DOMAIN` banner (with one-click reset & re-verify actions), and Polyglot Export & Build Status cards with live SSE progress; `/sim status|compile|sweep|scan` slash commands work with zero LLM tokens; strict CSP & zero-legacy-string tests (`test_ui_has_no_placeholder_telemetry_inline_handlers_or_external_urls`, `test_capabilities_packs_and_zero_legacy_strings`) pass 100%.

### Milestone 5 — Extended Archetype Emitters (`ODE_PDE`, `CONVEX_ECM_ALLOCATION`) & Release Hardening
- **Files:** Extend `polyglot_emitters.py` to emit native `MPRK22(1.0)` trajectory code in Rust/C++20/Python when `ODE_PDE` is active and Clarabel conic ECM code in Rust when `CONVEX_ECM_ALLOCATION` is active; add optional `sim_archive` pruning command (`biofax sim-archive gc --max-cache-mb 512`) for shared `CARGO_TARGET_DIR` maintenance.
- **Exit Criteria:** End-to-end live-run verification + multi-platform CI matrix (Linux/macOS, with and without `g++`/`cargo` installed) passes 100% fail-closed.


---

## 9. Reconciliation with `HEAD` (as implemented) and Measured Evidence

The spec was prototyped against `@b0bfc33`; `main` had moved to `@2002eb1` (stop/resume lifecycles, `run_results.json` sealing, `/api/v1/capabilities`,
global-infeasibility certificates, assumption-approval pause). Everything newer was preserved. Differences between the prose above and the code:

### 9.1 Verdicts and admission
- The live verdict set is `CERTIFIED_FEASIBLE`, `VERIFIED_FALSIFICATION`, `DEFINITIVE_INFEASIBILITY_CERTIFIED`, `FRONTIER_EXHAUSTED_CERTIFIED`,
  `REFUSED_UNSUITABLE`, `INCONCLUSIVE_UNVERIFIED` (+ project states `DRAFT`, `RUN_FAILED`). `CERTIFIED_SIM_VERDICTS` keeps the four names of Section 3.4, but
  `model/bioir.json` is only ever written for `CERTIFIED_FEASIBLE`, so in practice **only `CERTIFIED_FEASIBLE` workspaces are admitted**
  (`ARCHIVE_INCOMPLETE` otherwise). Rejection codes (all `ArchiveAdmissionError`, HTTP 422): `NOT_CERTIFIED`, `AUDIT_FAILED`, `ARCHIVE_INCOMPLETE`,
  `ARCHIVE_TAMPERED`, `ARCHIVE_STALE`, `ARCHIVE_MISSING`.
- Real BioIRs certify `target_archetypes = [EXACT_RATIONAL_CONSERVATION, CONIC_LP_FLUX]`; `ODE_PDE` / `CONVEX_ECM_ALLOCATION` archives therefore exist only for
  BioIRs that carry them (the tests re-target and re-seal a certified BioIR via `tests/support_sim_archive.py` to exercise those emitters).
- The manifest field is `schema_version` (not `schema`); the spec digest is `model_spec_seal`; `system_ir_seal` and `run_manifest_seal` bind the archive to the run.
  `model/system_ir.json` is now persisted for `CERTIFIED_FEASIBLE` runs (`RUN_ARTIFACTS` gains `sim_archive`).

### 9.2 REST / SSE (Section 5.1)
| Spec | Shipped |
|---|---|
| `GET /simulator` returns `422` for non-certified | Returns **`200 {ready:false, state:"LOCKED", code, detail}`** so the UI shows an honest locked state without a console error. `run`, `compile` and `download` return the typed `422`. |
| compile body `{target_lang, timeout_s, force_rebuild}` | `{target \| target_lang \| lang, wait, timeout_s, force_rebuild}`; `202` with `stream_id = simjob_<project>_<lang>_<ms>` when queued; `wait:true` blocks and returns **`200`** `{status, state, cache_hit}`. A `READY` target whose `cache_key` (`model_spec_seal \| toolchain version \| emitter version`) is unchanged is a **cache hit** (`200`, `cache_hit:true`, milliseconds, no new job); `force_rebuild:true` rebuilds anyway. A second request for a target that is already building joins that job. |
| SSE events | `sim_compile_queued`, `sim_compile_started`, `sim_compile_progress`, `sim_compile_completed`, `sim_compile_failed` (terminal), replayed with `Last-Event-ID`. |
| disabled function | `422 SIM_FUNCTION_DISABLED` (e.g. `trajectory` without `ODE_PDE`). |
| download of an unbuilt Rust/C++20 target | `409 SIM_TARGET_NOT_BUILT`; the Python zip is built on demand (<1 s). |
| errors | `ArchiveAdmissionError`/`SimArchetypeUnsupportedError` -> 422, `SimBuildTimeoutError` -> 504, `ExportLeakDetectedError` -> 409. |
- `/api/v1/projects/{id}/probe` is unchanged. The legacy `/export/sim?lang=python|rust|cpp20` and `biofax export-sim --lang ...` now serve the **sealed archive zip** (`application/zip`, byte-identical to `/simulator/download/{lang}`); an unbuilt Rust/C++20 target is `409 SIM_TARGET_NOT_BUILT`, an unknown language `400`, a failing audit `409`. `/api/v1/capabilities.exports.{python,rust,cpp20}` is derived from the real toolchain probe and `/api/v1/capabilities` carries `simulator_archive`.

### 9.3 Runtime semantics worth knowing
- `FIXED_POINT` and `MONTE_CARLO` are covered by the LP ABI only (no dedicated entry points).
- The ECM evaluation is a closed form at the geometric-mean reference concentration profile (enzyme mass, osmotic load, minimum driving force). It is the
  same formula in all three runtimes; the Rust target does **not** call Clarabel for it. `cpp20` stays fail-closed for `CONVEX_ECM_ALLOCATION`.
- MDF is informational (LP vertices may differ across solvers) and is never part of the parity gate.
- `bound_scan` and `trajectory` use the sealed `reference_flux`. The Rust/C++ `trajectory` reply carries `series: {}` (the gate compares the final pools and
  `rho_conv`); the UI draws the timecourse from the in-app oracle.
- Parity gate: one `batch` subprocess; 32 probes (26 in / 6 out of domain) + 7-point `sweep_1d` + 45-cell `bound_scan` (+ `trajectory` / ECM when active).
  Tolerances: flux `1e-4`, trajectory `1e-6`; the receipt (tag `0x32`) also records `trajectory_max_abs_err`, `ecm_max_abs_err`, `mdf_max_abs_err`.
  The UI badge shows `32/32 · Δ=<max|Δ|>` when every comparison matched (tooltip: `85/85 comparisons`).
- Standalone `verify_parity.py` builds Rust with an explicit `--target-dir <bundle>/target`, so a user-level `CARGO_TARGET_DIR` cannot redirect the binary.
- Cache GC: `biofax sim-archive gc --max-cache-mb 512` takes both the cache lock and the shared cargo-target lock, never touches project workspaces, sealed
  `sim_archive/*.zip`, or the shared `biofax_sim_cli`; order: stale temp dirs (>10 min) -> superseded runtime stages -> crate stage -> the standalone target's own build artifacts (binary, deps, fingerprints, incremental) -> the whole standalone target as a last resort.

### 9.4 UI (Section 5.2)
Shipped as `static/simulator.js` (new module, `window.SimWB`) + wiring in `app.js` + `styles.css`; no inline script, no `on*=`, no external URL, SVG built from strings
(no namespace URL literal). The Workbench keeps `pareto-chart`, `probe-glc`, `probe-mu`, `run-probe-btn`, `probe-output` for compatibility. Non-certified projects get
a locked card (Proof Indigo for `DEFINITIVE_INFEASIBILITY_CERTIFIED`, Amber for inconclusive/draft, Crimson for tamper). Sweep ranges re-clamp to the certified box on
*Reset to Certified Bounds*. `/pareto` now says "Switched to Simulator Workbench."; `/export sim rust|cpp20` points to `/sim compile <lang>`.

### 9.5 Measured on this machine (4 vCPU, Ubuntu 24.04, rustc 1.97, g++ 13.3, fresh cache)
| Metric | Result |
|---|---|
| Tier-1 seal (audit + spec + manifest) | 7 ms (`tier1_seconds` 0.006), SLA < 2 s |
| In-app median latency (TestClient, 7 runs) | probe 21 ms, sweep_1d(15) 43 ms, sweep_2d(8x6) 97 ms, sensitivity 55 ms, bound_scan(3 levels) 85 ms, pareto_query 35 ms |
| Python target | 0.6 s build, parity 85/85, max abs err 0.0 |
| Rust target | cold 15.6 s, **warm 2.3 s** (peak child RSS 204 MiB warm / 309 MiB cold, measured on the CLI), parity 85/85, max abs err 1.1e-8 |
| C++20 target | 5.1 s, parity 85/85, max abs err 6.75e-14 |
| `biofax_sim_cli --version` with an open stdin | ~2 ms |
| External `CARGO_TARGET_DIR=/tmp/biofax_ext_cargo_target`, cwd `/tmp/biofax_ext_cwd` | binary resolved there, Tier-1 + Rust + C++20 compiled, nothing written to the cwd |

### 9.6 Reconciliation after the SIM-01 ... SIM-19 audit fixes (as implemented)
- **Integrity.** `biofax audit`, `/audit` and `/export/bundle` verify `sim_archive/` (BLAKE3 `0x30`-`0x34`) with the verifier shared with `biofax sim-archive verify`
  (`service/archive_integrity.py`): `ARCHIVE_TAMPERED` -> exit `6` / `ok:false` / `409`. A non-empty `sim_archive/` without `SIM_ARCHIVE_MANIFEST.json` is
  `ARCHIVE_TAMPERED` and nothing is deleted; only `seal --force` re-seals destructively. The manifest must equal its canonical serialization byte for byte and rejects
  unknown keys, so a renamed defaulted key cannot slip past the seal. A corrupted `run_results.json` opens as `200` with `integrity:"TAMPERED"` (Crimson rail pill and
  locked card, never `SIM READY`).
- **Strict argument contract** (identical in-app, `python`, `rust`, `cpp20`; enforced by the negative-vector gate, 62 vectors, inside every compile): float arguments are
  finite JSON numbers (no `null`, booleans, strings, `NaN`, `Infinity`, overflow literals such as `1e999`); `steps` / `n_points` are JSON integers within range;
  `bound_overrides` is an object of `reaction -> [lb, ub]` with finite `lb <= ub`. Violations are `BAD_ARGUMENT` (`400` in-app); a non-object request is `BAD_REQUEST`.
  `verify_parity.py` prints the full stderr of a failed build and exits `3` (`INTEGRITY_SKIPPED`) when `blake3` is absent unless `--allow-skip-integrity` is given.
- **Portability.** The Rust runtime crate lives in the package (`biofax_agent/sim/rust_runtime`, shipped as package-data). `sim_rust.zip` carries a pruned runtime-only
  `Cargo.lock` (no `biofax_hypo_native`) and builds with `cargo build --release --locked`; the first build needs crates.io (or `cargo vendor`). Emission failures are typed `FAILED`
  outcomes, failed C++ builds leak no `cpp_sim_*` staging directory, sealed zips are `0644`.
- **Scope honesty.** The manifest records `growth_model` (`gam_atp_proxy` | `none`) and a chassis-specific `scope_qualifier`; with `growth_model:"none"` `mu_min` is
  informational and every response says so (`growth_note`, `mu_min_binding:false`). Responses for models carrying `MILP_THERMO_LOOPLESS` / `CHEMO_GRAPH_RULE_CHECK` include
  `scope_caveat` (LP-only evaluation) and the Workbench shows an Amber banner; the standalone targets stay fail-closed `422`.
- **Leak scanner.** Besides host paths (`/home/`, `/Users/`, `/root/`, `/tmp/`, `/content/`, `file://`, `C:\Users\`), credential regexes and symlink / unsafe-path members, it flags
  provider environment assignments such as `DEEPSEEK_API_KEY=` and the workspace, its parent, the packs directory and `$HOME` as literals.
- **Workbench state.** Every response is applied only if its `{projectId, seq}` token is still current; switching project blanks all result panes immediately. A
  `COMPILING`/`QUEUED` target is reattached by job id on hydration with a 2 s status-poll fallback (also after a server restart); `INTERRUPTED` offers Retry. Sweep /
  sensitivity / trajectory inputs are range-checked client-side with the same limits as the server.
