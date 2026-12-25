# Verified Specification: Stratified Math-Resilience Layer (Track A) & Live Run Telemetry Fixes (Track B) for `biofax-agent`

> [!IMPORTANT]
> **Pre-Verification Verdict: PASS (100% Green)**
> Every design contract, operator implementation, subprocess isolation rule, SSE payload, and UI binding in this specification was prototyped, compiled, benchmarked, and end-to-end verified (including headless Chromium Playwright visual checks at `1440×900` and `1280×800`) in an isolated `/tmp` clone of `sys1own/biofax-agent` with **zero bytes modified** inside `biofax_agent/hypo_verify/` or `FROZEN_CORE.lock`.

---

## 1. Executive Summary & Pre-Verification Verdict

| Dimension | Verified Result |
| :--- | :--- |
| **Audited `HEAD` Commit SHA** | `6da13db777dcc53d675489e6cf0fb099071c0155` (`Stage A: first-attempt efficiency framing...`) |
| **`FROZEN_CORE.lock` Status** | **0 bytes changed** (`git diff --stat -- biofax_agent/hypo_verify/ FROZEN_CORE.lock` empty; `tests/test_frozen_core.py` 100% green) |
| **6-Layer Acyclic Import DAG** | **100% PASS** (`tests/test_import_dag.py`: zero upward, cyclic, or layer-skipping imports) |
| **Domain & Static UI Isolation** | **100% PASS** (`tests/test_domain_isolation.py`, `tests/test_sim_ui_static.py`, `tests/test_web_api_and_sse.py`, `node --check`) |
| **Cargo Dependencies Added** | **0** (pure-`std` Rust Cody `erf`/`erfc`, `thiele_eta`, `lambert_w0` inside `biofax_agent/sim/rust_runtime/`) |
| **`python-flint` Empirical Finding** | `python-flint==0.9.0` installs cleanly on Python 3.12 Linux; `flint.arb` natively provides `lambertw()` (no underscore), `erf()`, `erfc()`, `expm1()`, `log1p()`, `asinh()`, `acosh()`, `atanh()`, `coth()`, `mid()`, `rad()`, `contains(0)`. Absence fails closed with `ARB_WORKER_UNAVAILABLE -> INCONCLUSIVE_UNVERIFIED`. |

### Critical Ground-Truth Codebase Findings (Resolved in Spec)
1. **Rust Workspace Layout:** `crates/biofax_sim_runtime/` does **not** exist at `HEAD`. The Rust runtime workspace member lives at `biofax_agent/sim/rust_runtime/` (workspace root `Cargo.toml` lists `["biofax_agent/sim/rust_runtime", "biofax_agent/hypo_verify/_native"]`). `biofax_agent/sim/polyglot_emitters.py:223-236` (`runtime_source_names()` / `vendored_runtime_files()`) automatically globs every top-level `src/*.rs` in `biofax_agent/sim/rust_runtime/src/` into `sim_rust.zip` and invalidates `emitter_version()` automatically.
2. **C++20 Staging Whitelist:** `biofax_agent/sim/archive_builder.py:433` (`compile_cpp20_bundle`) stages an explicit filename allowlist (`("simulator.cpp", "model_data.hpp")`). Adding `biofax_math.hpp` to `emit_cpp20_bundle` **must** also add `"biofax_math.hpp"` to `archive_builder.py:433`.
3. **AST `eval()` Ban:** `tests/test_domain_isolation.py:21,35-49` forbids both bare `eval()` and attribute `.eval()` calls anywhere under `biofax_agent/**/*.py`. Use `eval_ast_safe`, `_evaluate_ast_arb`, etc.
4. **Inactive `cegis_loop.py`:** The web/live execution path runs exclusively through `RunManager -> LiveVerificationPipeline` (`biofax_agent/control/live_pipeline.py`), not `cegis_loop.py`.

### Verification Matrix

