<h2 align="left">
  <img src="biofax_agent/static/biofax-emblem.svg" width="40" valign="middle" alt="Biofax-Agent Emblem">&nbsp;&nbsp;Biofax-Agent
</h2>

# In-Silico Formal Verification and Simulation Workspace for Metabolic Networks

Biofax-Agent is a local, offline-first workspace that uses an AI assistant to propose metabolic pathway designs and a completely separate, checksum-locked mathematical engine to verify every proposal against conservation laws, thermodynamics, and cellular resource limits. It exists because AI systems are good at suggesting biochemical routes and bad at proving they are physically possible, so the proposing and the proving are kept strictly apart.

---

## 1. What Biofax-Agent Is (Plain-English Overview)

Conventional computational and AI pathway tools usually work in one pass: they guess a biochemical route, then apply loose sanity checks afterwards. That lets three common classes of mistake slip through unnoticed:

- **Imbalanced reactions**, where atoms or electrical charge appear or vanish between the left and right sides of a reaction.
- **Thermodynamically uphill dead ends**, where a route is written down correctly but would never actually run in the direction required.
- **Unrealistic host-cell demands**, where the proposed pathway silently assumes more enzyme protein or more carbon than the cell could ever supply.

Biofax-Agent's answer is to split the work in two. The AI assistant proposes and refines hypotheses in plain text and structured drafts. A separate, locked verification engine then tests each proposal against exact conservation arithmetic, reaction rules, thermodynamic driving force, and host-cell budgets. The AI never writes the verification code, never relaxes the locked constraints, and never signs off on its own answer.

**Key benefits:**

- **Deterministic mathematical verification.** The same model and the same inputs always produce the same verdict, with no randomness in the proof path.
- **Local browser workspace, no coding required.** One command starts a workspace at `http://127.0.0.1:8000` that runs entirely on your own machine.
- **Hard dollar spending limits.** Every AI call reserves its worst-case cost in advance against a cap you set; the run stops cleanly rather than overspending.
- **Crash-resumable runs.** Progress is checkpointed to a local database, so an interrupted run can be picked up where it stopped.
- **Tamper-evident audit reports.** Certified results are cryptographically sealed with BLAKE3, and a single changed byte makes the audit fail.

---

## 2. Scope, Safety, and Scientific Boundaries

| What Biofax-Agent Does | What Biofax-Agent Does Not Do |
|---|---|
| Strictly in-silico constraint-based modeling and verification | Produces no DNA, RNA, or amino acid sequences |
| Operates only on six allow-listed benign industrial and model host profiles (Section 4) | Produces no plasmid maps, primers, or cloning designs |
| Checks exact atom and charge balance, thermodynamics, and resource budgets | Produces no chemical synthesis recipes or wet-lab instructions |
| Refuses out-of-scope or structurally impossible requests before any AI call is made | Does not certify that a pathway will actually express or function in a living cell |
| Produces sealed mathematical evidence and formal infeasibility proofs | Does not replace experimental validation |

Requests are screened before any paid AI call by a deterministic preflight check in `biofax_agent/control/preflight_scope.py`. It returns `REFUSED_UNSUITABLE` for a chassis outside the allow-list or a directive containing non-modeling terms (such as wet-lab protocol or pipetting language), and `REFUSED_IMPOSSIBLE` when the requested product carbon flux provably exceeds the carbon available from the declared feedstock uptake ceiling. Both refusals exit with code `3`.

**What certification means.** A certified verdict is a statement of **conditional mathematical feasibility** of the sealed computer model under its stated, recorded assumptions. It is never a claim about live biological expression in an organism.

---

## 3. How It Works (Without the Code Jargon)

### Separation of Ideas and Proof (Two-Boundary Design)

The AI assistant writes hypotheses and structured drafts. It does not write simulator code, does not edit the locked problem statement (`INIT_LOCK`), and does not decide whether its own proposal passed. All verification runs inside a frozen core directory, `biofax_agent/hypo_verify/`, whose contents are checksum-locked by `FROZEN_CORE.lock`. The test `tests/test_frozen_core.py` fails if a single byte of that core changes, and `tests/test_import_dag.py` enforces that the six architectural layers only ever import downward, never in a cycle.

