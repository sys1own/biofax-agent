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
- **Verified simulator archive.** A certified model is archived as a sealed, parity-checked simulator that you can query for free in the Simulator Workbench or export as a standalone Python, Rust or C++20 program.
- **Optional hybrid coupled modeling (off by default).** A certified pathway can optionally be coupled to verified process-engineering equations (bioreactor transport, electrochemical cell, and three more domains) to size real hardware. Pure metabolic runs are unchanged and show none of this unless you switch it on (Section 6).

---

## 2. Scope, Safety, and Scientific Boundaries

| What Biofax-Agent Does | What Biofax-Agent Does Not Do |
|---|---|
| Strictly in-silico constraint-based modeling and verification | Produces no DNA, RNA, or amino acid sequences |
| Operates only on six allow-listed benign industrial and model host profiles (Section 4) | Produces no plasmid maps, primers, or cloning designs |
| Checks exact atom and charge balance, thermodynamics, and resource budgets | Produces no chemical synthesis recipes or wet-lab instructions |
| Refuses out-of-scope or structurally impossible requests before any AI call is made | Does not certify that a pathway will actually express or function in a living cell |
| Optionally couples a certified pathway to five allow-listed process-engineering domains (Section 6) | Never evaluates arbitrary user equations, extension packs or code; only a closed expression language is accepted |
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

### Explicit Handling of Empirical Assumptions (Approve Assumptions & Run)

There is a hard line between two kinds of statement:

- **Pure mathematics** — exact conservation arithmetic and formal infeasibility proofs. These are certain, given the model.
- **Empirical estimates** — predicted reaction energies `Δ<sub>r</sub>G′°` and predicted enzyme turnover speeds `k<sub>cat</sub>`. These are estimates with real uncertainty, typically handled over an interval such as `[μ − 2σ, μ + 2σ]`.

Every empirical value that enters a model is isolated in an **assumptions ledger** and requires explicit human sign-off through the **Approve Assumptions & Run** button before certification can proceed, so a certified result always states plainly what it was conditioned on.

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

Model prices in United States dollars per million tokens are read from `biofax_agent/pricing.json`, which ships inside the installed package (a copy is kept at the repository root and a test keeps the two identical) and can be overridden with `--pricing <file>` or the `BIOFAX_PRICING_FILE` environment variable. It currently covers the DeepSeek V4 models `deepseek-v4-pro` (reasoning, Stage A) and `deepseek-flash` (fast JSON projection, Stage B, thinking disabled) at their peak worst-case rates, including the discounted cached-input rates. The legacy ids `deepseek-chat` and `deepseek-reasoner` stay in `pricing.json` as aliases so existing configurations keep working. Live calls stream, so the Processing Log shows throttled `PROPOSE` heartbeats instead of going silent, and a response cut off at the completion limit is never used: the partial output is discarded, its cost is settled, and the cycle retries once with tighter framing before failing as `PROVIDER_TRUNCATED`.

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
2. **Describe your modeling goal in the Task Composer.** Start with the **Task Directive** (up to 8000 characters, with a live counter), then fill the **Essentials** (feedstock, uptake ceiling in mmol·gDW<sup>−1</sup>·h<sup>−1</sup>, target product, aeration regime) and **Constraints and Budget** (minimum growth `μ<sub>min</sub>` in h<sup>−1</sup>, minimum product flux in mmol·gDW<sup>−1</sup>·h<sup>−1</sup>, budget cap in USD, optional project name). Problems are shown inline next to the field and nothing is sent until every field is valid. For a chassis without a growth model (every profile except `ecoli_iML1515`) the growth floor is fixed at 0 and a quiet note says the run is pathway-only. A teal pill appears above the form whenever the directive carries an `@project:<id>` tag or the rail is set to Resume, Iterate or Ask, naming the parent project and the action; **Start fresh** removes it.
3. **Choose how to launch.** There are two buttons and no shortcut between them.
   - **Run Verification** (solid teal) launches immediately with exactly the values currently in the form. Nothing is filled in for you. If the model later proposes an empirical value, the run pauses at `AWAITING_ASSUMPTIONS` and waits for your approval (step 4).
   - **Plan with Flash** (outlined) makes one metered Flash call that proposes structured values and lists every assumption. It never starts a run. A **Plan Review** card (amber while any assumption is pending) shows each field next to your input and the planner's value, tagged `YOUR INPUT` or `LLM-SUGGESTED`; a number you typed is never replaced unless your directive states a different one. Clarifying questions appear as chips that re-plan when clicked. The card offers **Apply Plan to Inputs** (copies the plan into the form so you can edit it), **Approve Assumptions & Run** (sends the digest of exactly the ledger you reviewed and starts the run; the button reads **Run Planned Task** only when the ledger is empty) and **Cancel Plan** (closes the card and keeps your inputs). Editing any form field, including the chassis, the directive, or a hardware limit, immediately clears the approval and says so, so a stale approval can never launch changed inputs. The server enforces the same rule: a planned project is refused with HTTP 400 when the digest is missing and HTTP 409 when the digest, or any submitted parameter, differs from the plan you reviewed.
   - The Simulator Workbench button **Start New Verification Run with These Bounds** fills the composer with the explored uptake and growth floor, discards any earlier plan, and focuses the form; it never starts anything.