| Gate / Suite | Scope | Result |
| :--- | :--- | :--- |
| `cargo test --workspace --release` | 4 native tests + 11 runtime tests (incl. `hybrid_eval` unit tests) | **15 passed, 0 failed** |
| Structural & Security Gates | `test_import_dag.py`, `test_frozen_core.py`, `test_domain_isolation.py`, `test_sim_ui_static.py`, `test_web_api_and_sse.py` | **13 passed, 0 failed** |
| Full Offline Suite (`pytest -m "not live"`) | All existing tests + C++20 archive fix | **330 passed, 0 failed** (19 skipped, 2 live deselected) |
| Lint & JS Syntax | `ruff check .`, `node --check biofax_agent/static/{app,simulator}.js` | **0 errors, 0 warnings** |
| Track A Suite (`tests/test_math_resilience.py`) | `M1`–`M8` (registry/Q^7, zero-crash matrix, 32-pt parity, Lambert W0 inversion, Arb 64→256→1024 + exhaustion, missing `flint` + timeout, witness routing + quarantine, cleanroom `sim_{python,cpp20,rust}.zip` builds) | **8 passed, 0 failed** (`M8` cleanroom build + parity in `59.75s`) |
| Track B Suite (`tests/test_live_telemetry_sync.py`) | `T1`–`T3` + Playwright headless Chromium (`1440×900` & `1280×800`) | **2 passed, 0 failed** (0 console/page errors, 0 duplicate SSE rows) |

### Empirical Benchmarks

| Benchmark | Measured Result |
| :--- | :--- |
| **Standard `f64` untriggered overhead** (`5,000` compound `erf + thiele_eta + lambert_w0` evals) | Raw Python helpers: `3.99 µs/eval` · `eval_ast_safe(esc=False)`: `12.09 µs/eval` · `eval_ast_safe(esc=True, untriggered)`: `12.71 µs/eval` (**+0.62 µs/eval**, **0 ms** Arb subprocess overhead) |
| **`arb_worker.py` latency & peak RSS (64-bit)** | Cold `399.7 ms` / Warm `400.7 ms` · Child peak RSS `46.8 MB` |
| **`arb_worker.py` latency & peak RSS (256-bit cancellation)** | Cold `412.4 ms` / Warm `409.6 ms` · Child peak RSS `46.8 MB` |
| **`arb_worker.py` latency & peak RSS (1024-bit deep)** | Cold `446.3 ms` / Warm `395.1 ms` · Child peak RSS `47.0 MB` |
| **`arb_worker.py` dynamic ladder `64 → 256 → 1024`** | Certifies at 256 bits in `533.7 ms` cold / `459.7 ms` warm · Child peak RSS `47.0 MB` |
| **Pure-`std` Rust vs. Python 32-pt parity (`erf`)** | Max relative error **`1.538e-16`** (requirement: `< 1e-14`) |
| **Pure-`std` Rust vs. Python 32-pt parity (`erfc`)** | Max relative error **`2.540e-16`** (requirement: `< 1e-14`) |
| **Pure-`std` Rust vs. Python 32-pt parity (`thiele_eta`)** | Max relative error **`0.000e+00`** (bit-identical) |
| **Pure-`std` Rust vs. Python 32-pt parity (`lambert_w0`)** | Max relative error **`0.000e+00`** (bit-identical) |
| **Cleanroom `sim_python.zip` + `sim_cpp20.zip` + `sim_rust.zip` (`M8`)** | Full unzip + `g++ -std=c++20` + `cargo build --release` + `verify_parity.py` + `math_eval`: **`59.75 s`** total |

---

## 2. Track A Exact Implementation Specification (Layers A1–A4)