### Layered Mathematical Checks

Every candidate model must pass, in order:

1. **Exact atom and charge balance** — `E · S = 0`, meaning every atom and unit of electrical charge entering a reaction must equal what leaves. This is computed in exact fractions, not decimals, so rounding can never hide an imbalance.
2. **Valid biochemical reaction rules** — the chemical transformation must match a known reaction pattern, with every atom accounted for across the arrow.
3. **Realistic thermodynamic driving force** — reactions must run downhill under pinned host cofactor ratios such as `NADH / NAD<sup>+</sup>` and `ATP / ADP`, with no energy-creating internal loops permitted.
4. **Host-cell growth and enzyme budgets** — the enzyme protein mass required, `g · gDW<sup>−1</sup>`, must fit inside the cell's total proteome budget `P<sub>tot</sub>` while still meeting the minimum growth rate `μ<sub>min</sub>`, and the total internal solute concentration must stay under an osmotic ceiling `C<sub>osm</sub>`.
5. **Dynamic stability where applicable** — for time-dependent models, the simulated trajectory must converge rather than oscillate or blow up.

### Counterexample-Guided Repair (Closed-Loop Search)

When a check fails, Biofax-Agent does not simply say no. The verifier returns a precise mathematical witness naming the exact cause: a missing proton `H<sup>+</sup>` in a specific reaction, the single uphill reaction that caps the thermodynamic driving force, or the enzyme that consumes an impossible share of the protein budget. The next cycle repairs that named cause instead of guessing again. If no repair can satisfy the locked constraints, the engine instead produces a formal proof that no valid route exists at all.

### Explicit Handling of Empirical Assumptions (Approve Assumptions and Run)

There is a hard line between two kinds of statement:

- **Pure mathematics** — exact conservation arithmetic and formal infeasibility proofs. These are certain, given the model.
- **Empirical estimates** — predicted reaction energies `Δ<sub>r</sub>G′°` and predicted enzyme turnover speeds `k<sub>cat</sub>`. These are estimates with real uncertainty, typically handled over an interval such as `[μ − 2σ, μ + 2σ]`.

Every empirical value that enters a model is isolated in an **assumptions ledger** and requires explicit human sign-off through the **Approve Assumptions and Run** button before certification can proceed, so a certified result always states plainly what it was conditioned on.

### The Three Project Documents

| Document | Status | Contents |
|---|---|---|
| `PATHWAY_DOSSIER.md` | BLAKE3 sealed, tag `0x16` | Verified mathematical facts, locked inputs, conditional assumptions, certified solutions, and formal infeasibility proofs only |
| `METABOLIC_SPEC.md` | Explicitly unsealed and exploratory | Human-readable guidance on binding limits and unverified next steps a researcher might consider |
| `PROGRESS_LOG.md` | Append-only record | Chronological log of cycles, diagnoses, and costs |

The split is the point: anything inside the sealed dossier has been machine-verified, and anything in the spec has not.

---

## 4. Supported Reference Host Profiles and Offline Data Packs

These are the exact allow-listed values for `--chassis-profile`, defined in `biofax_agent/schemas/bioir.py` and bundled under `biofax_agent/data_packs/bundled/gems/`:

| Profile ID | Organism or System | Modeling Scope |
|---|---|---|
| `ecoli_iML1515` | *Escherichia coli* | Standard industrial workhorse; aerobic and anaerobic central carbon metabolism |
| `yeast_Yeast9` | *Saccharomyces cerevisiae* | Industrial yeast; fermentative and respiratory routes |
| `bsub_iYO844` | *Bacillus subtilis* | Gram-positive secretion host with high maintenance demand |
| `cglu_iCW773` | *Corynebacterium glutamicum* | Amino acid and organic acid production host |
| `pput_iJN1463` | *Pseudomonas putida* | Solvent-tolerant host for aromatic and non-sugar feedstocks |
| `cell_free_ecoli` | Cell-free *E. coli* extract | No growth requirement; reduced proteome budget |