4. **Approve assumptions when asked.** Whenever the model proposes empirical parameters during a run (for example ΔG°′ estimates), the run pauses and the amber assumptions ledger appears; review each entry and click **Approve Assumptions & Run**. Only an explicit approval of that exact ledger resumes it.
5. **Monitor live progress.** The pipeline strip across the top of the workspace tracks the seven verification stages (Understand, Diagnose, Propose, Verify, Integrate, Simulate, Evaluate) alongside the cycle counter and settled spend against your cap. If the server stops mid-run, the project is shown as `RUN_FAILED` (`RUN_INTERRUPTED`); start the run again.
6. **Pick an action mode if you are working on an existing project.** The left rail switches between **Auto** (create a project and run; with an `@project:<id>` tag it creates a linked revision), **Resume**, **Iterate** (a linked revision that inherits the earlier refutations) and **Ask** (a read-only, zero-cost answer from the sealed results). Tag a project in the directive as `@project:<id>`.
7. **Stop or resume if needed.** The **Stop** button asks the worker to pause cooperatively at the next checkpoint boundary (the run becomes `RUN_PAUSED`, with its settled spend preserved); **Resume** continues from that checkpoint and re-buys nothing.
8. **Inspect results** across the five Inspector tabs: **Pathway Dossier**, **Metabolic Spec**, **Progress and Tree Log**, **Simulator Workbench**, and **Audit and Export**.
9. **Use the zero-token tools** after a run. Probe new operating conditions instantly in the Simulator Workbench or with `/probe`, re-verify all cryptographic seals with `/audit`, and reach the download options with `/export`. These cost no AI tokens at all.

### Live Processing Log

While a run is active, a Processing Log under the pipeline strip streams every step as a row (time, status icon, stage, message). Long model calls show a single throttled heartbeat row (elapsed seconds and an estimated token count) instead of flooding the log. The log is fed by the server-sent event stream (SSE v2.0): every event has a numeric id, the stream replays from the start (or from `Last-Event-ID`), and the browser de-duplicates by id, so reloading the page mid-run shows the same rows once. A project that was busy when the server stopped is shown as `RUN_FAILED` with the code `RUN_INTERRUPTED`.

### Simulator Workbench (Verified Simulator Archive)

A project that reaches `CERTIFIED_FEASIBLE` and passes the offline audit is archived as a two-tier simulator, schema `biofax.sim_archive.v1`:

- **Tier 1** is sealed automatically: the model specification and `SIM_ARCHIVE_MANIFEST.json` (BLAKE3 tags `0x30` to `0x34`) under `sim_archive/`. The project card then shows a **SIM READY** pill.
- **Tier 2** is compiled on demand: a standalone Python, Rust or C++20 program, built in a bounded subprocess and accepted only after its 32-point differential parity check against the sealed model.

The **Simulator Workbench** tab offers seven modes: **Point Probe**, **1D Sweep**, **2D Sweep**, **Bound Scan**, **Sensitivity**, **Trajectory** (enabled only for models with the dynamic archetype) and **Export and Build**. Every mode is zero-token. A query outside the certified INIT_LOCK region is still answered, but is labelled `OUT_OF_CERTIFIED_DOMAIN` in an amber banner with a one-click button to start a new verification run with those bounds. A tampered or stale archive is refused (`ARCHIVE_TAMPERED`, `ARCHIVE_STALE`) and the project is shown as `TAMPERED`.

### Slash Commands

Implemented in `biofax_agent/static/app.js`; all are zero-token.