### Architectural Layer Placement (Zero DAG / Frozen-Core Violations)
- **Layer 0 (`biofax_agent/schemas/math_ops.py`, `biofax_agent/storage/sealing.py`):** Single-source `MATH_OP_REGISTRY`, `MathDomainError`/`MathErrorCode`, `ImplicitInversionSpec`, `UnsupportedMathWitness`, `ArbEvalRequest`/`ArbEvalResult`, and collision-free BLAKE3 tags `SealTag.ARB_BALL_RECEIPT = 0x25` and `SealTag.UNSUPPORTED_MATH_WITNESS = 0x26`.
- **Layer 1 (`biofax_agent/sandbox/arb_worker.py`, `limits.py`, `runner.py`):** Resource-bounded (`RLIMIT_CPU`, `RLIMIT_AS`, `RLIMIT_NOFILE`, `start_new_session=True` + `os.killpg(..., SIGKILL)` on timeout) arbitrary-precision ball worker backed by optional `python-flint`.
- **Layer 2 (`biofax_agent/hypo_verify/`):** **Untouched (read-only consumer of `BioUnit` and `UNIT_REGISTRY`).**
- **Layer 3 (`biofax_agent/composition/hybrid_wiring.py`, `biofax_agent/sim/rust_runtime/src/hybrid_eval.rs`, `biofax_agent/sim/templates/biofax_math.hpp`, `biofax_agent/sim/{sim_core.py,polyglot_emitters.py,archive_builder.py}`):** `HYBRID_SI_UNIT_REGISTRY`, `Q^7` AST/port typing (`E_HYBRID_UNIT_MISMATCH`), total-function Python/Rust/C++20 evaluators, verify-by-inversion, and standalone archive parity.
- **Layer 4 (`biofax_agent/governance/{feedback_transducer.py,refutation_ledger.py}`):** Transduces `UnsupportedMathWitness` into `RepairSufficientState(verdict_channel="NUMERICAL_OR_FORMULATION")` and hard-quarantines it from scientific `RefutationLedger`.
- **Layer 5 (`biofax_agent/control/preflight_scope.py`):** `preflight_check_math_ast()` intercepts unknown operators at `\$0.00` solver cost before solver dispatch.
- **Layer 6 (`biofax_agent/service/project_service.py`):** Exposes `math_resilience` (`arb_worker_available`, `arb_precision_ladder`, `registered_ops_count`, `new_primitives`) in `GET /api/v1/capabilities`.

### Layer A1 — Complete Single-Source `MATH_OP_REGISTRY` (25 Operators)

| Operator | Arity | `Q^7` Unit Rule | Real Domain Predicate | Monotonicity | Lowering Tier | New? |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `const` | 0 | `CONST_OR_VAR` | finite real literal | `INCREASING` | `EXACT_SMT` | No |
| `var` | 0 | `CONST_OR_VAR` | bound finite real variable | `INCREASING` | `EXACT_SMT` | No |
| `add` | 2..N | `HOMOGENEOUS_INPUTS` | finite operands; finite sum | `INCREASING` | `EXACT_SMT` | No |
| `sub` | 2 | `HOMOGENEOUS_INPUTS` | finite operands; finite diff | `BALL_ONLY` | `EXACT_SMT` | No |
| `mul` | 2..N | `MULTIPLICATIVE` | finite operands; finite product | `BALL_ONLY` | `EXACT_SMT` | No |
| `div` | 2 | `DIVISIVE` | `denom != 0`; finite quotient | `BALL_ONLY` | `EXACT_SMT` | No |
| `pow` | 2 | `POWER_RULE` (dimless exp; rational const if dim base) | `base < 0 => int exp`; `base == 0 => exp > 0` | `BALL_ONLY` | `INTERVAL_BALL` | No |
| `neg` | 1 | `UNARY_PRESERVE` | finite real | `DECREASING` | `EXACT_SMT` | No |
| `exp` | 1 | `DIMENSIONLESS_INPUTS` | `x <= 709.7827` | `INCREASING` | `INTERVAL_BALL` | No |
| `ln` | 1 | `DIMENSIONLESS_INPUTS` | `x > 0` | `INCREASING` | `INTERVAL_BALL` | No |
| `sqrt` | 1 | `SQRT_RULE` (`exps / 2`) | `x >= 0` | `INCREASING` | `INTERVAL_BALL` | No |
| `asinh` | 1 | `DIMENSIONLESS_INPUTS` | finite real | `INCREASING` | `INTERVAL_BALL` | No |
| `abs` | 1 | `UNARY_PRESERVE` | finite real | `UNIMODAL` | `EXACT_SMT` | No |
| `min` | 2..N | `HOMOGENEOUS_INPUTS` | finite operands | `INCREASING` | `EXACT_SMT` | No |
| `max` | 2..N | `HOMOGENEOUS_INPUTS` | finite operands | `INCREASING` | `EXACT_SMT` | No |
| `expm1` | 1 | `DIMENSIONLESS_INPUTS` | `x <= 709.7827` | `INCREASING` | `INTERVAL_BALL` | **Yes** |
| `log1p` | 1 | `DIMENSIONLESS_INPUTS` | `x > -1` | `INCREASING` | `INTERVAL_BALL` | **Yes** |
| `hypot` | 2 | `HOMOGENEOUS_INPUTS` | finite operands; finite `sqrt(x^2+y^2)` | `UNIMODAL` | `INTERVAL_BALL` | **Yes** |
| `logsumexp` | 2..N | `DIMENSIONLESS_INPUTS` | max-shifted `m + ln(sum(exp(x_i - m)))` | `INCREASING` | `INTERVAL_BALL` | **Yes** |
| `acosh` | 1 | `DIMENSIONLESS_INPUTS` | `x >= 1` | `INCREASING` | `INTERVAL_BALL` | **Yes** |
| `atanh` | 1 | `DIMENSIONLESS_INPUTS` | `|x| < 1` | `INCREASING` | `INTERVAL_BALL` | **Yes** |
| `erf` | 1 | `DIMENSIONLESS_INPUTS` | finite real | `INCREASING` | `INTERVAL_BALL` | **Yes** |
| `erfc` | 1 | `DIMENSIONLESS_INPUTS` | finite real | `DECREASING` | `INTERVAL_BALL` | **Yes** |
| `thiele_eta` | 1 | `DIMENSIONLESS_INPUTS` | finite `phi`; piecewise Taylor (`|phi| < 1e-4`) & asymptotic (`|phi| > 20`) | `UNIMODAL` | `INTERVAL_BALL` | **Yes** |
| `lambert_w0` | 1 | `DIMENSIONLESS_INPUTS` | `z >= -1/e` (`-0.36787944117144233`) | `INCREASING` | `VERIFY_BY_INVERSION` | **Yes** |