**Offline data packs.** At startup the loader in `biofax_agent/data_packs/loader.py` recomputes a BLAKE3 checksum for every pack file and compares it against `biofax_agent/data_packs/bundled/DATA_PACKS.lock` (seal tag `0x24`). A mismatch fails immediately rather than proceeding on altered reference data. The packs cover core genome-scale models, metabolite identifier indices, thermodynamic priors, and precursor supply envelopes, and they support zero-token lookups during a run.

**Honest scope note.** The packs shipped in this repository are a curated **offline prototype pack**, version `2026.1-offline-prototype`, generated reproducibly by `biofax_agent/data_packs/build_packs.py`. They are sufficient for the full verification pipeline and the bundled test suites, but they are not a complete ingestion of the upstream BiGG, MetaNetX, Rhea, eQuilibrator, or BRENDA databases. The builder script is the extension point for producing fuller packs.

---

## 5. Getting Started and Using the Local Web Workspace

### Prerequisites and Installation

Python 3.10 or newer is required (`pyproject.toml`). Rust is required for live verification: the 32-point differential parity check and the zero-token probe run in the compiled `biofax_sim_cli` binary, and `biofax serve` / `biofax run` refuse to start a run (error `NATIVE_RUNTIME_UNAVAILABLE`) without it.

```bash
git clone https://github.com/sys1own/biofax-agent.git
cd biofax-agent

python3 -m venv .venv
source .venv/bin/activate

pip install -e ".[dev]"
```

Core dependencies installed automatically: `pydantic`, `blake3`, `z3-solver`, `numpy`, `scipy`, `click`, `pyyaml`, `httpx`, `fastapi`, and `uvicorn`.

Two optional extras are available and are honestly optional; the engine runs without them and reports reduced capability rather than failing silently:

```bash
pip install -e ".[chem]"        # RDKit, for chemical graph and SMARTS reaction rule checks
pip install -e ".[exact-milp]"  # PySCIPOpt, for exact MILP solving and irreducible infeasible subsets
```

**Build the native runtime** (once, from the repository root; a plain `cargo build --release` builds `biofax_sim_cli`):

```bash
cargo build --release
```

`biofax_sim_cli` is resolved on every check in this order: `$BIOFAX_SIM_RUNTIME_BIN` (an explicit override that must point at an executable file; a broken value is an error, never ignored), then `--cargo-target-dir` / `$BIOFAX_CARGO_TARGET_DIR`, then `$CARGO_TARGET_DIR` (each as `{dir}/{release,debug}/biofax_sim_cli`), then the package-root `target/`, the current directory's `./target/`, the active Python environment's `bin/`, and `PATH`. If you build into an external `CARGO_TARGET_DIR` (Colab, CI caches), export the same variable (or pass `--cargo-target-dir`) when running `biofax serve`.

**API key.** Live AI calls read the `DEEPSEEK_API_KEY` environment variable. Set it in your shell; never write it into a file in the repository.

```bash
export DEEPSEEK_API_KEY="your-key-here"
```

Model prices in United States dollars per million tokens are read from `pricing.json` at the repository root, which currently covers the DeepSeek V4 models `deepseek-v4-pro` (reasoning, Stage A) and `deepseek-flash` (fast JSON projection, Stage B, thinking disabled) at their peak worst-case rates, including the discounted cached-input rates. The legacy ids `deepseek-chat` and `deepseek-reasoner` stay in `pricing.json` as aliases so existing configurations keep working. Live calls stream, so the Processing Log shows throttled `PROPOSE` heartbeats instead of going silent, and a response cut off at the completion limit is never used: the partial output is discarded, its cost is settled, and the cycle retries once with tighter framing before failing as `PROVIDER_TRUNCATED`.

**Optional spending ceiling.** The environment variable `BIOFAX_WEB_MAX_RUN_USD` caps the per-run budget any browser session may request. It defaults to `10.0` when unset.

### Launching the Local Workspace

```bash
biofax serve --projects-dir ./biofax_projects --host 127.0.0.1 --port 8000
```

Then open `http://127.0.0.1:8000` in your browser. The interface, including its mathematics renderer and all fonts, is served from your own machine; it makes no requests to any external site, and a strict Content Security Policy enforces that.

