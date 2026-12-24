"""Level 2 Consistency Gate: Physiological concentration, flux, and pinned cofactor ratio bounds."""

from __future__ import annotations

from dataclasses import dataclass, field

from biofax_agent.schemas.bioir import FrozenBioSymbolTable


@dataclass(frozen=True)
class Level2Result:
    ok: bool
    violations: list[str] = field(default_factory=list)


def check_level2_ranges(symbol_table: FrozenBioSymbolTable) -> Level2Result:
    violations: list[str] = []
    for sp in symbol_table.species:
        lo, hi = sp.conc_bounds_M
        if lo <= 0 or lo > hi:
            violations.append(f"Invalid concentration bounds for {sp.symbol}: [{lo}, {hi}]")
    for rxn in symbol_table.reactions:
        lo, hi = rxn.flux_bounds_mmol_gdw_h
        if lo > hi:
            violations.append(f"Invalid flux bounds for {rxn.rxn_id}: [{lo}, {hi}]")
    for num, den, r_lo, r_hi in symbol_table.cofactor_ratio_bounds:
        if r_lo <= 0 or r_lo > r_hi:
            violations.append(f"Invalid cofactor ratio bounds for {num}/{den}: [{r_lo}, {r_hi}]")
    return Level2Result(ok=len(violations) == 0, violations=violations)