**Total-Function Error Taxonomy (`MathErrorCode` / Rust `MathEvalErrorCode` / C++20 `biofax_math::MathErrorCode`):**
`DivisionByZero`, `DomainViolation`, `Overflow`, `NonFinite`, `PrecisionCollapse`, `UnsupportedOperator`. Zero panics, zero `NaN`/`Inf` propagation in any language.

### Pure-`std` Rust & C++20 Numerics
- **`erf_std` / `erfc_std` (`biofax_agent/sim/rust_runtime/src/hybrid_eval.rs`):** W. J. Cody's 3-regime Chebyshev rational approximations (`|x| <= 0.46875`, `0.46875 < |x| <= 4.0`, `4.0 < |x| < 27.3`) with split `ysq = floor(16*y)/16` exponentiation to preserve full 53-bit mantissa accuracy (verified `1.54e-16` / `2.54e-16` max relative error). Zero Cargo dependencies added.
- **`thiele_eta` (Python, Rust, C++20):**
  - `|phi| < 1e-4`: 8th-order Taylor expansion $1 - \frac{\phi^2}{15} + \frac{2\phi^4}{315} - \frac{\phi^6}{1575} + \frac{2\phi^8}{31185}$ (eliminates $0/0$ cancellation).
  - `|phi| > 20`: exact asymptotic $\frac{3}{|\phi|} - \frac{3}{\phi^2}$ (eliminates `exp`/`sinh` overflow).
  - `1e-4 <= |phi| <= 20`: $\frac{3}{|\phi|} \left(\frac{1}{\tanh(|\phi|)} - \frac{1}{|\phi|}\right)$.
- **Standalone Polyglot Bundles:**
  - `biofax_agent/sim/rust_runtime/src/bin/biofax_sim_cli.rs` adds `--math-batch` alongside existing LP batch mode.
  - `biofax_agent/sim/templates/biofax_math.hpp` provides header-only C++20 total-function math primitives, emitted in `polyglot_emitters.py:emit_cpp20_bundle` and staged in `archive_builder.py:433`.
  - `sim_core.py`, `templates/standalone_main.rs`, and `templates/standalone_sim.cpp` each dispatch `{"function": "math_eval", "args": {"ast": ..., "env": ...}}`.