The `serve` command also accepts `--provider` (default `deepseek`), `--pricing`, `--packs` (a directory holding a valid `DATA_PACKS.lock`; default: the bundled prototype packs), and `--max-run-usd`. All of them are consumed: the provider, pricing and packs are wired into every run, and the server checks readiness at startup and on `GET /api/v1/capabilities` (`live` field). **Fail-closed behaviour:** if the API key, pricing file, data packs or native runtime are missing, **Run** and **Plan with Flash** return an explicit HTTP 503 with a stable error code (for example `PROVIDER_API_KEY_MISSING`) and an actionable hint, shown in a banner in the workspace. A run never degrades to canned or placeholder output; if the provider fails mid-run the run ends with a `run_failed` event and no dossier is written.

**What a run actually does.** **Run** returns immediately and a background worker executes the live CEGIS pipeline while the browser follows its server-sent events (SSE v2.0, replayable with `Last-Event-ID`, persisted so reloads show no duplicates). Every cycle makes real two-stage DeepSeek calls (reasoning prose, then JSON projection) metered by the `BudgetGovernor`, parses the proposed reaction network against the sealed species vocabulary (the verifier, not the model, adds feedstock/product/maintenance boundaries), and then verifies it with the frozen core and the deterministic solvers: exact rational elemental/charge conservation, exact energy-generating-cycle and thermodynamic-cycle tests, a HiGHS flux LP with exact residual, an exact Farkas infeasibility ray when the LP is empty, MDF thermodynamics, and 32-point Python/Rust parity. A refuted candidate is fed back to the proposer together with its network and an exact quantitative diagnosis. `PATHWAY_DOSSIER.md` (sealed, BLAKE3 `0x16`) records only what was verified; `METABOLIC_SPEC.md` stays unsealed.

**Scope of the verification (read this).** The bundled prototype packs contain curated metabolite, thermodynamic and energy (NGAM/GAM) data but no genome-scale reaction tables. The verified model is the LLM-proposed core network plus deterministic boundary reactions, so a certified verdict does not cross-check that those reactions exist in the host genome. ΔG°′ values proposed by the model are recorded as `LLM_INFERRED` assumptions and MDF results are labelled conditional. Growth is represented by the ATP-demand proxy `NGAM + GAM·μ`, available only for chassis whose pack carries a sealed GAM value (currently `ecoli_iML1515`).

### Step-by-Step Walkthrough of a Run

1. **Choose a host chassis profile** from the Chassis Profile selector at the top right. Only the six allow-listed profiles appear.
2. **Describe your modeling goal.** Fill the six-field interview (project name, aeration and batch regime, feedstock and uptake ceiling, target product, minimum growth `μ<sub>min</sub>`, and budget cap in dollars) plus the free-text directive. Click **Plan with Flash** (a real, metered Flash call) to review the structured constraints the planner derived and fill the form, or **Auto-fill and Run** to run with exactly the values you entered.
3. **Approve assumptions.** Whenever empirical parameters enter the model, the amber assumptions ledger appears; review each entry and click **Approve Assumptions and Run**.
4. **Monitor live progress.** The pipeline strip across the top of the workspace tracks the seven verification stages (Understand, Diagnose, Propose, Verify, Integrate, Simulate, Evaluate) alongside the cycle counter and settled spend against your cap. If the server stops mid-run, the project is shown as `RUN_FAILED` (`RUN_INTERRUPTED`); start the run again.
5. **Inspect results** across the five Inspector tabs: **Pathway Dossier**, **Metabolic Spec**, **Progress and Tree Log**, **Pareto and Probe**, and **Audit and Export**.
6. **Use the zero-token tools** after a run. Test new operating conditions instantly in the Pareto and Probe panel or with `/probe`, re-verify all cryptographic seals with `/audit`, and reach the download options with `/export`. These cost no AI tokens at all.

### Slash Commands

Implemented in `biofax_agent/static/app.js`; all are zero-token.

| Command | Effect |
|---|---|
| `/status` | Print the active project identifier and total project count |
| `/audit` | Open the Audit and Export tab and re-run full seal verification |
| `/dossier` | Open the sealed Pathway Dossier tab |
| `/spec` | Open the unsealed Metabolic Spec tab |
| `/log` | Open the Progress and Tree Log tab |
| `/pareto` | Open the Pareto and Probe tab |
| `/probe` | Run an instant zero-token point probe and show the result |
| `/export` | Open the Audit and Export tab |

