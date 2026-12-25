# Verified Hybrid Coupled-Modeling Transfer Specification (`artifax-agent` → `biofax-agent`)

> [!NOTE]
> All architectural claims, schemas, Rust solver routines, CLI/API contracts, UI layouts, and benchmarks in this specification were prototyped and pre-verified inside an isolated temporary workspace (`/tmp/biofax_hybrid_pretest_20261225_083835/`). No external checkout was modified and no commits were pushed to any remote.

---

## 1. Executive Summary & Pre-Verification Verdict

**Verdict: PASS — Implementation-Ready for `biofax-agent` `main` with Zero Edits to `FROZEN_CORE.lock`.**

An optional, default-off (`hybrid_mode=False`) **Hybrid Coupled Process-Engineering** module was prototyped across all six architectural layers of `biofax-agent` by transferring only the minimal mathematical/numerical primitives needed from `artifax-agent` (Deuflhard affine-invariant Newton + Type-II Anderson SCC solver, Tarjan SCC / Kahn BLT feedback tearing, Level 1–4 consistency gate structure, and dual sealed/unsealed technical specification patterns) while preserving every `biofax-agent` invariant.

### 1.1 Audited Repository Revisions & Core Invariants

| Repository / Invariant | Audited Ground Truth | Status |
| :--- | :--- | :---: |
| `sys1own/artifax-agent` `HEAD` | `c31a1933faab0272b8d1e985e9a5d1289137fb37` | Audited |
| `sys1own/biofax-agent` `HEAD` | `e312b167ab9b7e71ab24ce7e4e05676352f13e9e` | Audited |
| `FROZEN_CORE.lock` (`biofax_agent/hypo_verify/`) | **0 bytes modified** (`BioUnit` and `UNIT_REGISTRY` imported read-only from Layer 3) | **PASS** |
| 6-Layer Acyclic Import DAG (`tests/test_import_dag.py`) | Zero upward, cyclic, or layer-skipping imports across 8 new + 21 modified files | **PASS** |
| Domain & Symbol Isolation (`tests/test_domain_isolation.py`) | Strictly 5 allow-listed `HybridDomain` process-engineering values; zero `extensions/shbt`, `physics_profile`, `ImplicitMidpoint`, or in-process `eval`/`exec`/`sympify` | **PASS** |
| Default-Off Optionality (`hybrid_mode=False`) | Byte-identical `run_manifest.json` keys, zero default UI clutter, zero regression across all 192 baseline tests | **PASS** |
| Prototype Patch Footprint | 8 new files (3,254 LOC incl. tests) + 21 modified files (+1,461 / −91 LOC); 0 new Cargo crates | Verified |

### 1.2 Automated Verification Gate Summary

| Verification Gate | Command / Scope | Result |
| :--- | :--- | :---: |
| Rust Workspace Build & Unit Tests | `cargo test --workspace --release` (`biofax_hypo_native`: 4, `biofax_sim_runtime`: 12 incl. Newton/Anderson/SCC/fail-closed) | **16 passed, 0 failed** |
| Structural & Isolation Gates | `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/test_domain_isolation.py tests/test_sim_ui_static.py tests/test_web_api_and_sse.py` | **12 passed, 0 failed** |
| Offline Hybrid Suite (`H1–H8` + 5-Domain Parity) | `pytest tests/test_hybrid_coupling.py` | **10 passed, 0 failed** (17.03 s) |
| Full Offline Regression Suite | `pytest -m "not live"` (incl. Rust/C++20/Python standalone simulator archive cleanroom & parity) | **203 passed, 2 skipped, 0 failed** |
| Static Linter & JS Syntax | `ruff check .`, `node --check biofax_agent/static/{app,simulator}.js` | **0 warnings, 0 errors** |
| Playwright Headless UI (`1440×900` & `1280×800`) | 7 screen states × 2 viewports: 0 console errors, 0 page errors, 0 HTTP 4xx/5xx, 0 external requests, 0 horizontal overflow, exact 3-col grid alignment, SSE reload dedup | **PASS (both viewports)** |

### 1.3 Offline Hybrid Scenarios (`H1–H8`) Pre-Verification Table

| Scenario | Description | Observed Outcome | Status |
| :---: | :--- | :--- | :---: |
| **`H1`** | Backward compatibility (`hybrid_mode=False`) | `CERTIFIED_FEASIBLE`, manifest omits hybrid keys, no `model/hybrid_*.json`, `biofax audit` exit `0`, clean export bundle | **PASS** |
| **`H2`** | Tier-A downstream bioreactor sizing (`BIOREACTOR_TRANSPORT` on `ecoli_iML1515`) | Exact `Q^7` bridge to `k_L_a_s_inv` & `A_jacket_m2`, 0 cyclic SCCs, 32/32 parity (`max_rel_err = 1.88e-16`), zero-token `/probe` + `OUT_OF_CERTIFIED_DOMAIN`, `biofax audit` exit `0` | **PASS** |
| **`H3`** | Tier-B bidirectional feedback (`ELECTROCHEMICAL_CELL` on `ecoli_iML1515` & `cell_free_ecoli`) | 1 cyclic SCC detected by Tarjan & torn (`j_cell_A_m2`), converged via Deuflhard Newton/Anderson, 32/32 parity (`max_rel_err = 5.70e-16`), 20 joint Pareto pts | **PASS** |
| **`H4`** | Dimensional unit-bridge negative check | `mmol_gdw_inv_h_inv -> A_m_inv2` without Faraday/areal factors fails closed with `E_HYBRID_UNIT_MISMATCH` and HTTP `422 REFUSED_IMPOSSIBLE` at `\$0.00` spend | **PASS** |
| **`H5`** | Coupled interface infeasibility proof (`A_jacket_max_m2 = 0.005 m^2`) | Model feasible + hardware box feasible, Z3 QF_NRA MUS proves `COUPLED_INTERFACE_INFEASIBLE`, exit code `2`, sealed `0x44` receipt, audit clean | **PASS** |
| **`H6`** | Out-of-scope preflight rejection (`HYPERSONIC_REENTRY`, `BEAM_STRUCTURAL_SPAR`, `SIGNAL_PLL`) | HTTP `422 REFUSED_UNSUITABLE` on `/api/v1/plan` & `/api/v1/projects`, CLI exit code `3`, `0` LLM calls (`\$0.00` spend) | **PASS** |
| **`H7`** | Tamper detection & export hygiene | Single-byte flip in `model/hybrid_contract.json`, `model/hybrid_ir.json`, or `PATHWAY_DOSSIER.md` yields `biofax audit` exit `6` & HTTP `409`; clean bundle & standalone `simulator.py` pass leak-scan + self-check | **PASS** |
| **`H8`** | Empirical engineering priors approval gate | `hybrid_prior[j0_A_m2]` & `hybrid_prior[R_ohm_m2]` pause at `AWAITING_ASSUMPTIONS`; wrong digest gets HTTP `409 ASSUMPTIONS_DIGEST_MISMATCH`; valid digest certifies without re-buying candidate | **PASS** |