| Command | Effect |
|---|---|
| `/status` | Print the active project identifier and total project count |
| `/audit` | Open the Audit and Export tab and re-run full seal verification |
| `/dossier` | Open the sealed Pathway Dossier tab |
| `/spec` | Open the unsealed Metabolic Spec tab |
| `/log` | Open the Progress and Tree Log tab |
| `/pareto` | Open the Simulator Workbench tab |
| `/probe [glucose_uptake=N] [mu_min=N]` | Run an instant zero-token point probe (aliases `glc`, `uptake`, `mu`) |
| `/sim status\|compile\|sweep\|scan` | Simulator Workbench actions: archive status, compile a target, 1D sweep, bound scan |
| `/export sbml\|bundle\|sim [python\|rust\|cpp20]` | Download the SBML model, the audit bundle or a standalone simulator |

---

## 6. Optional Hybrid Coupled-Modeling Tasks

### What hybrid tasks do, in plain English

A pure metabolic run answers "is this pathway physically possible inside the cell?". A hybrid run goes one step further and asks "what kind of equipment would that certified pathway need?". It takes the numbers that were just certified (for example, how fast the cell makes the product) and feeds them through verified process-engineering equations (for example, how much oxygen the culture takes up and how much heat the cooling jacket must remove) to check the hardware limits you chose.

Hybrid mode is **off by default** and optional. With it off, a run, its `run_manifest.json`, its results, the command line and the web page look exactly as described in the rest of this document, with no extra panels. You switch it on per project, and a project that does not switch it on never carries any hybrid field.

### The five supported process-engineering domains

Only these five domains exist. Any other domain name is refused before any AI call (see "Refusals" below).

| Domain | What it models, in everyday terms | Default coupling mode |
|---|---|---|
| `ELECTROCHEMICAL_CELL` | A bio-electrochemical cell: how much electrode current the product flux can drive, the voltage lost to reaction overpotential and to resistance in the liquid | `BIDIRECTIONAL_FEEDBACK` |
| `BIOREACTOR_TRANSPORT` | A stirred bioreactor: the oxygen transfer rate (kLa) the culture needs and the cooling-jacket area that removes its metabolic heat | `DOWNSTREAM_SIZING` |
| `PHOTOREACTOR_OPTICS` | A light-driven culture: how deep light penetrates the broth and how much lamp power is needed | `DOWNSTREAM_SIZING` |
| `MICROFLUIDIC_SENSOR` | A microfluidic biosensor chip: flow rate, pressure drop across the channel and detectable signal | `DOWNSTREAM_SIZING` |
| `CONTINUOUS_FLOW_REACTOR` | A chemostat-style reactor: dilution rate, product concentration and the margin before the culture washes out | `DOWNSTREAM_SIZING` |

Each domain ships a fixed, reviewed template of equations, hardware variables (each with a safe range), constraints (for example a maximum cooling-jacket area) and objectives. You can change the hardware limits, not the equations.

### Downstream sizing versus bidirectional feedback

- **Downstream sizing** (`DOWNSTREAM_SIZING`) is feed-forward: the certified metabolic output goes in, and the hardware numbers come out, one equation after another. It is the default for four of the five domains.
- **Bidirectional feedback** (`BIDIRECTIONAL_FEEDBACK`) is a closed loop: the hardware state also pushes back on the answer (in the electrochemical cell, the cell voltage depends on the current, and the current depends on the voltage). The system finds such loops automatically with Tarjan strongly connected components, cuts each loop at a minimal set of "tear" variables, orders the remaining blocks, and solves the loop numerically with a damped Newton method (with Anderson acceleration as a fallback) on the tear variables only. The mode you request must match the domain's structure: asking for the wrong one is refused with a clear message rather than silently changed.

### Unit-bridge verification in exact Q<sup>7</sup>

Every number crossing from the metabolic model into the process equations passes through a **port bridge** that converts units, for example from mmol per gram dry weight per hour to mol per kilogram per second. Each bridge, and every equation, is checked for dimensional consistency in the exact seven-dimensional rational unit space Q<sup>7</sup> (mass, length, time, current, temperature, amount of substance, luminous intensity), using the frozen core's unit registry read-only. If a bridge does not balance, the request fails closed with `E_HYBRID_UNIT_MISMATCH` (verdict `REFUSED_IMPOSSIBLE`, HTTP `422`, command-line exit `3`) before any AI call is made, at zero cost.

### Grouped engineering-prior sign-off

Process equations contain empirical constants (for example a heat-transfer coefficient or an oxygen solubility). These are listed as **engineering priors** and are never trusted silently. When a hybrid run needs approval, the amber review card shows two groups: **Metabolic priors** (sealed-pack values and LLM-inferred energies) and **Engineering priors** (one entry per empirical constant, with its allowed range). Click **Approve Assumptions & Run** to sign off both groups together; the approval is tied to the digest of exactly that list. A proof that a design is impossible does not need your sign-off, because it holds for every value in the stated ranges.