---

## 6. Understanding Verdicts, Cost Protection, and Exports

### Verdicts and Exit Codes

Defined in `biofax_agent/schemas/exit_codes.py`.

| Exit Code | Name | Plain-English Meaning |
|---|---|---|
| `0` | `CERTIFIED_OK` | A feasible solution was verified, the trade-off frontier was fully explored, or an independent audit came back clean |
| `1` | `RUNTIME_OR_BUDGET_ERROR` | The run could not reach a conclusion: an unrecoverable error, an exhausted budget, or an inconclusive solve |
| `2` | `VERIFIED_FALSIFICATION` | **A positive mathematical result, not a failure.** The engine proved that no route can satisfy the locked constraints, and attached the formal certificate showing why |
| `3` | `PREFLIGHT_REFUSED` | The request was rejected before any AI call as out of scope (`REFUSED_UNSUITABLE`) or structurally impossible (`REFUSED_IMPOSSIBLE`) |
| `6` | `AUDIT_TAMPER_DETECTED` | A sealed artifact, the billing hash chain, or the run manifest no longer matches its recorded BLAKE3 seal |

Exit code `2` deserves emphasis. A verdict of `DEFINITIVE_INFEASIBILITY_CERTIFIED` means the system did its most valuable work: it proved a dead end is genuinely a dead end, with a machine-checkable certificate, so no laboratory time is spent discovering the same thing slowly.

### Cost Protection (BudgetGovernor)

Before every AI call, `biofax_agent/governance/budget_governor.py` reserves the worst-case dollar cost of that call against your cap and refuses the call outright if the reservation would not fit. Actual reconciled spend is then appended to a hash-chained ledger in a local SQLite database, so the recorded cost history cannot be edited after the fact without failing the audit. A protected reserve fraction, 12.5 percent by default, is held back so the final certification step can always run; when the cap is reached the run stops cleanly at a resumable checkpoint.

### Exports

| Export | What You Get |
|---|---|
| **SBML Level 3** | A standards-compliant SBML Level 3 Version 2 model file that opens in COBRApy, Escher, and other systems biology tools |
| **Audit Bundle (.zip)** | A sanitized, leak-scanned archive containing the sealed `PATHWAY_DOSSIER.md`, `METABOLIC_SPEC.md`, `PROGRESS_LOG.md`, `run_manifest.json`, and the SBML model, with host paths and secrets stripped |
| **Standalone simulator** | The sealed, parity-checked `biofax.sim_archive.v1` zip for one language: `sim_python.zip` (NumPy/SciPy HiGHS), `sim_rust.zip` (cargo, `--locked`; the first build needs crates.io unless you run `cargo vendor`) or `sim_cpp20.zip` (`g++ -std=c++20`). Each embeds the certified model's exact stoichiometry and bounds and answers `info`, `probe`, `sweep_1d`, `bound_scan`, `sensitivity` over JSON on stdin; `verify_parity.py` inside the zip re-checks it offline |

All exports are generated from the project's certified `model/bioir.json` and are refused (HTTP 404) until a run has certified a model; a workspace or archive that fails the offline BLAKE3 audit is refused with HTTP 409. The legacy `/export/sim?lang=python|rust|cpp20` endpoint and `biofax export-sim --lang ...` serve exactly the sealed archive zip that `/simulator/download/{lang}` serves. Python is built on demand; a Rust or C++20 zip must be compiled first (`/sim compile rust`, or `biofax sim-archive compile --target rust`), otherwise the answer is `409 SIM_TARGET_NOT_BUILT`. A model whose archetypes a language cannot reproduce (for example `MILP_THERMO_LOOPLESS`, or `CONVEX_ECM_ALLOCATION` in C++20) answers `422 SIM_ARCHETYPE_UNSUPPORTED`; no stub code is ever shipped. `biofax sim-archive verify` runs the same verifier as `biofax audit`.

---

## 7. Command-Line Quick Reference

Every command below exists in `biofax_agent/cli.py`.