### 1.4 Measured Benchmarks (Isolated `/tmp` Run, Release Rust Runtime)

#### End-to-End Pipeline & Simulator Probe Latency

| Scenario | Pipeline Wall (s) | Sim Archive Init (s) | Zero-Token `/probe` Mean (ms, 5×) | Metabolic Parity Max `\|Δ\|` | Hybrid 32-Pt Parity Max Rel Err | Cyclic SCCs | Joint Pareto Pts | Peak RSS (MB) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`H1` Baseline (`hybrid_mode=False`)** | `1.7079` | `0.1817` | `53.49` | `8.32e-09` | N/A | `0` | `0` | `117.28` |
| **`H2` `BIOREACTOR_TRANSPORT` (Tier-A)** | `2.0933` (+0.385 s) | `0.1845` | `56.55` | `8.32e-09` | **`1.88e-16`** | `0` | `1` | `163.00` |
| **`H3` `ELECTROCHEMICAL_CELL` (Tier-B)** | `2.5036` (+0.796 s) | `0.2368` | `55.60` | `8.32e-09` | **`5.70e-16`** | `1` | `20` | `170.81` |

#### Standalone 32-Point Rust-vs-Python Differential Parity Across All 5 Domains

| Allow-Listed `HybridDomain` | Default `CouplingMode` | Cyclic SCCs | 32-Pt Parity Wall (ms) | Max Rel Err | Max Abs Err | Pass |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `ELECTROCHEMICAL_CELL` | `BIDIRECTIONAL_FEEDBACK` | `1` | `39.17` | `3.75e-16` | `5.82e-11` | **PASS** |
| `BIOREACTOR_TRANSPORT` | `DOWNSTREAM_SIZING` | `0` | `8.39` | `2.19e-16` | `4.55e-13` | **PASS** |
| `PHOTOREACTOR_OPTICS` | `DOWNSTREAM_SIZING` | `0` | `6.02` | `4.60e-16` | `2.84e-14` | **PASS** |
| `MICROFLUIDIC_SENSOR` | `DOWNSTREAM_SIZING` | `0` | `5.85` | `2.92e-16` | `7.28e-12` | **PASS** |
| `CONTINUOUS_FLOW_REACTOR` | `DOWNSTREAM_SIZING` | `0` | `6.55` | `2.03e-16` | `5.82e-11` | **PASS** |

---

## 2. Surgical Transfer Matrix (`artifax-agent` → `biofax-agent`)

Every component was audited against `tests/test_import_dag.py` and `tests/test_domain_isolation.py`.

| Category | Source (`artifax-agent` or existing `biofax-agent`) | Target (`biofax-agent`) | Rationale & Isolation Notes |
| :--- | :--- | :--- | :--- |
| **(a) Reuse Directly** | `biofax_agent/hypo_verify/ir/unit_algebra.py`: `BioUnit`, `UNIT_REGISTRY` | Imported read-only by `biofax_agent/composition/hybrid_wiring.py` | Provides exact `Q^7` SI rational exponent vectors with **zero edits** to `FROZEN_CORE.lock`. |
| **(a) Reuse Directly** | `biofax_agent/hypo_verify/` (all 5 archetypes, Pratt parser, Z3 ladder) | Unchanged | Existing frozen mathematical core remains 100% locked. |
| **(a) Reuse Directly** | `biofax_agent/governance/budget_governor.py`, `storage/state_db.py`, `service/sse_v2.py` | Reused natively by hybrid pipeline & SSE stream | Hybrid runs share exact USD cap enforcement, SQLite WAL checkpoints, and monotonic SSE v2.0 replay. |
| **(a) Reuse Directly** | `crates/biofax_sim_runtime/src/{lp_highs,exact_farkas,conic_clarabel,ode_mprk_ros2,fixed_point_krawczyk,nsga2_pareto}.rs` | Unchanged | Metabolic FBA/MDF/ODE/NSGA-II primitives remain untouched. |
| **(b) Port Minimal Logic** | `crates/artifax_sim_runtime/src/scc_solver.rs`: `NewtonParams`, `SolveFailure`, `SolveReport`, `Lu`, `fd_jacobian`, `deuflhard_newton`, `anderson`, `solve` | `crates/biofax_sim_runtime/src/scc_solver.rs` (329 LOC) | Pure `std` `f64` port (drops `libm`, zero new Cargo deps); provides Deuflhard damped Newton + Type-II Anderson + LU condition-number guard for Tier-B cyclic SCCs. |
| **(b) Port Minimal Logic** | `artifax_agent/composition/graph_solver.py` (Tarjan SCC + Kahn BLT + tearing) | `biofax_agent/composition/hybrid_wiring.py`: `_tarjan_scc`, `_kahn_layers`, `_greedy_tear_edges` | Deterministic SCC condensation & minimal feedback vertex tearing on `HybridEquationSpec` dependency graph. |
| **(b) Port Minimal Logic** | `artifax_agent/composition/rhs_expr.py`: `eval_rhs_ast` (safe JSON-AST evaluator) | `biofax_agent/composition/hybrid_wiring.py`: `eval_ast_safe`, `ast_free_vars`; `crates/biofax_sim_runtime/src/hybrid_eval.rs`: `eval_ast` | Total-function JSON-AST evaluator (`const`, `var`, `add`, `sub`, `mul`, `div`, `pow`, `neg`, `exp`, `ln`, `sqrt`, `asinh`, `abs`, `min`, `max`); zero `eval`/`exec`/`sympify`. |
| **(b) Port Minimal Logic** | `artifax_agent/consistency/{gate_l1_static,gate_l2_domain,gate_l3_physics,infeasibility}.py` (Level 1–4 pattern + Z3 MUS) | `biofax_agent/consistency/hybrid_gate.py`: `run_hybrid_consistency_gates`, `prove_hybrid_infeasibility` | Scoped strictly to process-engineering equations + Z3 QF_NRA MUS with 3-way origin attribution (`MODEL_INFEASIBLE` / `PROCESS_INFEASIBLE` / `COUPLED_INTERFACE_INFEASIBLE`). |
| **(b) Port Minimal Logic** | `artifax_agent/docs_writer/{dossier,tech_spec}.py` (sealed vs unsealed split) | `biofax_agent/docs_writer/hybrid_docs.py`: `build_hybrid_dossier_sections`, `write_hybrid_tech_spec` | Embeds sealed hybrid verification tables in `PATHWAY_DOSSIER.md` (`0x16`) and writes explicitly unsealed `HYBRID_TECH_SPEC.md` outside the manifest seal. |
| **(c) Newly Written** | N/A (new bridge contracts & schemas) | `biofax_agent/schemas/hybrid.py` (226 LOC), `biofax_agent/schemas/errors.py`, `biofax_agent/storage/sealing.py`, `biofax_agent/storage/manifest.py` | Frozen Pydantic v2 schemas (`HybridDomain`, `CouplingMode`, `PortBridgeSpec`, `HybridCouplingContract`, `HybridSystemIR`, `HybridInfeasibilityCertificate`, `HybridParityReceipt`) + BLAKE3 tags `0x40–0x45`. |
| **(c) Newly Written** | N/A (new `Q^7` bridge + 5 canonical templates) | `biofax_agent/composition/hybrid_wiring.py` (875 LOC) | `HYBRID_SI_UNIT_REGISTRY`, `verify_port_bridge_q7`, `wire_hybrid_system`, and canonical templates for all 5 allow-listed `HybridDomain` values. |
| **(c) Newly Written** | N/A (Python oracle + 32-pt parity + joint Pareto) | `biofax_agent/sim/hybrid_runtime.py` (474 LOC), `biofax_agent/sim/native_runtime.py`, `biofax_agent/sim/polyglot_emitters.py` | Python Deuflhard/Anderson reference oracle, SplitMix64 32-pt Rust/Python parity, NSGA-II joint Pareto filter, and `_RUNTIME_SRC` vendoring of `scc_solver.rs` + `hybrid_eval.rs`. |
| **(c) Newly Written** | N/A (pipeline, services, CLI, UI) | `control/{preflight_scope,live_pipeline}.py`, `service/{audit,probe_service,project_service,run_manager,sim_archive_service}.py`, `web/app.py`, `cli.py`, `static/{index.html,styles.css,app.js,simulator.js}` | End-to-end optional orchestration, empirical engineering priors pause/approval gate, zero-token coupled probing, and zero-bundler Obsidian/Steel-Cyan UI. |
| **(d) Excluded** | `artifax_agent/extensions/` (`shbt/`), custom profile packs, `physics_profile`, `beam_spar`, `hypersonic`, `colebrook`, `DiscreteTimeSystem`, `ImplicitMidpoint` (`crates/artifax_sim_runtime/src/ode.rs`), `optimizer.rs` (92 KB domain-specific NSGA-II), `vault_admission.py`, `gate_l4_supersession.py` | **Blocked** by `tests/test_domain_isolation.py` & `tests/test_sim_ui_static.py` | Explicitly out of scope; forbidden substrings (`artifax`, `shbt`, `physics`, `beam_spar`, `hypersonic`, `colebrook`, `ImplicitMidpoint`) remain blocked in package and static UI checks. |