### Three kinds of infeasibility proof

When the coupled problem has no solution, the run ends with the verdict `DEFINITIVE_INFEASIBILITY_CERTIFIED` (exit code `2`), a positive result. The proof says where the conflict comes from:

| Origin | Meaning |
|---|---|
| `MODEL_INFEASIBLE` | The metabolic side alone cannot meet the locked requirements (the existing Farkas-certificate path) |
| `PROCESS_INFEASIBLE` | The hardware box and process equations alone cannot meet the hardware constraints |
| `COUPLED_INTERFACE_INFEASIBLE` | Each side is feasible on its own, but together they conflict at the interface (for example, the certified product flux needs more cooling-jacket area than the limit allows). Proved with a Z3 nonlinear real arithmetic minimal unsatisfiable subset, or a sound interval bound where Z3 cannot encode a function. Sealed with tag `0x44` |

In the web workspace a certified coupled-interface proof appears as an indigo card in the Pathway Dossier tab, and its row in the Progress and Tree Log carries an `INTERFACE` origin badge. No simulator is archived for an infeasible result. If a solver cannot decide, the run ends `INCONCLUSIVE_UNVERIFIED` and nothing is certified.

### The two-document trust wall

| Document | Status | Hybrid content |
|---|---|---|
| `PATHWAY_DOSSIER.md` | BLAKE3 sealed (`0x16`) | A sealed hybrid section: the contract (`0x40`), the system wiring (`0x41`), the 32-point Rust/Python parity receipt (`0x42`), and the hybrid dossier seal (`0x43`) |
| `HYBRID_TECH_SPEC.md` | **Explicitly unsealed**, never listed in `run_manifest.json` | Engineering guidance and trade-offs for a person to read; refreshing it can never break an audit |

In the web workspace the sealed hybrid result is a teal card in the Pathway Dossier tab, and the unsealed document is under **Metabolic Spec**, then **Hybrid Tech Spec**, framed in amber.

### How to run a hybrid task in the web workspace

1. Start `biofax serve` as usual. Switch on **Hybrid Coupled Modeling** under the Task Composer fields. A three-column panel opens: pick the process domain (column 1, with its coupling mode and objectives), optionally enter a hardware limit (column 2), and read the Q<sup>7</sup> port preview (column 3). Turning the switch back off hides the panel and returns the composer to a pure metabolic run.
2. Write a directive that still names a metabolic goal, and click **Plan with Flash** (or **Run Verification** to run with only your own values). The Plan Review card shows the planner's proposal next to your input, the port preview lists each bridge with its exact Q<sup>7</sup> status, and the ledger lists the biological and engineering priors; nothing starts until you click **Approve Assumptions & Run**.
3. Run. While it works, a row of sub-stages (`MODEL VERIFY`, `PORT BRIDGE`, `COUPLED SIM`, `PROCESS CHECK`) sits under the pipeline pulse, and log rows carry the same tag.
4. If the run pauses at `AWAITING_ASSUMPTIONS`, review both groups and click **Approve Assumptions & Run**.
5. Open the Pathway Dossier (teal hybrid card, or indigo proof card), **Metabolic Spec** then **Hybrid Tech Spec**, and the Simulator Workbench.
6. In the Simulator Workbench, the Point Probe gains hardware setpoint fields (each shows its certified range). Probing is zero-token. A setpoint outside the certified range is still solved, but is labelled `OUT_OF_CERTIFIED_DOMAIN` in the amber banner. Solved outputs (constraint values) are shown as tiles; the setpoints you typed are inputs and are not repeated as results.

### How to run a hybrid task on the command line

```bash
biofax run --workspace ./hybrid_run \
  --directive "Verify aerobic glucose to succinate, then size oxygen transfer and the cooling jacket" \
  --feedstock "D-Glucose" --product "Succinate" --aeration aerobic_batch \
  --hybrid-domain BIOREACTOR_TRANSPORT --hybrid-mode DOWNSTREAM_SIZING \
  --accept-inferred-assumptions --budget 0.75
```

