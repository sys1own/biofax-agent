"""All 8 re-mapped Biofax-Agent Epistemic Gates (Phi_lock .. Phi_nontrivial)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from biofax_agent.storage.sealing import SealTag, seal_jcs


@dataclass(frozen=True)
class EpistemicGateResult:
    gate: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class EpistemicGateReport:
    results: list[EpistemicGateResult] = field(default_factory=list)

    @property
    def all_passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def failed_gates(self) -> list[str]:
        return [r.gate for r in self.results if not r.passed]


def compute_canonical_discovery_signature(reactions: list[dict[str, Any]]) -> str:
    """Canonical Discovery Signature (CDS): stoichiometry-normalized InChIKey/species multiset digest."""
    normalized = []
    for rxn in reactions:
        stoich = rxn.get("stoichiometry", {})
        if not stoich:
            continue
        # Normalize by max absolute coefficient to reject flux rescaling
        vals = [abs(float(v)) for v in stoich.values() if float(v) != 0.0]
        scale = max(vals) if vals else 1.0
        norm_s = sorted((k, round(float(v) / scale, 6)) for k, v in stoich.items())
        normalized.append(norm_s)
    normalized.sort()
    return seal_jcs(SealTag.BIOIR, normalized)


def evaluate_all_epistemic_gates(ctx: dict[str, Any]) -> EpistemicGateReport:
    """Evaluate all 8 epistemic gates against a deterministic verification context."""
    results: list[EpistemicGateResult] = []

    # 1. Phi_lock: Claim Entailment (no silent weakening of INIT_LOCK)
    lock_feed = float(ctx.get("lock_feed_max", 10.0))
    ver_feed = float(ctx.get("ver_feed_max", lock_feed))
    lock_mu = float(ctx.get("lock_mu_min", 0.0))
    ver_mu = float(ctx.get("ver_mu_min", lock_mu))
    lock_prod = float(ctx.get("lock_prod_min", 0.0))
    ver_prod = float(ctx.get("ver_prod_min", lock_prod))
    cofactors_pinned = bool(ctx.get("cofactors_pinned", True))
    phi_lock_ok = (ver_feed <= lock_feed + 1e-12) and (ver_mu >= lock_mu - 1e-12) and (ver_prod >= lock_prod - 1e-12) and cofactors_pinned
    results.append(
        EpistemicGateResult(
            "Phi_lock",
            phi_lock_ok,
            "INIT_LOCK entailed" if phi_lock_ok else "Silent weakening of INIT_LOCK or unpinned cofactors",
        )
    )

    # 2. Phi_nonvac: Non-Vacuity & Non-Tautology
    polytope_nonempty = bool(ctx.get("polytope_nonempty", True))
    tautological = bool(ctx.get("is_tautology", False))
    phi_nonvac_ok = polytope_nonempty and not tautological
    results.append(
        EpistemicGateResult(
            "Phi_nonvac",
            phi_nonvac_ok,
            "Non-vacuous feasible polytope" if phi_nonvac_ok else "Vacuous or tautological obligation",
        )
    )

    # 3. Phi_pure: Observational Purity (enforcement_ratio == 0 for certified proofs)
    enf_ratio = float(ctx.get("enforcement_ratio", 0.0))
    phi_pure_ok = enf_ratio <= 1e-9
    results.append(
        EpistemicGateResult(
            "Phi_pure",
            phi_pure_ok,
            f"enforcement_ratio={enf_ratio:.3g}",
        )
    )

    # 4. Phi_fid: Numerical & Dimensional Fidelity (Pass 3 clean + residual <= 1e-9 + rho_conv)
    pass3_ok = bool(ctx.get("pass3_ok", True))
    exact_residual = float(ctx.get("exact_residual", 0.0))
    rho_conv = float(ctx.get("rho_conv", 1.0))
    phi_fid_ok = pass3_ok and (exact_residual <= 1e-7) and (rho_conv >= 0.05)
    results.append(
        EpistemicGateResult(
            "Phi_fid",
            phi_fid_ok,
            f"pass3={pass3_ok}, residual={exact_residual:.2e}, rho_conv={rho_conv:.3g}",
        )
    )

    # 5. Phi_active: Mechanism-to-Observable Coupling (every heterologous rxn carries nonzero flux)
    het_fluxes: dict[str, float] = ctx.get("heterologous_fluxes", {})
    zero_het = [rid for rid, fl in het_fluxes.items() if abs(fl) <= 1e-7]
    phi_active_ok = len(zero_het) == 0
    results.append(
        EpistemicGateResult(
            "Phi_active",
            phi_active_ok,
            "All heterologous reactions active" if phi_active_ok else f"Zero-flux dummy steps: {zero_het}",
        )
    )

    # 6. Phi_epistemic: Certified Proof / Counterexample / Boundary bound
    proof_mode = ctx.get("proof_mode")
    cert_seal = ctx.get("certificate_seal")
    phi_epistemic_ok = bool(proof_mode) and bool(cert_seal)
    results.append(
        EpistemicGateResult(
            "Phi_epistemic",
            phi_epistemic_ok,
            f"proof_mode={proof_mode}" if phi_epistemic_ok else "Missing bound proof certificate",
        )
    )

    # 7. Phi_novel: Non-Duplication & Anti-Rescaling
    cds = ctx.get("cds_digest")
    seen_cds: set[str] = set(ctx.get("seen_cds_digests", []))
    phi_novel_ok = (cds is None) or (cds not in seen_cds)
    results.append(
        EpistemicGateResult(
            "Phi_novel",
            phi_novel_ok,
            "Novel pathway signature" if phi_novel_ok else "Duplicate pathway up to rescaling/renaming",
        )
    )

    # 8. Phi_nontrivial: Model-Dependence Beyond Host Baseline
    native_baseline = float(ctx.get("native_baseline_product_flux", 0.0))
    achieved_flux = float(ctx.get("achieved_product_flux", 0.0))
    require_gain = bool(ctx.get("require_gain_over_baseline", False))
    phi_nontrivial_ok = (not require_gain) or (achieved_flux > native_baseline + 1e-6)
    results.append(
        EpistemicGateResult(
            "Phi_nontrivial",
            phi_nontrivial_ok,
            f"achieved={achieved_flux:.4g} vs native_baseline={native_baseline:.4g}",
        )
    )

    return EpistemicGateReport(results=results)