---

## 3. Backend & Rust Runtime Specification

### 3.1 Layer 0 — Frozen Schemas & BLAKE3 Domain-Separation Tags

#### Collision-Free `SealTag` Allocation (`biofax_agent/storage/sealing.py`)

Audited existing tag blocks:
- `0x01–0x07`: Core IR & verification (`BIOIR`, `SYSTEM_IR`, `VERIFICATION_RECEIPT`, `SIMULATION_RESULT`, `PARITY_REPORT`, `CHECKPOINT_STATE`, `INIT_LOCK`)
- `0x10–0x18`: Workspace & documents (`RUN_MANIFEST` through `STANDALONE_SIM`)
- `0x20–0x24`: Refutation certificates & data-pack lock (`CERT_FARKAS` through `DATA_PACK_LOCK`)
- `0x30–0x34`: Verified simulator archive (`SIM_ARCHIVE_MANIFEST` through `SIM_EXPORT_BUNDLE`)

Newly allocated **disjoint block `0x40–0x45`**:

| Tag Name | Hex Value | Sealed Payload |
| :--- | :---: | :--- |
| `SealTag.HYBRID_CONTRACT` | `0x40` | `HybridCouplingContract` (excluding `contract_seal`) → `model/hybrid_contract.json` |
| `SealTag.HYBRID_SYSTEM_IR` | `0x41` | `HybridSystemIR` (excluding `hybrid_ir_seal`) → `model/hybrid_ir.json` |
| `SealTag.HYBRID_PARITY_RECEIPT` | `0x42` | `HybridParityReceipt` (32-point Rust-vs-Python parity) |
| `SealTag.HYBRID_DOSSIER` | `0x43` | Hybrid dossier section payload (also covered inside `PATHWAY_DOSSIER.md` `0x16`) |
| `SealTag.HYBRID_CERT_INTERFACE` | `0x44` | `HybridInfeasibilityCertificate` (Z3 QF_NRA MUS + origin) |
| `SealTag.HYBRID_SIM_RESULT` | `0x45` | Coupled simulation / probe snapshot receipt |

#### Frozen Pydantic v2 Schemas (`biofax_agent/schemas/hybrid.py` & `schemas/errors.py`)

- `HybridDomain(str, Enum)` & `ALLOWLISTED_HYBRID_DOMAINS` (exact 5-element tuple):
  1. `ELECTROCHEMICAL_CELL`
  2. `BIOREACTOR_TRANSPORT`
  3. `PHOTOREACTOR_OPTICS`
  4. `MICROFLUIDIC_SENSOR`
  5. `CONTINUOUS_FLOW_REACTOR`