- `--hybrid-domain` opts in (one of the five domains). Without it, no hybrid code runs.
- `--hybrid-mode` is `DOWNSTREAM_SIZING` or `BIDIRECTIONAL_FEEDBACK` and must match the domain.
- `--hybrid-spec FILE` takes a JSON file: either a small object of overrides by name (for example `{"A_jacket_max_m2": 0.5}`) or a full contract, which is Q<sup>7</sup>-verified before anything runs.
- `--accept-inferred-assumptions` signs off both prior groups. Without it the run pauses and prints a digest for `biofax resume --approve-assumptions DIGEST`.
- After a certified run, probe hardware setpoints at zero cost: `biofax sim-archive run --project ./hybrid_run --function probe --args '{"hardware": {"V_reactor_m3": 2.0}}'`.

### Refusals and fail-closed behaviour

| Situation | Result |
|---|---|
| A domain outside the five (for example a structural or aerodynamic one) | `REFUSED_UNSUITABLE`, HTTP `422`, exit `3`, zero cost |
| A bridge or equation that does not close in Q<sup>7</sup> | `E_HYBRID_UNIT_MISMATCH` as `REFUSED_IMPOSSIBLE`, HTTP `422`, exit `3`, zero cost |
| Hybrid fields sent without the opt-in, an unknown override name, or an upper limit that is zero or negative | HTTP `400` before any AI call; never silently ignored |
| A solver failure, timeout or provider error | `INCONCLUSIVE_UNVERIFIED` or `RUN_FAILED`; nothing is certified |
| A single changed byte in any sealed hybrid artifact | `biofax audit` exits `6` |

---

## 7. Understanding Verdicts, Cost Protection, and Exports

### Verdicts and Exit Codes

Defined in `biofax_agent/schemas/exit_codes.py`.

| Exit Code | Name | Plain-English Meaning |
|---|---|---|
| `0` | `CERTIFIED_OK` | A feasible solution was verified, the trade-off frontier was fully explored, or an independent audit came back clean |
| `1` | `RUNTIME_OR_BUDGET_ERROR` | The run could not reach a conclusion: an unrecoverable error, an exhausted budget, or an inconclusive solve. Also `biofax audit` and `biofax sim-archive verify` on a workspace that does not exist or holds nothing sealed yet ("nothing to audit") |
| `2` | `VERIFIED_FALSIFICATION` | **A positive mathematical result, not a failure.** The engine proved that no route can satisfy the locked constraints, and attached the formal certificate showing why |
| `3` | `PREFLIGHT_REFUSED` | The request was rejected before any AI call as out of scope (`REFUSED_UNSUITABLE`) or structurally impossible (`REFUSED_IMPOSSIBLE`) |
| `6` | `AUDIT_TAMPER_DETECTED` | A sealed artifact, the billing hash chain, or the run manifest no longer matches its recorded BLAKE3 seal, or a sealed member of an existing run was removed. Never used for a workspace that is simply absent |

Exit code `2` deserves emphasis. A verdict of `DEFINITIVE_INFEASIBILITY_CERTIFIED` means the system did its most valuable work: it proved a dead end is genuinely a dead end, with a machine-checkable certificate, so no laboratory time is spent discovering the same thing slowly.

### Cost Protection (BudgetGovernor)

Before every AI call, `biofax_agent/governance/budget_governor.py` reserves the worst-case dollar cost of that call against your cap and refuses the call outright if the reservation would not fit. Actual reconciled spend is then appended to a hash-chained ledger in a local SQLite database, so the recorded cost history cannot be edited after the fact without failing the audit. A protected reserve fraction, 12.5 percent by default, is held back so the final certification step can always run; when the cap is reached the run stops cleanly at a resumable checkpoint.

### Exports

| Export | What You Get |
|---|---|
| **SBML Level 3** | A standards-compliant SBML Level 3 Version 2 model file that opens in COBRApy, Escher, and other systems biology tools |
| **Audit Bundle (.zip)** | A sanitized, leak-scanned archive containing the sealed `PATHWAY_DOSSIER.md`, `METABOLIC_SPEC.md`, `PROGRESS_LOG.md`, `run_manifest.json`, and the SBML model, with host paths and secrets stripped (hybrid runs also include `HYBRID_TECH_SPEC.md`, `model/hybrid_contract.json` and `model/hybrid_ir.json`) |
| **Standalone simulator** | The sealed, parity-checked `biofax.sim_archive.v1` zip for one language: `sim_python.zip` (NumPy/SciPy HiGHS), `sim_rust.zip` (cargo, `--locked`; the first build needs crates.io unless you run `cargo vendor`) or `sim_cpp20.zip` (`g++ -std=c++20`). Each embeds the certified model's exact stoichiometry and bounds and answers `info`, `probe`, `sweep_1d`, `bound_scan`, `sensitivity` over JSON on stdin; `verify_parity.py` inside the zip re-checks it offline |