```bash
# Launch the local web workspace (default host 127.0.0.1, default port 8000)
biofax serve --projects-dir ./biofax_projects --host 127.0.0.1 --port 8000

# Run the real live pipeline (needs DEEPSEEK_API_KEY and the native runtime; hard USD cap via --budget).
# Exit code follows the verdict: 0 certified, 1 inconclusive / runtime or provider error, 3 preflight refused.
biofax run --workspace ./my_run --chassis-profile ecoli_iML1515 --directive "Verify anaerobic glucose to ethanol pathway" \
  --feedstock "D-Glucose" --product "Ethanol" --uptake 10 --mu-min 0.2 --budget 0.75

# Show the latest checkpoint (cycle, mode, progress score)
biofax resume --workspace ./my_run

# Print the current checkpoint and billing chain status as JSON
biofax status --workspace ./my_run

# Offline audit of billing chain, INIT_LOCK, dossier (0x16), manifest, BioIR seal and data packs; exits 0 if clean, 6 on any tamper
biofax audit --workspace ./my_run

# Print the offline baseline simulation check for a chassis profile
biofax simulate --chassis-profile ecoli_iML1515

# Re-render the unsealed METABOLIC_SPEC.md from the workspace's real run results
biofax spec --workspace ./my_run

# Write the SBML L3 model and the sealed, parity-checked standalone simulator zip (python | rust | cpp20)
biofax export-sim --workspace ./my_run --lang python

# Verified simulator archive: verify (same verifier as `biofax audit`), seal, run, compile, prune the build cache
biofax sim-archive verify --project ./my_run --json
biofax sim-archive compile --project ./my_run --target rust
biofax sim-archive gc --max-cache-mb 512
```

---

## 8. Architecture, Repository Layout, and Development

### Architecture in Brief

- **Two-stage AI calls.** Stage A uses a reasoning model to produce a markdown hypothesis; Stage B uses a fast model to project that hypothesis into strict structured JSON filtered against a canonical entity allow-list. Prompt-cache hits on the shared prefix are priced at the discounted cached-input rate.
- **Ten universal mathematical archetypes.** Declared once in `biofax_agent/hypo_verify/ir/capabilities.py`: `ALGEBRAIC_CLOSURE`, `PARAM_SWEEP`, `ODE_PDE`, `FIXED_POINT`, `MONTE_CARLO`, `EXACT_RATIONAL_CONSERVATION`, `CONIC_LP_FLUX`, `MILP_THERMO_LOOPLESS`, `CONVEX_ECM_ALLOCATION`, and `CHEMO_GRAPH_RULE_CHECK`. Each maps to an explicit set of certified proof modes.
- **Staged three-pass BioIR compilation.** The canonical schema `biofax.bioir.v1` (`biofax_agent/schemas/bioir.py`) is compiled in three passes by `biofax_agent/hypo_verify/ir/bioir_compiler.py`: symbol table freeze, body binding against the frozen table, then numerical and dimensional validation before sealing.
- **Frozen verification core.** `biofax_agent/hypo_verify/` is byte-locked by `FROZEN_CORE.lock` and enforces all eight epistemic gates, `Φ<sub>lock</sub>`, `Φ<sub>nonvac</sub>`, `Φ<sub>pure</sub>`, `Φ<sub>fid</sub>`, `Φ<sub>active</sub>`, `Φ<sub>epistemic</sub>`, `Φ<sub>novel</sub>`, and `Φ<sub>nontrivial</sub>`, covering claim entailment, non-vacuity, observational purity, numerical fidelity with residual tolerance `10<sup>−9</sup>` and convergence rate `ρ<sub>conv</sub>`, mechanism coupling, proof bounds, non-duplication, and model dependence beyond the host baseline.
- **Compositional GEM wiring and four-level consistency gate.** `biofax_agent/composition/` splices heterologous reactions into the host model, and `biofax_agent/consistency/` applies four escalating levels: exact stoichiometry, physiological ranges, network-level loop and cycle detection by Tarjan strongly connected components, and refinement.
- **Deterministic Rust runtime.** `biofax_agent/sim/rust_runtime/` provides the conic and linear programming path through Clarabel.rs, optional HiGHS behind the `highs-ffi` Cargo feature, exact rational Farkas infeasibility certificates with `num-rational`, MPRK22 and ROS2 positivity-preserving integrators, Krawczyk fixed-point enclosures, and an NSGA-II frontier search. `biofax_agent/sim/parity_32pt.py` enforces a 32-point differential parity check against the Python oracle.
- **Isolated solver workers.** Z3, SCIP, and RDKit run in resource-limited subprocesses under `biofax_agent/sandbox/`, failing closed to `INCONCLUSIVE_UNVERIFIED` rather than guessing when an optional solver is absent.
- **Layer 3 and 4 search and governance.** `biofax_agent/control/` holds the epoch context compiler, the counterexample-guided loop, and the adaptive meta-controller; `biofax_agent/governance/` holds the AND/OR hypothesis tree with PUCT and expected information gain, the refutation ledger of all six certificate types, the non-gameable progress functional, and the `BudgetGovernor`.
- **Six-layer acyclic import DAG.** Schemas and storage at the base, then the frozen verification core, then composition and consistency, then control and governance, then service, then web. Imports only go downward, enforced by `tests/test_import_dag.py`.