- `CouplingMode(str, Enum)`: `DOWNSTREAM_SIZING` | `BIDIRECTIONAL_FEEDBACK`
- `InfeasibilityOrigin(str, Enum)`: `MODEL_INFEASIBLE` | `PROCESS_INFEASIBLE` | `COUPLED_INTERFACE_INFEASIBLE`
- `PortBridgeSpec`: `bridge_id`, `source_model_port`, `source_unit`, `target_engineering_var`, `target_unit`, `conversion_factors: tuple[tuple[str, float, str], ...]` (`(name, multiplier, si_unit)`), `offset: float = 0.0`, `proof_status: Literal["UNVERIFIED", "VERIFIED_Q7"]`
- `HybridVarSpec`: `name`, `unit`, `lo`, `hi`, `default_value`, `is_empirical_prior: bool = False`, `prior_source_tier: str`, `description`
- `HybridEquationSpec`: `eq_id`, `target_var`, `target_unit`, `expr_ast: dict[str, Any]`, `form: Literal["EXPLICIT", "RESIDUAL"]`, `domain_equation_label`
- `HybridObjectiveSpec`: `objective_id`, `metric_var`, `direction: Literal["MINIMIZE", "MAXIMIZE"]`, `unit`
- `HybridConstraintSpec`: `constraint_id`, `metric_var`, `comparator: Literal["<=", ">="]`, `threshold`, `unit`, `origin: Literal["MODEL", "PROCESS", "INTERFACE"]`
- `HybridCouplingContract`: `schema_version = "biofax.hybrid_contract.v1"`, `domain`, `coupling_mode`, `port_bridges`, `equations`, `hardware_vars`, `empirical_priors`, `objectives`, `constraints`, `contract_seal`
- `HybridSccBlock`: `block_id`, `kahn_layer`, `nodes`, `is_cyclic_scc`, `tear_edges`, `solver_strategy: Literal["SEQUENTIAL_EVAL", "DEUFLHARD_NEWTON_ANDERSON"]`
- `HybridSystemIR`: `schema_version = "biofax.hybrid_system_ir.v1"`, `bioir_seal`, `contract_seal`, `domain`, `coupling_mode`, `port_bridges`, `equations`, `hardware_vars`, `empirical_priors`, `objectives`, `constraints`, `scc_blocks`, `tear_variables`, `hybrid_ir_seal`
- `HybridInfeasibilityCertificate`: `cert_type`, `origin`, `method: Literal["Z3_QF_NRA_MUS", "INTERVAL_BND", "FARKAS_EXACT_Q"]`, `mus_labels`, `mus_expressions`, `detail`, `seal()` (`0x44`)
- `HybridParityReceipt`: `domain`, `coupling_mode`, `n_points`, `status_match`, `max_rel_err`, `max_abs_err`, `tolerance`, `passed`, `runtime_version`, `seal_hex` (`0x42`)
- Typed errors in `schemas/errors.py`: `HybridUnitMismatchError` (`code="E_HYBRID_UNIT_MISMATCH"`) and `HybridSolverError` (`code="E_HYBRID_SOLVER_FAILED"`).
- **Backward-Compatible Manifest & Lock**: `RunManifest` (`storage/manifest.py`) adds optional `hybrid_domain`, `hybrid_coupling_mode`, `hybrid_contract_seal`, `hybrid_ir_seal`, `hybrid_parity_seal` (all `None` by default) and excludes `None` hybrid keys in `to_canonical_dict()` so non-hybrid manifests remain **byte-identical** to `main`. `RunLock` (`control/live_pipeline.py`) adds optional `hybrid_contract: dict[str, Any] | None = None`, omitted from `as_dict()` when `None`.

### 3.2 Layer 3 — Exact `Q^7` Port Bridges, Tarjan SCC Wiring & Multi-Function Runtime

#### Exact `Q^7` Dimensional Conversion (`biofax_agent/composition/hybrid_wiring.py`)

`HYBRID_SI_UNIT_REGISTRY` extends `UNIT_REGISTRY` from frozen `biofax_agent/hypo_verify/ir/unit_algebra.py` with SI process-engineering dimensions (`A`, `A_m_inv2`, `V`, `ohm_m2`, `C_mol_inv`, `W`, `W_m_inv2`, `W_m_inv3`, `W_m_inv2_K_inv`, `Pa`, `Pa_s`, `mol_m_inv2_s_inv_Pa_inv`, `m2_g_inv`, `g_m_inv3`, `g_m_inv2`, etc.) using exact `Fraction` 7-tuples `(M, L, T, I, Θ, N, J)`.

`verify_port_bridge_q7(bridge)`:
1. Resolves `dim(source_unit)` and `dim(target_unit)` in `HYBRID_SI_UNIT_REGISTRY`.
2. Rejects any non-finite or zero conversion multiplier.
3. Computes $\mathrm{dim}_{\mathrm{out}} = \mathrm{dim}(\text{source}) \cdot \prod_k \mathrm{dim}(\text{factor}_k)$ via frozen `BioUnit.__mul__`.
4. Fails closed with `HybridUnitMismatchError` (`E_HYBRID_UNIT_MISMATCH`) if $\mathrm{dim}_{\mathrm{out}} \neq \mathrm{dim}(\text{target})$.
5. Returns a sealed copy with `proof_status="VERIFIED_Q7"`.

Verified `Q^7` bridge examples across the 5 domains:
- `BIOREACTOR_TRANSPORT`: `v_prod` `[M^-1, T^-1, N^1]` × `X_biomass` `[M^1, L^-3]` × `V_reactor` `[L^3]` × `ΔH_rxn` `[M^1, L^2, T^-2, N^-1]` × `(1/3.6e6)` `[1]` = `Q_metabolic_W` `[M^1, L^2, T^-3]` (`W`).
- `ELECTROCHEMICAL_CELL`: `v_prod` `[M^-1, T^-1, N^1]` × `biomass_areal` `[M^1, L^-2]` × `F` `[T^1, I^1, N^-1]` × `(z / 3.6e6)` `[1]` = `j_base_A_m2` `[L^-2, I^1]` (`A/m^2`).

#### Tarjan SCC & Feedback Tearing (`wire_hybrid_system`)

1. Verifies every `PortBridgeSpec` via `verify_port_bridge_q7`.
2. Builds the directed dependency graph among `HybridEquationSpec.target_var` nodes using `ast_free_vars(eq.expr_ast)`.
3. Runs Tarjan's SCC algorithm + Kahn topological condensation layering (`kahn_layer = 0, 1, ...`).
4. Any SCC with `|nodes| > 1` or self-loop (`target_var in deps(target_var)`) is marked `is_cyclic_scc=True`, assigned `solver_strategy="DEUFLHARD_NEWTON_ANDERSON"`, and greedily torn by highest in-degree node to record `tear_edges` and `tear_variables`.
5. Acyclic singletons are assigned `solver_strategy="SEQUENTIAL_EVAL"`.
6. Seals `HybridSystemIR` under `SealTag.HYBRID_SYSTEM_IR` (`0x41`).

#### Rust Runtime Updates (`crates/biofax_sim_runtime/`) & Critical Staging Requirement