All exports are generated from the project's certified `model/bioir.json` and are refused (HTTP 404) until a run has certified a model; a workspace or archive that fails the offline BLAKE3 audit is refused with HTTP 409. The legacy `/export/sim?lang=python|rust|cpp20` endpoint and `biofax export-sim --lang ...` hand out the same sealed archive zip that `/simulator/download/{lang}` serves, but they differ on an unbuilt target. The HTTP routes never compile: Python is built on demand, while an unbuilt Rust or C++20 archive answers `409 SIM_TARGET_NOT_BUILT` until it is compiled (`/sim compile rust`, or `biofax sim-archive compile --target rust`). The CLI `biofax export-sim --lang rust` compiles the target on demand (a first Rust build needs crates.io unless vendored) and exits `0` once it is sealed and parity-checked. A model whose archetypes a language cannot reproduce (for example `MILP_THERMO_LOOPLESS`, or `CONVEX_ECM_ALLOCATION` in C++20) answers `422 SIM_ARCHETYPE_UNSUPPORTED`; no stub code is ever shipped. `biofax sim-archive verify` runs the same verifier as `biofax audit`.

---

## 8. Command-Line Quick Reference

Every command below exists in `biofax_agent/cli.py` (`biofax --help` lists `audit`, `export-sim`, `resume`, `run`, `serve`, `sim-archive`, `simulate`, `spec`, `status`).

```bash
# Launch the local web workspace (default host 127.0.0.1, default port 8000)
biofax serve --projects-dir ./biofax_projects --host 127.0.0.1 --port 8000 --auto-compile-sim python

# Run the real live pipeline (needs DEEPSEEK_API_KEY and the native runtime; hard USD cap via --budget, default 0.75).
# Exit code follows the verdict: 0 certified, 2 certified infeasible, 3 preflight refused, 6 tamper, 1 otherwise.
# Without --accept-inferred-assumptions the run pauses at a checkpoint and prints the assumptions digest.
biofax run --workspace ./my_run --chassis-profile ecoli_iML1515 --directive "Verify anaerobic glucose to ethanol pathway" \
  --feedstock "D-Glucose" --product "Ethanol" --uptake 10 --mu-min 0.2 --prod-min 1.0 --aeration anaerobic_batch \
  --max-cycles 4 --budget 0.75 --accept-inferred-assumptions

# Optional hybrid coupled modeling (off unless --hybrid-domain is given; see Section 6)
biofax run --workspace ./hybrid_run --hybrid-domain ELECTROCHEMICAL_CELL --hybrid-mode BIDIRECTIONAL_FEEDBACK \
  --hybrid-spec ./overrides.json --accept-inferred-assumptions

# Resume a paused or interrupted run from its latest checkpoint (re-uses every settled candidate)
biofax resume --workspace ./my_run --approve-assumptions DIGEST
biofax resume --workspace ./my_run --accept-inferred-assumptions

# Print the current checkpoint and billing chain status as JSON
biofax status --workspace ./my_run

# Offline audit of billing chain, INIT_LOCK, dossier (0x16), manifest, BioIR seal, data packs and (when present) the hybrid seals;
# also verifies an unzipped bundle. Exits 0 if clean, 6 on any tamper
biofax audit --workspace ./my_run

# Print the offline baseline simulation check for a chassis profile
biofax simulate --chassis-profile ecoli_iML1515

# Re-render the unsealed METABOLIC_SPEC.md (and HYBRID_TECH_SPEC.md for hybrid runs)
biofax spec --workspace ./my_run

# Write the SBML L3 model and the sealed, parity-checked standalone simulator zip (python | rust | cpp20)
biofax export-sim --workspace ./my_run --lang python --out-dir ./out

# Verified simulator archive (biofax.sim_archive.v1): verify, seal (tier 1), run, compile (tier 2), prune the build cache
biofax sim-archive verify --project ./my_run --json
biofax sim-archive seal --project ./my_run
biofax sim-archive run --project ./my_run --function probe --args '{"glucose_uptake": 8, "mu_min": 0.1}'
biofax sim-archive compile --project ./my_run --target rust
biofax sim-archive gc --max-cache-mb 512
```

`biofax sim-archive run` accepts the functions `info`, `probe`, `sweep_1d`, `sweep_2d`, `sensitivity`, `bound_scan`, `trajectory` and `pareto_query`. `biofax sim-archive verify` exits `0` when verified, `6` on tamper, stale archive or audit failure, and `1` when there is nothing to verify. `biofax audit` follows the same table: `0` clean, `6` cryptographic mismatch or a removed sealed member, `1` for a missing workspace or one with nothing sealed yet.

