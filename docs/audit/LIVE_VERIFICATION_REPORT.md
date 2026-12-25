# Biofax-Agent Live Verification Report

**Provider:** DeepSeek (`deepseek-reasoner` Stage A + `deepseek-chat` Stage B), metered through `pricing.json` and the `BudgetGovernor`.
**Scope:** `ecoli_iML1515`, anaerobic glucose → ethanol (textbook carbon / redox / ATP balance), run through the real web UI.
**Per-run hard cap:** $0.75. **Total live spend for the whole diagnosis + verification session:** ≈ $0.28.

> This report **replaces** an earlier version that certified a "live benchmark matrix". That matrix was cosmetic: the test file
> hand-wrote each BioIR and discarded the LLM output, and the web `Run` button wrote a canned `CERTIFIED_FEASIBLE` dossier in
> ~1 s without calling any model or solver. None of those earlier numbers should be relied on.

## 1. Root causes of "Run finishes instantly with placeholder output"

Reproduced on unmodified `main`: Run completed in **1.06 s**, telemetry showed `Cycle 1 / $0.00`, seven pre-written log rows, a
`CERTIFIED_FEASIBLE` dossier with canned facts, a $0.00 billing row, and an `AUDIT: VERIFIED` badge.

| # | Root cause | Where |
|---|---|---|
| 1 | `start_run` was a synchronous script: seven hard-coded `step_log` events, a hard-coded dossier, a fake checkpoint and a $0.00 billing row. It never called an LLM or a solver and certified any directive. | `service/project_service.py` |
| 2 | `serve` accepted `--provider/--pricing/--packs` but ignored them; no provider object existed. | `cli.py` |
| 3 | `plan_with_flash` was a static template with a hard-coded assumptions ledger. | `service/project_service.py` |
| 4 | The CEGIS controller needed `policy_fn/oracle_fn` callbacks that never existed in production and charged a flat fake $0.05/cycle. | `control/` |
| 5 | The DeepSeek two-stage decode returned entity names only (cannot become BioIR); `BudgetGovernor.charge` silently dropped over-cap real spend. | `control/deepseek_provider.py`, `governance/` |
| 6 | The run executed inside the POST before the client could subscribe; SSE yielded a keepalive every 50 ms; the broker was not thread-safe; a re-run reused `run_<seal>` so its events were dropped. | `service/sse_v2.py` |
| 7 | `app.js` hard-coded "Cycle 1", "$0.00" and all-stages-done, handled only `run_completed`, had no error display, and drew hard-coded Pareto points. | `static/app.js` |
| 8 | Exports/probe used a hard-coded 1-reaction model; Rust/C++ "simulators" were stub strings; the CLI `run/spec/export-sim` were canned. | `service/`, `sim/exporters/`, `cli.py` |
| 9 | No Rust↔Python binding existed, so the "32-point parity verified" log line was untrue. | `sim/`, `crates/` |
| 10 | The sealed metabolite pack lacked CO2/H2O/Pi/pyruvate/…; GEM packs carry no reaction network. | `data_packs/` |
| 11 | The web middleware mapped every exception to HTTP 400, hiding bugs. | `web/app.py` |

**Decision: Outcome A.** The frozen core, schemas and Rust crate are viable; every gap was Layer 4–6 glue plus a pack extension.
`biofax_agent/hypo_verify/` is untouched (`FROZEN_CORE.lock` passes).

## 2. Live Web UI results (fresh `biofax serve`, headless Chromium, real DeepSeek)

Command: `biofax serve --projects-dir <tmp> --provider deepseek --pricing ./pricing.json --packs ./biofax_agent/data_packs/bundled --host 127.0.0.1 --port 8000`