- **`crates/biofax_sim_runtime/src/scc_solver.rs`** (329 LOC): Ported from `artifax_sim_runtime::scc_solver` using `std` `f64` (zero new dependencies in `Cargo.toml`): `Lu::factor` with partial pivoting and condition-number guard (`cond_max = 1e12`), `fd_jacobian`, `deuflhard_newton` (affine-invariant natural monotonicity damping, `lambda_min = 1e-6`), `anderson` (Type-II `m=6` fallback), and `solve` dispatcher returning `Result<SolveReport, SolveFailure>` (`SingularJacobian`, `IllConditioned`, `NonFinite`, `LineSearchFailed`, `MaxIters` — all fail closed).
- **`crates/biofax_sim_runtime/src/hybrid_eval.rs`** (292 LOC): Safe JSON-AST evaluator (`eval_ast`) + Kahn-ordered block evaluator (`solve_hybrid_point`, `solve_hybrid_batch`) dispatching cyclic blocks to `scc_solver::solve` on residual $r_k(x) = x_k - \text{eval\_ast}(\text{eq}_k, x)$ (or `eval_ast` directly for `RESIDUAL` equations).
- **`crates/biofax_sim_runtime/src/bin/biofax_sim_cli.rs`**: Backward-compatible JSON stdin dispatch: if `"hybrid_batch"` key is present, calls `hybrid_eval::solve_hybrid_batch`; otherwise routes to legacy LP/MDF/ODE/NSGA-II `"problems"` handler unchanged.
- **Critical Pre-Test Discovery (`biofax_agent/sim/polyglot_emitters.py:190`)**: `_RUNTIME_SRC` enumerates the `.rs` files vendored when compiling standalone Rust simulator archives (`sim_rust.zip`). Adding `"hybrid_eval.rs"` and `"scc_solver.rs"` to `_RUNTIME_SRC` is **mandatory**; without it, standalone Rust simulator archive builds fail with `E0583: file not found for module hybrid_eval / scc_solver`. Verified passing across all 5 Rust cleanroom archive tests after updating `_RUNTIME_SRC`.
- **32-Point Parity & Joint Pareto (`biofax_agent/sim/hybrid_runtime.py`)**: Deterministic SplitMix64 32-point sampling over the certified hardware hyperbox, solved by both Python reference oracle (`solve_hybrid_point_python`) and compiled Rust `biofax_sim_cli` (`solve_hybrid_batch_native`), gated at `tol = 1e-8` (acyclic) / `1e-6` (cyclic) and sealed under `SealTag.HYBRID_PARITY_RECEIPT` (`0x42`). `extract_joint_pareto` sweeps the hardware box across certified metabolic Pareto points (falling back to the certified nominal point `[{"v_prod": v_prod, "mu": lock.mu_min}]` for growth-free `cell_free_ecoli` chassis) and filters non-dominated solutions.

### 3.3 Layers 4 & 5 — Consistency Gate, Preflight, Pipeline & Services

- **`biofax_agent/consistency/hybrid_gate.py`**:
  - **Level 1 (Static & `Q^7`):** Validates `HybridDomain` allow-list membership, `Q^7` bridge closure, AST symbol closure, and non-degenerate hardware variable bounds (`lo < hi`, `default_value in [lo, hi]`).
  - **Level 2 (Domain & Topology):** Wires `HybridSystemIR` via Tarjan SCC; verifies cyclic consistency with `CouplingMode` and verifies nominal operating-point convergence (fail-closed `INCONCLUSIVE_UNVERIFIED` on any `SolveFailure`).
  - **Level 3 (Differential Parity):** Runs 32-point Rust-vs-Python differential parity (`run_hybrid_32pt_parity`); fails closed if any point diverges or exceeds tolerance.
  - **Level 4 (Feasibility & Z3 QF_NRA MUS Infeasibility Prover):** Checks all `HybridConstraintSpec` inequalities at the certified operating point and sweeps the hardware box; if no feasible coupled operating point exists, `prove_hybrid_infeasibility` encodes the metabolic certified flux interval, exact bridge equation, hardware variable box, empirical priors, and process constraints in Z3 (`Solver()` with `assert_and_track`), verifying individual model feasibility + individual hardware box feasibility before extracting the Minimal Unsatisfiable Subset (MUS) and emitting a sealed `HybridInfeasibilityCertificate` (`0x44`) with origin `COUPLED_INTERFACE_INFEASIBLE` (or `PROCESS_INFEASIBLE` if the hardware box itself is contradictory).
- **`biofax_agent/control/preflight_scope.py`**: Optional `hybrid_contract` parameter runs at `\$0.00` spend before any LLM call: rejects any domain outside `ALLOWLISTED_HYBRID_DOMAINS` with `PreflightRefusalError("REFUSED_UNSUITABLE", ...)` (HTTP `422` / CLI exit `3`) and any `HybridUnitMismatchError` with `PreflightRefusalError("REFUSED_IMPOSSIBLE", ...)` (`E_HYBRID_UNIT_MISMATCH`).
- **`biofax_agent/control/live_pipeline.py`**:
  - Emits `substage` metadata (`MODEL VERIFY`, `PROCESS CHECK`, `PORT BRIDGE`, `COUPLED SIM`) on `step_log` events when `lock.hybrid_contract` is set.
  - Injects every `HybridVarSpec` in `hybrid_contract.empirical_priors` into the empirical assumptions gate as `hybrid_prior[<name>]` (`group="ENGINEERING_PRIOR"`, `source_tier="HYBRID_EMPIRICAL_PRIOR"`). When unapproved, parks the candidate in SQLite WAL and pauses at `AWAITING_ASSUMPTIONS` until explicit approval with matching `assumptions_digest` (resuming without re-calling the LLM).
  - On `HybridInfeasibilityCertificate`, terminates immediately with `verdict = "DEFINITIVE_INFEASIBILITY_CERTIFIED"`, `exit_code = 2` (`BiofaxExitCode.VERIFIED_FALSIFICATION`), and seals `0x44` into `outcome.receipts`.
- **`biofax_agent/docs_writer/hybrid_docs.py` & `biofax_agent/service/`**:
  - Sealed sections (`Hybrid Coupled-Modeling — Port Bridges & Tarjan SCC Topology`, `Hybrid Process-Engineering Verification & Joint Metrics`, and `Coupled Infeasibility Proof (Z3 QF_NRA MUS)` when infeasible) are embedded into `PATHWAY_DOSSIER.md` (`0x16`).
  - `HYBRID_TECH_SPEC.md` is written explicitly **outside** `run_manifest.json` with a prominent `UNSEALED / EXPLORATORY` header.
  - `service/audit.py` verifies BLAKE3 seals on `model/hybrid_contract.json` (`0x40`) and `model/hybrid_ir.json` (`0x41`) whenever present in `run_manifest.json`, returning exit code `6` (`BiofaxExitCode.AUDIT_TAMPER_DETECTED`) on any 1-byte modification.
  - `service/probe_service.py` and `service/sim_archive_service.py` accept `hardware` / `hybrid_inputs` (or top-level hardware variable keys) on zero-token `probe`, stripping them before calling `sim_core`, evaluating `HybridSystemIR`, and raising `domain_status="OUT_OF_CERTIFIED_DOMAIN"` with per-variable violation strings when any setpoint leaves `[lo, hi]`.
  - `service/project_service.py` includes sealed `model/hybrid_contract.json` and `model/hybrid_ir.json` in `/export/bundle` after leak-scanning and audit gating, while omitting the `"hybrid"` key entirely from `proj["results"]` when `hybrid_mode=False`.