---

## 9. Architecture, Repository Layout, and Development

### Architecture in Brief

- **Two-stage AI calls.** Stage A uses a reasoning model to produce a markdown hypothesis; Stage B uses a fast model to project that hypothesis into strict structured JSON filtered against a canonical entity allow-list. Prompt-cache hits on the shared prefix are priced at the discounted cached-input rate.
- **Ten universal mathematical archetypes.** Declared once in `biofax_agent/hypo_verify/ir/capabilities.py`: `ALGEBRAIC_CLOSURE`, `PARAM_SWEEP`, `ODE_PDE`, `FIXED_POINT`, `MONTE_CARLO`, `EXACT_RATIONAL_CONSERVATION`, `CONIC_LP_FLUX`, `MILP_THERMO_LOOPLESS`, `CONVEX_ECM_ALLOCATION`, and `CHEMO_GRAPH_RULE_CHECK`. Each maps to an explicit set of certified proof modes.
- **Staged three-pass BioIR compilation.** The canonical schema `biofax.bioir.v1` (`biofax_agent/schemas/bioir.py`) is compiled in three passes by `biofax_agent/hypo_verify/ir/bioir_compiler.py`: symbol table freeze, body binding against the frozen table, then numerical and dimensional validation before sealing.
- **Frozen verification core.** `biofax_agent/hypo_verify/` is byte-locked by `FROZEN_CORE.lock` and enforces all eight epistemic gates, `Φ<sub>lock</sub>`, `Φ<sub>nonvac</sub>`, `Φ<sub>pure</sub>`, `Φ<sub>fid</sub>`, `Φ<sub>active</sub>`, `Φ<sub>epistemic</sub>`, `Φ<sub>novel</sub>`, and `Φ<sub>nontrivial</sub>`, covering claim entailment, non-vacuity, observational purity, numerical fidelity with residual tolerance `10<sup>−9</sup>` and convergence rate `ρ<sub>conv</sub>`, mechanism coupling, proof bounds, non-duplication, and model dependence beyond the host baseline.
- **Compositional GEM wiring and four-level consistency gate.** `biofax_agent/composition/` splices heterologous reactions into the host model, and `biofax_agent/consistency/` applies four escalating levels: exact stoichiometry, physiological ranges, network-level loop and cycle detection by Tarjan strongly connected components, and refinement.
- **Deterministic Rust runtime.** `biofax_agent/sim/rust_runtime/` provides the conic and linear programming path through Clarabel.rs, optional HiGHS behind the `highs-ffi` Cargo feature, exact rational Farkas infeasibility certificates with `num-rational`, MPRK22 and ROS2 positivity-preserving integrators, Krawczyk fixed-point enclosures, and an NSGA-II frontier search. `biofax_agent/sim/parity_32pt.py` enforces a 32-point differential parity check against the Python oracle.
- **Isolated solver workers.** Z3, SCIP, and RDKit run in resource-limited subprocesses under `biofax_agent/sandbox/`, failing closed to `INCONCLUSIVE_UNVERIFIED` rather than guessing when an optional solver is absent.
- **Layer 3 and 4 search and governance.** `biofax_agent/control/` holds the epoch context compiler, the counterexample-guided loop, and the adaptive meta-controller; `biofax_agent/governance/` holds the AND/OR hypothesis tree with PUCT and expected information gain, the refutation ledger of all six certificate types, the non-gameable progress functional, and the `BudgetGovernor`.
- **Optional hybrid coupled modeling.** `biofax_agent/schemas/hybrid.py` defines the contract, system and certificate schemas; `biofax_agent/composition/hybrid_wiring.py` holds the exact Q<sup>7</sup> unit registry (imported read-only from the frozen core), the closed JSON expression language, the five domain templates, and the Tarjan SCC, Kahn ordering and greedy feedback-tearing wiring; `biofax_agent/sim/hybrid_runtime.py` is the Python oracle with Newton and Anderson loop solvers and the 32-point parity and joint Pareto routines; `biofax_agent/consistency/hybrid_gate.py` runs the four hybrid gate levels and the Z3 QF_NRA minimal-unsatisfiable-subset prover (worker in `biofax_agent/sandbox/hybrid_z3_worker.py`). The Rust runtime adds `scc_solver.rs` and `hybrid_eval.rs` (pure `std`, `f64`, no new dependencies) behind a `hybrid_batch` request, and both are vendored into standalone Rust simulator archives. Hybrid seal tags: `0x40` contract, `0x41` system IR, `0x42` parity receipt, `0x43` hybrid dossier, `0x44` interface certificate, `0x45` coupled simulation result.
- **Six-layer acyclic import DAG.** Schemas and storage at the base, then the frozen verification core, then composition and consistency, then control and governance, then service, then web. Imports only go downward, enforced by `tests/test_import_dag.py`.