### Layer A2 — Verify-by-Inversion (`ImplicitInversionSpec`)
- `LAMBERT_W0_INVERSION_SPEC` defines `forward_residual_desc="w * exp(w) - z == 0 with w >= -1"`, `abs_tol=1e-13`, `rel_tol=1e-12`, `branch_point=-1/e`, `branch_proximity_tol=1e-6`, `escalates_to_arb=True`.
- Halley iteration (max 64 steps, branch-point Puiseux initial guess for `z < -0.3`, asymptotic `ln(z) - ln(ln(z))` for `z >= 1`) is **always** followed by deterministic forward residual verification $|w e^w - z| \le \varepsilon_{\text{abs}} + \varepsilon_{\text{rel}} |z|$. Failure raises `PrecisionCollapse` (escalatable to Layer A3).

### Layer A3 — Isolated Arbitrary-Precision Ball Oracle (`biofax_agent/sandbox/arb_worker.py`)
- **Subprocess Isolation:** Invoked via `run_isolated_worker("biofax_agent.sandbox.arb_worker", payload, limits)` with scrubbed env (`OMP/OPENBLAS/MKL_NUM_THREADS=1`, `PYTHONHASHSEED=0`), `RLIMIT_CPU=10s`, `RLIMIT_AS=2048MB`, `RLIMIT_NOFILE=128`, `start_new_session=True`, and hard `os.killpg(proc.pid, signal.SIGKILL)` on wall-clock timeout (`15.0s`).
- **Escalation Triggers (0 ms overhead on normal `f64` runs):** Escalates only when `eval_ast_safe(..., escalate_to_arb=True)` catches an `escalatable=True` `MathDomainError`: `Overflow`, `PrecisionCollapse` (cancellation condition number `> 1e10`), branch-point proximity (`|z - (-1/e)| <= 1e-6` for `lambert_w0`), or residual verification failure.
- **Dynamic Precision Ladder:** `64 -> 256 -> 1024` bits via `flint.ctx.prec`. Supports `mode="sign"` (`0 not in ball`), `mode="residual_inclusion"` (`0 in ball` with `rad <= tol`), and `mode="value"` (`rad <= tol`).
- **Fail-Closed & BLAKE3 Sealing:**
  - Ball still straddles 0 at 1024 bits -> `status="INCONCLUSIVE_UNVERIFIED"`, `reason_code="ARB_PRECISION_EXHAUSTED"`.
  - `python-flint` absent -> `status="INCONCLUSIVE_UNVERIFIED"`, `reason_code="ARB_WORKER_UNAVAILABLE"`.
  - Subprocess timeout -> `status="INCONCLUSIVE_UNVERIFIED"`, `reason_code="ARB_TIMEOUT"`.
  - Every receipt is JCS-sealed with `SealTag.ARB_BALL_RECEIPT (0x25)`.

### Layer A4 — `UnsupportedMathWitness` & CEGIS Reformulation Routing
- `check_ast_supported(ast_node, expression_path="$")` and `preflight_check_math_ast()` catch unknown operators or arity mismatches before solver dispatch (`solver_cost_usd = 0.0`).
- `transduce_certificate_to_rss(witness)` emits `RepairSufficientState(verdict_channel="NUMERICAL_OR_FORMULATION", violated_invariant_channel="MATH_FORMULATION_<reason>", allowed_repair_moves_channel=[...lowering hints..., "suggested_archetype:<arch>"])`:
  - Discontinuous switching (`step_fn`, `heaviside`, `sign`) -> `MILP_THERMO_LOOPLESS` binary indicator or bounded `logistic_sigmoid`.
  - Integral/PDE operators (`integral`, `quad`, `laplacian`) -> `ODE_PDE` discretization or `thiele_eta`.
  - Unsupported transcendentals (`bessel_j0`, `gamma`, custom ops) -> certified Chebyshev/rational envelope over locked domain box logged in `assumptions_ledger`.
- `RefutationLedger.record()` explicitly rejects `cert_type == "UNSUPPORTED_MATH_WITNESS"` with `FORMULATION_WITNESS_NOT_REFUTATION` so formulation errors never pollute scientific impossibility records.

---

## 3. Track B Exact Telemetry & UI Fix Specification

### Complete Root-Cause Table (Audited at `6da13db`)

