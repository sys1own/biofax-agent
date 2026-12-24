"""Biochemical Q^7 SI unit algebra: [M, L, T, I, Theta, N, J]."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class BioUnit:
    """Exact rational Q^7 SI dimension vector [M, L, T, I, Theta, N, J]."""

    exps: tuple[Fraction, Fraction, Fraction, Fraction, Fraction, Fraction, Fraction]

    def __mul__(self, other: BioUnit) -> BioUnit:
        return BioUnit(tuple(a + b for a, b in zip(self.exps, other.exps)))  # type: ignore[arg-type]

    def __truediv__(self, other: BioUnit) -> BioUnit:
        return BioUnit(tuple(a - b for a, b in zip(self.exps, other.exps)))  # type: ignore[arg-type]


_Z = Fraction(0)
_1 = Fraction(1)
_M1 = Fraction(-1)
_2 = Fraction(2)
_M2 = Fraction(-2)
_M3 = Fraction(-3)

UNIT_REGISTRY: dict[str, BioUnit] = {
    "dimensionless": BioUnit((_Z, _Z, _Z, _Z, _Z, _Z, _Z)),
    "mol_L_inv": BioUnit((_Z, _M3, _Z, _Z, _Z, _1, _Z)),           # Concentration [M]
    "mmol_gdw_inv_h_inv": BioUnit((_M1, _Z, _M1, _Z, _Z, _1, _Z)), # Specific flux
    "kJ_mol_inv": BioUnit((_1, _2, _M2, _Z, _Z, _M1, _Z)),         # Gibbs free energy
    "g_gdw_inv": BioUnit((_Z, _Z, _Z, _Z, _Z, _Z, _Z)),            # Proteome mass fraction
    "s_inv": BioUnit((_Z, _Z, _M1, _Z, _Z, _Z, _Z)),               # kcat
    "mV": BioUnit((_1, _2, _M3, _M1, _Z, _Z, _Z)),                 # Transmembrane potential
    "K": BioUnit((_Z, _Z, _Z, _Z, _1, _Z, _Z)),                    # Temperature
}
