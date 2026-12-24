# Biofax-Agent Live Verification Report (`DEEPSEEK_API_KEY`)

**Date:** 2026-12-25  
**Provider:** DeepSeek (`deepseek-reasoner` Stage-A + `deepseek-chat` Stage-B, metered via `pricing.json` & `BudgetGovernor`)  
**Total Live Session Spend (L1–L5):** `$0.011028` (cap: `$5.00`)  
**Status:** **INITIAL EXPERIMENTAL OPERATIONAL STATUS CERTIFIED**

## 1. Live CLI Benchmark Matrix (`tests/test_live_biofax_deepseek.py`)

| Scenario | Expected Verdict | Observed Verdict | Exit Code | Cycles | Block-A Cache Hit | Settled USD | BLAKE3 Receipt (prefix) |
|---|---|---|---|---:|---:|---:|---|
| **L1** — Feasibility & Conservation (`ecoli_iML1515`) | `GOAL_ACHIEVED_CERTIFIED` | `GOAL_ACHIEVED_CERTIFIED` | `0` | 1 | `1152 / 2239` (51.5%) | `$0.005181` | `c4f10339901f74a081edae12` |
| **L2** — MDF Bottleneck Repair (`ecoli_iML1515`) | `GOAL_ACHIEVED_CERTIFIED` | `GOAL_ACHIEVED_CERTIFIED` | `0` | 2 | `1280 / 2357` (54.3%) | `$0.001491` | `e024e57bb5f1d879c06ed336` |
| **L3** — Certified Global Infeasibility (`ecoli_iML1515`) | `DEFINITIVE_INFEASIBILITY_CERTIFIED` | `DEFINITIVE_INFEASIBILITY_CERTIFIED` | `2` | 1 | `1152 / 2337` (49.3%) | `$0.001614` | `fa0c250bc9bf7444930e6751` |
| **L4** — Growth-Coupled Pareto Convergence (`ecoli_iML1515`) | `PARETO_CONVERGED_CERTIFIED` | `PARETO_CONVERGED_CERTIFIED` | `0` | 2 | `1152 / 2329` (49.5%) | `$0.001773` | `40820390d5527726cb7df689` |
| **L5** — Crash-Resume, Offline Audit & Exporters | `GOAL_ACHIEVED_CERTIFIED` | `GOAL_ACHIEVED_CERTIFIED` | `0` | 1 | `1152 / 2009` (57.3%) | `$0.000969` | `375e702fdb78608d7b069d6b` |

## 2. Live Issues Discovered & Fixed (Locked with Offline Regressions)

1. **`deepseek-reasoner` Stage-A `max_tokens` exhaustion:** `deepseek-reasoner` counts `reasoning_content` + `content` against `max_tokens`, truncating `content` at `1024`. Raised Stage-A `max_tokens` to `2048` and added `reasoning_content` fallback in `biofax_agent/control/deepseek_provider.py`.
2. **Stage-B JSON truncation on long `notes` fields (L2 & L4):** `deepseek-chat` with `max_tokens=512` truncated JSON strings mid-field (`JSONDecodeError`). Raised Stage-B `max_tokens` to `1024`, added concise-field prompt constraint (`<= 25 words`), and added `_parse_json_strict_or_salvage`. Locked by `tests/test_deepseek_provider_regression.py`.
3. **Favicon 404 console error on `biofax serve`:** Added `<link rel="icon" href="data:," />` in `biofax_agent/static/index.html` for 0 console errors under strict localhost CSP.

## 3. Offline Regression & Isolation Gates

- `pytest -m "not live"`: **33/33 passed** (including `test_import_dag.py`, `test_frozen_core.py`, `test_domain_isolation.py`, `test_anti_gaming_suite.py`, `test_search_controller.py`, `test_web_api_and_sse.py`, `test_deepseek_provider_regression.py`).
- `ruff check biofax_agent tests`: **0 lint errors**.

## 4. Live Web UI Verification Log (`biofax serve --port 8000`)

- Command: `biofax serve --projects-dir /tmp/tmp_live_ui --provider deepseek --pricing ./pricing.json --packs ./biofax_agent/data_packs --host 127.0.0.1 --port 8000`
- Verified via Playwright against Chromium CDP:
  - `ecoli_iML1515` selection -> **Plan with Flash** -> structured assumptions ledger -> **Approve Assumptions & Run**.
  - All 5 Inspector tabs rendered cleanly: `Pathway Dossier` (KaTeX + green `Audit: VERIFIED (0x16)` badge), `Metabolic Spec` (`UNSEALED` badge), `Progress & Tree Log`, `Pareto & Probe` (SVG chart + live zero-token `/probe`), and `Audit & Export` (verified SBML L3v2 XML + sanitized `bundle.zip`).
  - **0 browser console errors, 0 HTTP 500s, 0 external CDN requests**, clean server shutdown.