### Repository Layout

```
biofax-agent/
├── biofax_agent/
│   ├── cli.py                  # Click CLI: serve, run, resume, status, audit, simulate, spec, export-sim, sim-archive
│   ├── schemas/                # biofax.bioir.v1, certificates, control contracts, exit codes, sim archive, hybrid.py
│   ├── storage/                # BLAKE3 sealing (tags 0x01-0x45), hash chain, SQLite WAL state, run manifest
│   ├── hypo_verify/            # FROZEN CORE: IR compiler, 8 epistemic gates, total FSM, solvers, _native crate
│   ├── sandbox/                # Resource-limited Z3, SCIP, RDKit and hybrid Z3 subprocess workers
│   ├── data_packs/             # BLAKE3-verified offline prototype packs, loader, builder, verifier
│   ├── composition/            # Heterologous GEM wiring, Tarjan SCC analysis, hybrid_wiring.py (Q7 bridges, domain templates)
│   ├── consistency/            # Four-level consistency gate, infeasibility prover, hybrid_gate.py
│   ├── control/                # Context compiler, CEGIS loop, meta-controller, preflight, live pipeline, DeepSeek provider
│   ├── governance/             # BudgetGovernor, hypothesis tree, refutation ledger, feedback transducer
│   ├── sim/                    # Python oracle, 32-point parity, simulator archive builder, polyglot emitters, hybrid_runtime.py
│   │   └── rust_runtime/       # Deterministic Rust crate: Clarabel, HiGHS, Farkas, MPRK22/ROS2, NSGA-II, scc_solver, hybrid_eval
│   ├── docs_writer/            # Sealed dossier, unsealed spec, append-only progress log, hybrid_docs.py
│   ├── service/                # Project service, run manager, SSE v2.0 broker, audit, probe and simulator-archive services, hybrid_service.py
│   ├── web/                    # FastAPI app with strict localhost Content Security Policy
│   └── static/                 # Zero-bundler browser workspace (app.js, simulator.js, styles.css), emblem, vendored KaTeX and marked
├── tests/                      # Isolation gates, anti-gaming suite, controller suite, web API, simulator archive, hybrid coupling, live matrix
├── docs/audit/                 # LIVE_VERIFICATION_REPORT.md
├── docs/specs/                 # VERIFIED_SIMULATOR_ARCHIVE_SPEC.md, VERIFIED_HYBRID_TRANSFER_SPEC.md
├── pricing.json                # Repository-root copy of biofax_agent/pricing.json (kept identical by a test)
├── FROZEN_CORE.lock            # Byte-level checksum lock for biofax_agent/hypo_verify/
├── Cargo.toml                  # Rust workspace (biofax_agent/sim/rust_runtime and biofax_agent/hypo_verify/_native)
└── pyproject.toml              # Python package, extras, pytest markers, ruff configuration
```

### Running Tests and Verification Checks

```bash
# Rust runtime and native core tests (includes the hybrid SCC solver and expression evaluator)
cargo test --workspace --release

# Structural isolation gates
pytest tests/test_import_dag.py tests/test_frozen_core.py tests/test_domain_isolation.py

# Web, static UI and hybrid coupled-modeling suites (hybrid: eight groups H1-H8 plus 32-point parity for all five domains)
pytest tests/test_web_api_and_sse.py tests/test_sim_ui_static.py tests/test_hybrid_coupling.py

# Full offline regression suite (excludes anything needing network access)
pytest -m "not live"

# Linter and JavaScript syntax checks
ruff check .
node --check biofax_agent/static/app.js && node --check biofax_agent/static/simulator.js

# Optional live tests against the DeepSeek API; requires DEEPSEEK_API_KEY and spends real money
pytest tests/test_live_biofax_deepseek.py -m live
```

The offline suite exercises the real pipeline, verifiers, solvers, writers and web layer with a scripted proposer (`tests/support_llm.py`, test-only; it still meters priced usage through the real `BudgetGovernor`). `tests/test_live_biofax_deepseek.py` runs the same pipeline against the real DeepSeek API with no scripting. Recorded results are in `docs/audit/LIVE_VERIFICATION_REPORT.md`.

---

## License

See `LICENSE`.