---

## 4. API, SSE v2.0, CLI & Zero-Bundler Web UI Specification

### 4.1 Backward-Compatible REST API & SSE v2.0 Extensions

| Endpoint | Backward-Compatible Extension |
| :--- | :--- |
| `GET /api/v1/capabilities` | Adds `"hybrid": {"enabled_by_default": false, "domains": [...5 domains...], "coupling_modes": ["DOWNSTREAM_SIZING", "BIDIRECTIONAL_FEEDBACK"]}` |
| `POST /api/v1/plan` | Accepts optional `hybrid_mode`, `hybrid_domain`, `hybrid_coupling_mode`, `hybrid_contract`, `hybrid_overrides`; appends `ENGINEERING_PRIOR` records to `assumptions_ledger` and returns `hybrid_preview` when enabled |
| `POST /api/v1/projects` | Accepts same optional hybrid fields; runs `$0.00` preflight (returns `422 REFUSED_UNSUITABLE` or `422 REFUSED_IMPOSSIBLE`); persists `hybrid_mode`, `hybrid_domain`, `hybrid_coupling_mode`, `hybrid_contract` in `project.json` |
| `GET /api/v1/projects/{id}` | Returns `hybrid_mode` (bool), `hybrid_domain`, `hybrid_coupling_mode`, `hybrid_tech_spec_md`, and `results.hybrid` (only present on hybrid projects) |
| `POST /api/v1/projects/{id}/probe` | Accepts optional `hybrid_inputs` / `hardware` dict; returns `llm_tokens_used: 0`, `domain_status`, `domain_check`, and `hybrid: {domain, coupling_mode, solver_status, max_residual, values, constraints}` |
| `GET /api/v1/projects/{id}/simulator` & `POST .../simulator/run` | Exposes `hybrid: {domain, coupling_mode, hybrid_ir_seal, hardware_vars, objectives, constraints}` on certified hybrid archives and supports hardware probing with `OUT_OF_CERTIFIED_DOMAIN` guardrails |
| `POST /api/v1/projects/{id}/spec` | Regenerates `METABOLIC_SPEC.md` plus unsealed `HYBRID_TECH_SPEC.md` (`hybrid_spec_path`, `hybrid_spec_content`) without invalidating BLAKE3 audit |
| `GET /api/v1/runs/{id}/events` (SSE v2.0) | `step_log` payloads optionally include `"substage": "MODEL VERIFY" \| "PROCESS CHECK" \| "PORT BRIDGE" \| "COUPLED SIM"`; monotonic `id:` and `Last-Event-ID` deduplication unchanged |
| `biofax_agent/web/app.py` | Maps `HybridUnitMismatchError` → HTTP `422` cleanly in middleware under existing strict CSP (`script-src 'self'`, `connect-src 'self'`, zero CDNs) |

### 4.2 CLI Extensions (`biofax_agent/cli.py`)

`biofax run` adds three optional flags (all default `None`, zero behavior change when omitted):
- `--hybrid-domain <ELECTROCHEMICAL_CELL|BIOREACTOR_TRANSPORT|PHOTOREACTOR_OPTICS|MICROFLUIDIC_SENSOR|CONTINUOUS_FLOW_REACTOR>`
- `--hybrid-mode <DOWNSTREAM_SIZING|BIDIRECTIONAL_FEEDBACK>`
- `--hybrid-spec <path/to/hybrid_contract.json>`

Exit codes remain canonical: `0` (`CERTIFIED_OK`), `1` (`RUNTIME_OR_BUDGET_ERROR`), `2` (`VERIFIED_FALSIFICATION`, incl. `COUPLED_INTERFACE_INFEASIBLE`), `3` (`PREFLIGHT_REFUSED`, incl. out-of-scope domain or `E_HYBRID_UNIT_MISMATCH`), `6` (`AUDIT_TAMPER_DETECTED`).

### 4.3 Zero-Bundler Web UI & Epistemic Color Discipline

#### Color Token Boundaries (`biofax_agent/static/styles.css`)

- **Bio-Teal (`#2DD4BF`)**: Cryptographically sealed / certified feasible evidence (`SEALED · BLAKE3 0x16`, active CEGIS pulse).
- **Proof Indigo (`#818CF8`)**: Certified infeasibility (`DEFINITIVE_INFEASIBILITY_CERTIFIED`, `#infeasibility-card`, Z3 MUS proof).
- **Amber (`#F59E0B`)**: Unsealed / exploratory boundary (`UNSEALED · EXPLORATORY`, `HYBRID_TECH_SPEC.md`, `ASSUMPTIONS PENDING`, `#sim-guardrail` `OUT_OF_CERTIFIED_DOMAIN`).
- **Rose (`#FB7185`)**: Halted / stalled / error states.
- **Steel-Cyan (`--hybrid-fg: #38BDF8`, `--hybrid-bg: rgba(56, 189, 248, 0.11)`, `--hybrid-border: rgba(56, 189, 248, 0.34)`)**: Restrained secondary accent exclusively for `HYBRID` badges, `#hybrid-panel` left border, sub-stage chips, and port-bridge pills — visually distinct from all four epistemic boundary colors.

#### Key New DOM IDs (`biofax_agent/static/index.html`, `app.js`, `simulator.js`)