### Repository Layout

```
biofax-agent/
├── biofax_agent/
│   ├── cli.py                  # Click CLI: serve, run, resume, status, audit, simulate, spec, export-sim
│   ├── schemas/                # biofax.bioir.v1, certificates, control contracts, exit codes, problem map
│   ├── storage/                # BLAKE3 sealing, hash chain, SQLite WAL state, run manifest
│   ├── hypo_verify/            # FROZEN CORE: IR compiler, 8 epistemic gates, total FSM, solvers, _native crate
│   ├── sandbox/                # Resource-limited Z3, SCIP, and RDKit subprocess workers
│   ├── data_packs/             # BLAKE3-verified offline prototype packs, loader, builder, verifier
│   ├── composition/            # Heterologous GEM wiring and Tarjan SCC analysis
│   ├── consistency/            # Four-level consistency gate and infeasibility prover
│   ├── control/                # Context compiler, CEGIS loop, meta-controller, preflight, DeepSeek provider
│   ├── governance/             # BudgetGovernor, hypothesis tree, refutation ledger, feedback transducer
│   ├── sim/                    # Python oracle, 32-point parity, SBML L3 and standalone exporters
│   ├── docs_writer/            # Sealed dossier, unsealed spec, append-only progress log
│   ├── service/                # Layer 5: project service, SSE v2.0 broker, zero-token probe service
│   ├── web/                    # FastAPI app with strict localhost Content Security Policy
│   └── static/                 # Zero-bundler browser workspace, emblem and favicons, vendored KaTeX and marked
├── biofax_agent/sim/rust_runtime/  # Deterministic Rust runtime: Clarabel, HiGHS, Farkas, MPRK22/ROS2, NSGA-II
├── tests/                      # Isolation gates, anti-gaming suite, controller suite, web API, live matrix
├── docs/audit/                 # LIVE_VERIFICATION_REPORT.md
├── pricing.json                # DeepSeek model pricing in USD per million tokens
├── FROZEN_CORE.lock            # Byte-level checksum lock for biofax_agent/hypo_verify/
├── Cargo.toml                  # Rust workspace
└── pyproject.toml              # Python package, extras, pytest markers, ruff configuration
```

### Running Tests and Verification Checks

```bash
# Rust runtime and native core tests
cargo test --release

# Structural isolation gates
pytest tests/test_import_dag.py tests/test_frozen_core.py tests/test_domain_isolation.py

# Full offline regression suite (excludes anything needing network access)
pytest -m "not live"

# Linter
ruff check biofax_agent tests

# Optional live tests against the DeepSeek API; requires DEEPSEEK_API_KEY and spends real money
pytest tests/test_live_biofax_deepseek.py -m live
```

The offline suite exercises the real pipeline, verifiers, solvers, writers and web layer with a scripted proposer (`tests/support_llm.py`, test-only; it still meters priced usage through the real `BudgetGovernor`). `tests/test_live_biofax_deepseek.py` runs the same pipeline against the real DeepSeek API with no scripting. Recorded results are in `docs/audit/LIVE_VERIFICATION_REPORT.md`.

---

## License

See `LICENSE`.