| # | Symptom | Exact `file:line` Root Cause | Verified Fix |
| :--- | :--- | :--- | :--- |
| 1 | HUD stuck at `Cycle 0` throughout first `Propose` | `run_manager.py:361-363` (`run_started` omits `cycle`), `app.js:291` hardcodes `cycle: 0`, `live_pipeline.py:548` emits `step_log` without `_telemetry()`, and `app.js:293-301` ignores `data.cycle` in `step_log`. | Emit `cycle_started` + `_telemetry(cycle=cycle+1, stage="Propose", substage="stage_a")` immediately on cycle entry (`live_pipeline.py`); bind `cycle_started` and `step_log.cycle` in `app.js`. |
| 2 | Spend stuck at `\$0.0000` until *both* Stage A and Stage B complete | `budget_governor.py:117-180` had no telemetry callback; `live_pipeline.py:583` called `_telemetry()` only *after* `two_stage_json()` returned. | Add `BudgetGovernor.set_on_change(cb)` invoked on every `hold`/`settle`/`release`/`charge`; wire in `live_pipeline.py` to emit `telemetry` + `budget_update` immediately after Stage A settles (and surface `reserved_usd`). |
| 3 | Mid-run browser reload reverts to `Cycle 0` / `\$0.0000` | `project_meta.json` was never updated between `start()` and terminal state (`run_manager.py:364-411`); `GET /api/v1/runs/{id}` (`project_service.py:530-551`) returned only `{run_id, status, event_count}`. | Track live telemetry snapshot on `RunState`, sync `project_meta.json` on every telemetry/non-progress step, overlay `live_telemetry` in `GET /api/v1/projects/{id}`, and return full snapshot in `GET /api/v1/runs/{id}`. |
| 4 | Resumed runs silently drop SSE logs `1..K` | `project_service.py:758` assigns new `run_id` whose `event_id` restarts at `1`, while `app.js:131` used unscoped `"sse:" + entry.event_id` without clearing `seenLogIds` on resume/approve. | Scope `dedupKey` by `run_id`: `` `sse:${entry.run_id || state.activeRunId || "static"}:${entry.event_id}` ``. |
| 5 | Resumed runs clobber HUD to `Cycle 0` / `\$0.0000` and wipe `recent_logs` | `app.js:291` reset `cycle: 0, spent_usd: 0` unconditionally on `run_started`; `run_manager.py:364` overwrote `recent_logs=[]` even when `resume=True`. | Hydrate `initial_spent` and `initial_cycle` from `StateDB` on `resume=True`, preserve `recent_logs`, include `cycle`/`spent_usd` in `run_started`, and pass `reset: !d.resumed` in `app.js`. |
| 6 | Terminal non-completed runs & unexpected exceptions drop spend / `max_cycles` | `app.js:316-347` never called `setTelemetry` on `run_failed`/`run_paused`/`awaiting_assumptions`; `run_manager.py:390` only saved `spent_usd` for 3 exception types; `run_completed` omitted `max_cycles`. | Always save `db.billing_total_usd()` on any exception, emit `{cycle, max_cycles, spent_usd, reserved_usd, cap_usd, stage, timestamp}` on all terminal events, and call `setTelemetry` in every terminal handler + persist `state.telemetry` in `app.js`. |
| 7 | Double `EventSource` on reload & SSE leak across project switch | `app.js:888,902-903` subscribed twice (`selectProject` + `reattachActiveRun`); `selectProject` (`app.js:621-662`) never closed prior `EventSource` on switch and didn't reset HUD for non-completed projects. | Close prior `EventSource` on project switch, hydrate telemetry for all project states (`live_telemetry`/`results`/`meta`), and guard `reattachActiveRun` with `if (state.activeRunId !== runId || !state.eventSource)`. |
| 8 | Startup stage strip jumps backward (`Understand -> Diagnose -> Understand -> Diagnose`) | `live_pipeline.py:450,510,526` emitted `Understand` after `Diagnose`. | Emit `Understand completed` before `Diagnose active`, and emit `inherit`/`resume` under `Diagnose` so stages advance monotonically. |
| 9 | Step-count badge shifts on reload & `_fail` duplicate log row | `app.js:179` incremented `logCount` for live-only `progress` heartbeats; `run_manager.py:466` appended `event_id: None` on failure. | Exclude `status === "progress"` from `state.logCount`; publish `run_failed` first and record its real `ev.event_id` in `recent_logs`. |
| 10 | `Plan with Flash` spend invisible in HUD | `app.js:1183,1204` only logged `planner_cost_usd` in text. | Call `setTelemetry({ spent_usd: plan.planner_cost_usd, cap_usd: planCap, reserved_usd: 0 })` when planner returns. |

