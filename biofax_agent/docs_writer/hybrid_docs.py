"""Hybrid coupled-modeling documents: sealed dossier sections (inside PATHWAY_DOSSIER.md, 0x16 + 0x43) and the unsealed
HYBRID_TECH_SPEC.md (strictly outside run_manifest.json; never an audit input).

Only the sealed sections may state certified facts. `HYBRID_TECH_SPEC.md` is an engineering sizing note: it is regenerated from
the sealed results at any time and says so on its first lines.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from biofax_agent.storage.sealing import SealTag, seal_jcs

HYBRID_TECH_SPEC_FILE = "HYBRID_TECH_SPEC.md"
HYBRID_DOSSIER_RECEIPT = "hybrid_dossier (0x43)"


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def _constraint_line(c: dict[str, Any]) -> str:
    mark = "satisfied" if c.get("satisfied") else "VIOLATED"
    return f"`{c['constraint_id']}`: {_fmt(c['value'])} {c['comparator']} {_fmt(c['threshold'])} {c.get('unit', '')} ({mark}, origin {c.get('origin', 'PROCESS')})".replace("  ", " ")


def hybrid_dossier_seal(hybrid: dict[str, Any]) -> str:
    """0x43: one seal over every hybrid seal, the gate levels and the signed priors (recomputed by `biofax audit` from run_results.json)."""
    body = {
        "contract": hybrid.get("contract_seal"), "ir": hybrid.get("ir_seal"), "parity": hybrid.get("parity_seal"),
        "sim_result": hybrid.get("sim_result_seal"), "certificate": hybrid.get("certificate_seal"), "status": hybrid.get("status"),
        "levels": hybrid.get("levels", []), "priors": hybrid.get("priors", []),
        # 0x49 root-enclosure receipt of a cyclic system (absent for acyclic runs and for runs sealed before it existed)
        **({"root_enclosure": hybrid["root_enclosure_seal"]} if hybrid.get("root_enclosure_seal") else {}),
    }
    return seal_jcs(SealTag.HYBRID_DOSSIER, body)


def results_view(hybrid: dict[str, Any]) -> dict[str, Any]:
    """The hybrid block stored in run_results.json: everything except the bulky contract / IR (those live in model/*.json)."""
    return {k: v for k, v in hybrid.items() if k not in ("contract", "ir", "receipts")}


def hybrid_dossier_sections(hybrid: dict[str, Any], with_seal: bool = True) -> list[tuple[str, list[str]]]:
    """Sealed sections appended to PATHWAY_DOSSIER.md for a hybrid run (inside the 0x16 body)."""
    status = hybrid.get("status", "")
    head = [
        f"Domain `{hybrid['domain']}`, coupling mode `{hybrid['coupling_mode']}`; contract seal `{hybrid['contract_seal']}` (0x40)"
        + (f"; hybrid system IR `{hybrid['ir_seal']}` (0x41)" if hybrid.get("ir_seal") else "") + ".",
    ]
    if hybrid.get("ir_seal"):
        tears = ", ".join(f"`{t}`" for t in hybrid.get("tear_variables", [])) or "none (feed-forward)"
        head.append(
            f"Tarjan strongly-connected-component analysis: {hybrid.get('n_blocks', 0)} block(s), {hybrid.get('n_cyclic_sccs', 0)} cyclic; "
            f"tear variable(s): {tears}."
        )
    head += [f"Level {lv['level']} {lv['name']}: {'PASS' if lv['passed'] else 'FAIL'} - {lv['detail']}" for lv in hybrid.get("levels", [])]
    sections: list[tuple[str, list[str]]] = [("Hybrid Coupled-Modeling Contract and Gates", head)]
    contract = hybrid.get("contract", {})
    bridges = [
        f"`{b['bridge_id']}`: `{b['source_model_port']}` [{b['source_unit']}] → `{b['target_engineering_var']}` [{b['target_unit']}] "
        f"(exact Q^7 closure: {b.get('proof_status', 'UNVERIFIED')})"
        for b in contract.get("port_bridges", [])
    ]
    if bridges:
        sections.append(("Hybrid Port Bridges (exact rational Q^7)", bridges))
    priors = [
        f"`{p['key']}` = `{p['value_jcs']}` {p.get('unit', '')} (range {_fmt(p.get('lo'))} to {_fmt(p.get('hi'))}) - source tier **{p['source_tier']}** "
        f"(engineering prior, approved by the user, NOT machine-certified)"
        for p in hybrid.get("priors", [])
    ]
    if priors:
        sections.append(("Hybrid Engineering Priors (explicit sign-off)", priors))
    if status == "PASS":
        par = hybrid.get("parity", {})
        sections.append(("Hybrid Differential Parity", [
            f"Rust runtime vs Python oracle on {par.get('n_points', 0)} deterministic hardware points: status match {par.get('status_match')}, "
            f"max relative error {_fmt(par.get('max_rel_err', 0.0))} (tolerance {_fmt(par.get('tolerance', 0.0))}); receipt `{hybrid.get('parity_seal')}` (0x42).",
        ]))
        design = hybrid.get("design", {})
        sections.append(("Hybrid Certified Design Point (conditional on the signed engineering priors)", [
            "Hardware: " + ", ".join(f"`{k}` = {_fmt(v)}" for k, v in sorted(design.get("hardware", {}).items())),
            *[_constraint_line(c) for c in design.get("constraints", [])],
            f"Joint metabolic-hardware Pareto frontier: {len(hybrid.get('pareto', {}).get('points', []))} non-dominated point(s) "
            f"(of {hybrid.get('pareto', {}).get('n_feasible', 0)} feasible solves); simulation result seal `{hybrid.get('sim_result_seal')}` (0x45).",
        ]))
    if status == "INFEASIBLE":
        cert = hybrid.get("certificate", {})
        sections.append(("Hybrid Coupled Infeasibility Certificate", [
            f"Origin **{cert.get('origin')}** by method `{cert.get('method')}`; certificate seal `{hybrid.get('certificate_seal')}` (0x44).",
            cert.get("detail", ""),
            *[f"MUS clause `{lb}`: {ex}" for lb, ex in zip(cert.get("mus_labels", []), cert.get("mus_expressions", []), strict=False)],
        ]))
    if status == "INCONCLUSIVE":
        sections.append(("Hybrid Gate Inconclusive (fail closed)", [hybrid.get("reason", "") or "The coupled system could not be decided."]))
    if with_seal:
        sections.append(("Hybrid Dossier Seal", [f"`{HYBRID_DOSSIER_RECEIPT}`: `{hybrid_dossier_seal(hybrid)}`"]))
    return sections


def render_hybrid_tech_spec(run_id: str, hybrid: dict[str, Any], product_flux: float | None = None, mu_min: float | None = None) -> str:
    lines = [
        f"# HYBRID_TECH_SPEC (UNSEALED / ENGINEERING NOTE) - {run_id}",
        "",
        "> **Notice**: This document is explicitly UNSEALED. It is regenerated from the sealed run results at any time and is never an "
        "audit input. Only `PATHWAY_DOSSIER.md` carries BLAKE3-certified facts. Every number below that depends on an engineering "
        "prior is conditional on the approved prior values.",
        "",
        f"- **Domain**: `{hybrid['domain']}`",
        f"- **Coupling mode**: `{hybrid['coupling_mode']}`",
        f"- **Hybrid status**: `{hybrid.get('status')}`",
    ]
    if product_flux is not None:
        lines.append(f"- **Certified metabolic operating point**: product flux {_fmt(product_flux)} mmol/gDW/h at mu_min {_fmt(mu_min or 0.0)} 1/h")
    lines.append("")
    status = hybrid.get("status")
    if status == "PASS":
        design = hybrid.get("design", {})
        lines += ["## Recommended Hardware Setpoints", ""]
        lines += [f"- `{k}` = {_fmt(v)}" for k, v in sorted(design.get("hardware", {}).items())]
        lines += ["", "## Constraint Margins", ""] + [f"- {_constraint_line(c)}" for c in design.get("constraints", [])]
        lines += ["", "## Solved Process Variables (at the setpoints above)", ""]
        lines += [f"- `{k}` = {_fmt(v)}" for k, v in sorted(design.get("values", {}).items())]
        pts = hybrid.get("pareto", {}).get("points", [])
        if pts:
            first = pts[0]["objectives"]
            lines += ["", "## Joint Pareto Frontier (metabolic x hardware)", "", "| # | " + " | ".join(sorted(first)) + " | mu (1/h) | product flux |",
                      "|---|" + "---|" * (len(first) + 2)]
            for i, p in enumerate(pts, 1):
                lines.append(f"| {i} | " + " | ".join(_fmt(p["objectives"][k]) for k in sorted(first)) + f" | {_fmt(p['metabolic']['mu'])} | {_fmt(p['metabolic']['v_prod'])} |")
        lines += ["", "## Zero-Token Hardware Probing", "",
                  "Open the Simulator Workbench to evaluate other hardware setpoints on the certified model. Setpoints outside the declared box are "
                  "reported as `OUT_OF_CERTIFIED_DOMAIN`."]
    elif status == "INFEASIBLE":
        cert = hybrid.get("certificate", {})
        lines += ["## Why No Design Exists", "", f"- Origin: **{cert.get('origin')}** ({cert.get('method')})", f"- {cert.get('detail', '')}", "",
                  "## Minimal Unsatisfiable Subset", ""]
        lines += [f"- `{lb}`: {ex}" for lb, ex in zip(cert.get("mus_labels", []), cert.get("mus_expressions", []), strict=False)]
        lines += ["", "## Suggested Next Steps", "",
                  "- Relax the named hardware limit, widen the named design box, or revisit the engineering prior ranges; then re-run."]
    else:
        lines += ["## Inconclusive", "", f"- {hybrid.get('reason', 'The coupled system could not be decided.')}"]
    return "\n".join(lines) + "\n"


def write_hybrid_tech_spec(workspace: str | Path, run_id: str, hybrid: dict[str, Any], product_flux: float | None = None, mu_min: float | None = None) -> Path:
    out = Path(workspace) / HYBRID_TECH_SPEC_FILE
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_hybrid_tech_spec(run_id, hybrid, product_flux, mu_min), encoding="utf-8")
    return out