| Surface | DOM IDs / Classes | Behavior |
| :--- | :--- | :--- |
| Composer Toggle & Panel | `#hybrid-mode-toggle`, `#hybrid-panel`, `.hybrid-grid` (3-col), `#hybrid-domain` (5 options), `#hybrid-coupling-mode`, `#hybrid-objective`, `#hybrid-var-1`, `#hybrid-var-2`, `#hybrid-limit`, `#hybrid-port-preview` | Default Off (`#hybrid-panel` hidden). Toggle On reveals aligned 3-column recessed panel and live `Q^7` port-mapping preview. |
| Approval Review Gate | `#assumptions-groups`, `.assumptions-group` | Groups empirical model priors (`Metabolic / Model Priors`) and engineering priors (`Process-Engineering Empirical Priors`) separately inside Amber approval card. |
| Stage Strip & Live Log | `#hybrid-substages`, `.hybrid-substage[data-substage]` | Displays `MODEL VERIFY`, `PROCESS CHECK`, `PORT BRIDGE`, `COUPLED SIM` chips under the 7-stage CEGIS pulse during hybrid runs; deduplicated across reload via monotonic SSE `id:`. |
| Inspector — Pathway Dossier | `#hybrid-dossier-card`, `#infeasibility-card` | Teal-bounded Port Bridge & Coupling card (model status, 32/32 parity `0x42`, `Q^7` bridge count, cyclic SCC badge, joint Pareto count); Proof Indigo card on `COUPLED_INTERFACE_INFEASIBLE` with MUS clauses. |
| Inspector — Metabolic Spec | `#spec-subtabs`, `.spec-subtab`, `#hybrid-spec-render` | Switches between `Metabolic Spec` and `Hybrid Tech Spec` strictly inside the Amber `UNSEALED · EXPLORATORY` trust box. |
| Inspector — Progress & Tree Log | `#log-refutations`, `.origin-badge` | Tags refutation certificates by failure origin (`MODEL` / `PROCESS` / `INTERFACE`). |
| Inspector — Simulator Workbench | `#hybrid-probe-controls`, `.hybrid-hw-input`, `#sim-guardrail` | Injects certified-bounds hardware inputs alongside `glucose_uptake` / `mu_min`, displays solved engineering output tiles, and triggers Amber `OUT_OF_CERTIFIED_DOMAIN` banner on OOB probes. |

> [!IMPORTANT]
> **Static UI Hygiene Invariants (`tests/test_sim_ui_static.py` & `tests/test_web_api_and_sse.py`):**
> Zero external URLs/CDNs/fonts, zero inline `<script>` or `on*=` attributes, zero inline `style=` attributes in `simulator.js`, every `$("id")` referenced in `simulator.js` must exist in `index.html`, and zero `artifax`, `\bshbt\b`, or `physics` substrings anywhere in `index.html`, `app.js`, `simulator.js`, or `styles.css`.

#### Visual Inspection Defects Caught & Fixed During Playwright Verification (`1440×900` & `1280×800`)

1. **Objective Input Right-Edge Clipping at `1280×800`**: In the initial capture (`1280x800_02_hybrid_toggle_on.png`), the preset objective string `"Max j_cell_A_m2, Min E_spec_J_mol (V_cell <= 2.2 V)"` clipped inside the 1/3-width column. **Fix:** Shortened all 5 `HYBRID_DOMAIN_PRESETS` objective labels (e.g., `"Max j_cell, V_cell <= 2.2 V"`) in `app.js` and re-verified zero clipping at both `1280×800` and `1440×900`.
2. **Probe Readout Tiles Echoed Inputs Instead of Solved Engineering Outputs**: In the initial capture (`1440x900_06_simulator_probe_oob.png`), `simulator.js` sliced the first two keys of `resp.hybrid.values`, displaying echoed inputs (`E_APPLIED_V`, `T_CELL_K`) rather than solved outputs. **Fix:** Filtered out `hardware_vars` and prioritized `objectives` and `constraints` metric variables in `simulator.js:runProbeMode()`, re-verified displaying `J_CELL_A_M2`, `E_SPEC_J_MOL`, and `V_CELL_V` in Amber under `OUT_OF_CERTIFIED_DOMAIN`.

---

## 5. Verified Test Suite & Production Milestone Plan

### 5.1 Test Specifications to Land on `main`

- **`tests/test_hybrid_coupling.py` (494 LOC, 10 parametrized tests)**: Offline deterministic coverage of `H1–H8` + `test_all_five_hybrid_domains_q7_and_32pt_parity` using `ScriptedProvider` + real frozen `hypo_verify` + real Rust `biofax_sim_cli` + real SQLite WAL + real BLAKE3 sealing.
- **`tests/test_domain_isolation.py` (+14 LOC)**: Narrowly appends `test_hybrid_domains_strictly_scoped_to_five_process_engineering_domains` asserting exact 5-member `HybridDomain` equality while keeping all legacy exclusion assertions untouched.
- **Playwright E2E Visual Regression**: Automated check across `1440×900` and `1280×800` verifying zero console/page/HTTP errors, zero external requests, zero horizontal overflow, exact 3-column grid geometry, SSE reload deduplication, Teal/Amber/Proof Indigo epistemic boundaries, and hardware OOB probe guardrails.

### 5.2 Production Rollout Milestones (`M1–M5`)

| Milestone | Scope & Target Files | Exit Criteria |
| :---: | :--- | :--- |
| **M1 — Schemas, Tags & Domain Guard** | `schemas/hybrid.py`, `schemas/errors.py`, `storage/sealing.py` (`0x40–0x45`), `storage/manifest.py`, `tests/test_domain_isolation.py` | `test_frozen_core.py`, `test_import_dag.py`, `test_domain_isolation.py`, and manifest backward-compatibility pass (`ruff` clean). |
| **M2 — `Q^7` Bridge, Tarjan SCC & Rust Runtime** | `composition/hybrid_wiring.py`, `sim/hybrid_runtime.py`, `sim/native_runtime.py`, `sim/polyglot_emitters.py` (`_RUNTIME_SRC`), `crates/biofax_sim_runtime/src/{scc_solver.rs,hybrid_eval.rs,lib.rs,bin/biofax_sim_cli.rs}` | `cargo test --workspace --release` (16/16 pass), all 5 `HybridDomain` templates pass 32-pt parity (`< 1e-10`), `test_sim_archive.py` Rust cleanroom builds pass. |
| **M3 — Consistency Gate, Preflight & Pipeline** | `consistency/hybrid_gate.py`, `control/preflight_scope.py`, `control/live_pipeline.py` | `H4` (`E_HYBRID_UNIT_MISMATCH`), `H5` (`COUPLED_INTERFACE_INFEASIBLE` exit `2` + `0x44`), `H6` (`REFUSED_UNSUITABLE` `\$0.00`), and `H8` (engineering priors approval gate) pass. |
| **M4 — Docs, Audit, Services, CLI & API** | `docs_writer/hybrid_docs.py`, `service/{audit,probe_service,project_service,run_manager,sim_archive_service}.py`, `web/app.py`, `cli.py` | `H1`, `H2`, `H3`, `H7` (1-byte tamper exit `6` + clean export hygiene) pass; full `pytest -m "not live"` passes with 0 regressions. |
| **M5 — Zero-Bundler Web UI & Visual Sign-Off** | `static/{index.html,styles.css,app.js,simulator.js}` | `test_sim_ui_static.py`, `test_web_api_and_sse.py`, `node --check`, and Playwright `1440×900` & `1280×800` pass with 0 console/HTTP/external/overflow errors. |