| Check | Direct **Run** | **Plan with Flash → Approve & Run** |
|---|---|---|
| Wall clock | 111 s | 87 s |
| Verdict / cycles | `CERTIFIED_FEASIBLE` / 2 (cycle 1 genuinely refuted: missing ΔG°′ for active reactions; cycle 2 certified) | `CERTIFIED_FEASIBLE` / 2 (cycle 1 refuted by an exact Farkas ray over 13 constraints) |
| Settled USD (billing ledger, hash-chained) | $0.04022 (4 rows) | $0.04010 (4 rows) + planner call ≈ $0.0003 |
| Tokens | 12 810 prompt (3 840 cached) / 17 875 completion | 13 095 / 4 352 cached / 17 821 |
| Max product flux (HiGHS, exact residual 0) | 10 mmol/gDW/h | 10 mmol/gDW/h |
| MDF (conditional on LLM-inferred ΔG°′) | 5.85 kJ/mol | 5.85 kJ/mol |
| Rust vs Python parity | 32/32 points, max err 1.1e-10 | 32/32, max err 7.4e-9 |
| 8 epistemic gates | 8/8 | 8/8 |
| `biofax audit --workspace` | **exit 0** | **exit 0** |
| Placeholder strings in dossier | none | none |
| Console errors / HTTP ≥ 400 / HTTP 500 / external requests | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |

Also verified in the browser: live incremental SSE (log rows stream while the run is in progress, elapsed clock, per-cycle telemetry);
page reload after completion shows 22 log rows / 22 unique event ids (no duplicates); reload **mid-run** resubscribes and replays
14 unique rows; `/probe` re-solves the stored sealed BioIR with HiGHS and the Rust runtime (parity err 8e-9); `/export` bundle,
SBML L3 (parses; FBC bounds + objective) and the standalone Python simulator download and run (objective 10.0);
Rust / C++20 simulator buttons are disabled (HTTP 501, not implemented). Fail-closed check: server without `DEEPSEEK_API_KEY` →
`GET /capabilities` reports `ready:false`, **Run** returns HTTP 503 `PROVIDER_API_KEY_MISSING`, the UI shows an error banner, and no dossier is written.

## 3. Secondary defect found only by the live run, and its fix

The first live attempt (before the fix below) **did not converge**: cycle 1 passed exact conservation but was infeasible (Farkas ray),
cycle 2 re-proposed the same network, and cycles 3–4 were rejected as duplicates → `INCONCLUSIVE_UNVERIFIED` after 4 cycles ($0.08).
Cause: `EpochContextCompiler` pins Block B for k=4 cycles, so the model never saw its own refuted candidates, and the repair state
only said "increase_atp_yield". Fix (universal, no per-task content): the proposer now receives the locked energy requirement
(NGAM + GAM·μ from the sealed pack), each refuted network, the exact refutation reasons, and a deterministic quantitative
diagnosis (maximum sustainable ATP demand vs required, or an elastic-filter list of species lacking a sink/source). After the fix the
same task certified on cycle 2 in three consecutive live runs.

## 4. Offline gates (this commit)

- `pytest tests/test_import_dag.py tests/test_frozen_core.py tests/test_domain_isolation.py`: 4 passed (`hypo_verify/` and `FROZEN_CORE.lock` untouched).
- `pytest -m "not live"`: 65 passed (2 live tests deselected).
- `cargo test --release`: all passed (8 `biofax_sim_runtime` tests incl. the new JSON batch LP front-end, 4 more in the workspace).
- `ruff check`: clean.

## 5. Honest scope limits (unchanged by this work)

- Verification covers the **LLM-proposed core network plus deterministic boundary reactions**. The bundled prototype packs carry no
  genome-scale reaction tables, so reaction presence in the host genome is not cross-checked.
- ΔG°′ values are **LLM-inferred** (recorded as `LLM_INFERRED` assumptions); MDF is reported as conditional.
- Growth is an **ATP-demand proxy** (`NGAM + GAM·μ`), available only where the sealed pack carries a GAM (currently `ecoli_iML1515`).
- Standalone **Rust and C++20 simulators are not implemented** (HTTP 501).
- Certification is conditional mathematical feasibility of the sealed model under its recorded assumptions, not a claim about in-vivo behaviour.