---

## 4. Verified File Inventory & Production Rollout Milestones (`M1–M4`)

### Exact Files to Add (7) & Modify (18)
- **New files (7):**
  1. `biofax_agent/schemas/math_ops.py` (L0)
  2. `biofax_agent/sandbox/arb_worker.py` (L1)
  3. `biofax_agent/composition/hybrid_wiring.py` (L3)
  4. `biofax_agent/sim/rust_runtime/src/hybrid_eval.rs` (L3 Rust)
  5. `biofax_agent/sim/templates/biofax_math.hpp` (L3 C++20)
  6. `tests/test_math_resilience.py` (`M1–M8`)
  7. `tests/test_live_telemetry_sync.py` (`T1–T3` + Playwright)
- **Modified files (18):**
  - Track A: `biofax_agent/storage/sealing.py`, `biofax_agent/sandbox/{limits.py,runner.py}`, `biofax_agent/sim/rust_runtime/src/{lib.rs,bin/biofax_sim_cli.rs}`, `biofax_agent/sim/{sim_core.py,polyglot_emitters.py,archive_builder.py}`, `biofax_agent/sim/templates/{standalone_main.rs,standalone_sim.cpp}`, `biofax_agent/governance/{feedback_transducer.py,refutation_ledger.py}`, `biofax_agent/control/preflight_scope.py`, `biofax_agent/service/project_service.py` (`list_capabilities`).
  - Track B: `biofax_agent/governance/budget_governor.py`, `biofax_agent/control/live_pipeline.py`, `biofax_agent/service/{run_manager.py,project_service.py}`, `biofax_agent/static/app.js`.

### Production Rollout Milestones onto `biofax-agent` `main`
- **Milestone M1 (Layer A1–A2 Registry & Polyglot Hardening):** Land `schemas/math_ops.py`, `storage/sealing.py`, `composition/hybrid_wiring.py`, `rust_runtime/src/hybrid_eval.rs`, `templates/biofax_math.hpp`, `sim_core.py`, `polyglot_emitters.py`, `archive_builder.py`. **Exit criteria:** `cargo test --workspace --release`, `M1–M4`, `M8`, `test_frozen_core.py`, `test_import_dag.py`, `test_domain_isolation.py` all 100% green.
- **Milestone M2 (Layer A3–A4 Arb Oracle & Witness Routing):** Land `sandbox/{limits.py,runner.py,arb_worker.py}`, `governance/{feedback_transducer.py,refutation_ledger.py}`, `control/preflight_scope.py`, `project_service.py` capabilities. **Exit criteria:** `M5–M7` 100% green both with and without `python-flint`.
- **Milestone M3 (Track B Live Telemetry & UI Sync):** Land `budget_governor.py`, `live_pipeline.py`, `run_manager.py`, `project_service.py`, `static/app.js`. **Exit criteria:** `T1–T3` + Playwright `1440×900` & `1280×800` + `test_sim_ui_static.py` + `test_web_api_and_sse.py` + `test_m3_lifecycle_and_intents.py` all 100% green.
- **Milestone M4 (Full Regression & Merge Gate):** Run `ruff check .`, `node --check biofax_agent/static/{app,simulator}.js`, `cargo test --workspace --release`, and `pytest -m "not live"` with zero regressions before merging to `main`.

---

## 5. Cleanup Verification
- **External repositories untouched:** `git -C /home/antigravity/sys1own/biofax-agent status -s` returned empty (0 modified/untracked files); zero `git push` commands executed.
- **Temporary servers stopped:** All `uvicorn` test servers and Chromium instances were cleanly terminated in test `finally` blocks.
- **Temporary workspace removed:** `/tmp/biofax_math_resilience_pretest_20261225_101853/` (including `cargo_target`, `venv`, and `screenshots`) removed cleanly after saving this specification.