---

## 6. Cleanup & Workspace Isolation Confirmation

- **Isolated Workspace Only:** All cloning, Cargo builds (`CARGO_TARGET_DIR`), virtualenv creation, fixtures, benchmark runs, and headless Chromium screenshots were executed exclusively under `/tmp/biofax_hybrid_pretest_20261225_083835/`.
- **Zero External Modifications:** `/home/antigravity/sys1own/biofax-agent` was verified completely clean (`git status --short` returned empty), and zero pushes were made to any remote repository.
- **Process & Artifact Hygiene:** The temporary local `uvicorn` server started by the Playwright verification harness exited cleanly inside its `finally:` block, and `/tmp/biofax_hybrid_pretest_20261225_083835/` is removed after saving this specification at `/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/668d6687-e7d7-441b-8e3f-cc9f661d8bd8/VERIFIED_HYBRID_TRANSFER_SPEC.md`.


---

## 7. Implementation & Live-Verification Addendum (final, reconciled against `biofax-agent` `main`)

This addendum records how the pre-verified plan above was reconciled with `main` HEAD `6da13db` (the spec was prototyped on `e312b16`; every newer HEAD fix was preserved) and what the live verification (real DeepSeek provider, real Rust runtime, Playwright at 1440x900 and 1280x800) refined.

### 7.1 Reconciliation notes
- The Rust crate lives at `biofax_agent/sim/rust_runtime` (package `biofax_sim_runtime`), not `crates/biofax_sim_runtime`. `polyglot_emitters.runtime_source_names()` globs `src/*.rs`, so `hybrid_eval.rs` and `scc_solver.rs` are vendored into standalone Rust simulator archives automatically (locked by a test); no hard-coded `_RUNTIME_SRC` list exists to patch.
- BLAKE3 tags `0x40` to `0x45` were verified collision-free against `storage/sealing.py` before allocation. `biofax_agent/hypo_verify/` is byte-identical (`FROZEN_CORE.lock` green).
- Hybrid services live in `service/hybrid_service.py`; the zero-token hardware probe is wired through the module-level `run_archived_simulator` entry point so the HTTP and CLI surfaces share one code path.
- `tests/test_m4_portability.py::test_pyproject_package_data_ships_the_runtime_crate_and_a_real_wheel_contains_it` fails on pristine HEAD in network-restricted sandboxes (`pip wheel --no-build-isolation` setuptools error); it is an environment issue unrelated to this change.

### 7.2 Live-discovered refinements (each locked by an offline regression test)
1. **CLI probe parity (L3).** `biofax sim-archive run --args '{"hardware": ...}'` bypassed hybrid coupling and failed with `BAD_ARGUMENT` because only the HTTP method wrapped the core. Fix: one hybrid-aware module-level entry point (`run_archived_simulator`) used by both surfaces, including the `OUT_OF_CERTIFIED_DOMAIN` note. Test: `test_cli_sim_archive_run_accepts_hardware_setpoints_like_the_http_surface`.
2. **UI fail-closed (L5 design review).** With the Hybrid toggle on and no valid domain the UI used to fall back silently to a pure metabolic body. Fix: `withHybridFields` throws `HYBRID_DOMAIN_REQUIRED` and nothing is sent. Test: `test_hybrid_toggle_on_without_a_known_domain_fails_closed_in_the_ui`.
3. **Non-positive upper limits (L5).** A zero or negative hardware upper limit (for example `A_jacket_max_m2 = -5`) was accepted by plan/preflight and cost a planner call. Fix: `apply_overrides` refuses any `<=` limit that is not a positive number (HTTP `400`, CLI exit `3`, `$0.00`). Test: `test_h3_non_positive_upper_limit_is_refused_before_any_provider_call`.
4. **Probe tile order (visual, 1280x800).** Hybrid solved-output tiles (constraint values) now precede the metabolic tiles so they stay above the fold. Test: `test_hybrid_probe_tiles_precede_the_metabolic_tiles_so_solved_outputs_stay_above_the_fold`.
5. **Substage badge layout.** The sub-stage badge is rendered inside the `.log-msg` span so it never breaks the four-column log grid.

### 7.3 Live matrix (single session, settled USD from `run_results.json`)
| ID | Scenario | Verdict | Spend (USD) | Audit |
|---|---|---|---|---|
| L1 | Pure metabolic, toggle off (UI) | `CERTIFIED_FEASIBLE`, 1 cycle, no hybrid keys | 0.0874 | exit 0 |
| L2 | `BIOREACTOR_TRANSPORT`, aerobic glucose to succinate (UI, Plan with Flash, approve priors) | `CERTIFIED_FEASIBLE`, 2 cycles, parity 32/32 (max rel err 4.1e-16), 0 cyclic SCCs, joint Pareto 2 | 0.4372 | exit 0 (also after `/spec` refresh) |
| L3 | `ELECTROCHEMICAL_CELL` / `BIDIRECTIONAL_FEEDBACK` (CLI) | `CERTIFIED_FEASIBLE`, 1 cycle, 1 cyclic SCC torn at `j_cell_A_m2`, parity 32/32 (2.97e-15), joint Pareto 20 | 0.1082 | exit 0 |
| L4 | `A_jacket_max_m2 = 0.005` (UI x2, CLI x1) | `DEFINITIVE_INFEASIBILITY_CERTIFIED`, `COUPLED_INTERFACE_INFEASIBLE`, Z3 QF_NRA MUS of 12 clauses, `0x44` sealed; CLI exit 2 | 0.1512 + 0.1298 + 0.0973 | exit 0; simulator `NOT_CERTIFIED` / HTTP 422 |
| L5 | Out-of-scope domain, Q7 mismatch, bad limit, UI unknown domain, 1-byte tamper | refused / fail closed (HTTP 422 or 400, CLI exit 3, no POST for the UI guard); tampered dossier and tampered `hybrid_contract.json` copies exit 6 | 0.0000 | exit 6 on tamper |

Total settled live spend: about 1.01 USD (plus roughly 0.001 USD of Flash planner calls) against the 4.50 USD session ceiling. Zero HTTP 500 responses were observed; a mid-run browser reload replayed the log with zero duplicate event ids.