---

## 6. Implementation Reconciliation Notes (landed against `HEAD` `13a7842`, spec audited at `6da13db`)

The specification above is preserved verbatim. These are the points where the landed implementation reconciles with, or deliberately deviates from, it.

**Reconciliation with newer `main` (nothing overwritten).**
- `composition/hybrid_wiring.py`, `rust_runtime/src/hybrid_eval.rs`, `schemas/hybrid.py`, `scc_solver.rs` and `SealTag` 0x40-0x45 already existed (hybrid mode). They were *extended*, not recreated: the evaluator, validator and unit checker are now driven by `MATH_OP_REGISTRY`; the existing hybrid tests (`test_hybrid_coupling.py`) pass unchanged.
- `SealTag.ARB_BALL_RECEIPT = 0x25` and `SealTag.UNSUPPORTED_MATH_WITNESS = 0x26` were free on `HEAD` (tag uniqueness is asserted in `tests/test_math_resilience.py`).
- Rust runtime workspace: `biofax_agent/sim/rust_runtime/`; the CLI gained `--math-batch`, all existing stdin modes are unchanged. `python-flint` 0.9.0 and Playwright Chromium were available.

**Deliberate deviations (measured).**
1. `thiele_eta` Taylor window: `|phi| < 0.1`, not `1e-4`. Measured against Arb, the closed form `3 (phi coth phi - 1) / phi^2` carries a 4.3e-8 relative error at `phi = 1e-4` (catastrophic cancellation); the 8th-order Taylor series is accurate to <= 7e-16 for `|phi| < 0.1` and the closed form is ~2e-14 just above it. The asymptote `3/|phi| - 3/phi^2` above 20 is as specified. Python, Rust and C++20 use the same constants.
2. `serde_json` enables its `float_roundtrip` feature (no new crate, no lockfile change; also in the emitted standalone `Cargo.toml`). Without it `serde_json` can parse a decimal 1 ulp off, which `erfc` amplifies by `2 y^2` (1.3e-14 at `y = 7.3`) and breaks the `< 1e-14` cross-language parity bound.
3. `telemetry` / `cycle_started` carry `substage: "stage_a"` **only in hybrid runs**: the existing default-off invariant (`test_h8_default_off_event_stream_has_no_substage`) says non-hybrid event streams carry no sub-stage metadata.
4. On resume with a parked (already-paid) candidate the HUD cycle is `next_cycle + 1`, the cycle that candidate belongs to, so a resumed run never displays a cycle behind the one it is finishing.
5. `ArbEvalResult.reason_code` additionally uses `ARB_RESIDUAL_VIOLATED` (a `residual_inclusion` ball provably outside tolerance) and `ARB_NOT_REPRESENTABLE` (certified value outside the f64 range); both fail closed to `INCONCLUSIVE_UNVERIFIED`.
6. `run_manager` stamps every persisted `recent_logs` row with its `run_id`, and `run_failed` is published with its real `event_id` *after* the project status is set to `RUN_FAILED` and the run slot is released (so a client reacting to the terminal event never sees a stale `RUNNING` project or hits `RUN_IN_PROGRESS`).
7. `sandbox/runner.py` now always leads the worker in its own session and SIGKILLs the process group on timeout for *all* isolated workers; `ResourceLimits.address_space_mb` (RLIMIT_AS) is opt-in so existing solver workers are unaffected. The Arb worker uses RLIMIT_CPU 10 s, RLIMIT_AS 2048 MB, RLIMIT_NOFILE 128, 15 s wall clock.

**Verification evidence** (see the pull request for pass counts): cross-language parity Rust vs Python over 32 deterministic points (`erf`, `erfc`, `thiele_eta`, `lambert_w0`); clean-room `sim_{python,cpp20,rust}.zip` unzip + build + `verify_parity.py` + `math_eval`; `tests/test_live_telemetry_sync.py` T1-T3 (Playwright Chromium at 1440x900 and 1280x800, zero console / page / HTTP errors, zero external requests); one bounded live DeepSeek smoke run (cap $0.40) confirming `Cycle 1` within 0.2 s of approval, non-zero HUD spend the moment Stage A settled, a clean mid-run reload and `biofax audit` exit 0.
