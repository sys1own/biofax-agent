"""Read-only BLAKE3-verified offline data-pack loader and zero-token lookup indices."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from biofax_agent.data_packs.verifier import verify_data_packs_lock
from biofax_agent.schemas.problem_map import DataPacksLock


class DataPackLoader:
    """Loads verified offline chassis GEMs, supply envelopes, and metabolite/thermo indices."""

    def __init__(self, packs_dir: str | Path) -> None:
        self.packs_dir = Path(packs_dir)
        self.lock: DataPacksLock = verify_data_packs_lock(self.packs_dir)
        self._cache: dict[str, Any] = {}

    def _load_json(self, pack_id: str) -> Any:
        if pack_id in self._cache:
            return self._cache[pack_id]
        for entry in self.lock.packs:
            if entry.pack_id == pack_id:
                data = json.loads((self.packs_dir / entry.rel_path).read_text(encoding="utf-8"))
                self._cache[pack_id] = data
                return data
        raise KeyError(f"Unknown data pack: {pack_id}")

    def load_chassis_gem(self, chassis_profile: str) -> dict[str, Any]:
        return self._load_json(f"gem_{chassis_profile}")

    def species_index(self) -> dict[str, dict[str, Any]]:
        """Sealed symbol -> species record (formula, charge, ids) for every curated metabolite."""
        return dict(self._load_json("metabolite_index").get("by_symbol", {}))

    def resolve_species(self, text: str) -> str | None:
        """Deterministically resolve free text (symbol, ChEBI/MNX id, or curated alias) to a sealed symbol.

        Returns None when nothing in the sealed pack matches; callers must fail closed rather than guess.
        """
        import re

        idx = self.species_index()
        raw = (text or "").strip()
        low = raw.lower()
        if raw in idx:
            return raw
        for m in re.finditer(r"CHEBI:\d+", raw, flags=re.IGNORECASE):
            for sym, rec in idx.items():
                if str(rec.get("chebi_id", "")).upper() == m.group(0).upper() and rec.get("pmf_proton_role") != "translocated_pmf":
                    return sym
        for m in re.finditer(r"MNXM\d+", raw, flags=re.IGNORECASE):
            for sym, rec in idx.items():
                if str(rec.get("mnx_id", "")).upper() == m.group(0).upper():
                    return sym
        # alias match on the leading name token(s) before any parenthesised annotation
        head = re.split(r"[(\[]", low)[0].strip()
        for sym, rec in idx.items():
            if head and head in {str(n).lower() for n in rec.get("names", [])}:
                return sym
        return None

    def lookup_supply_envelope(self, chassis_profile: str, precursor: str) -> dict[str, float] | None:
        """Zero-token offline supply-envelope lookup (max yield / ATP / NADH cost)."""
        env = self._load_json("supply_envelopes")
        return env.get(chassis_profile, {}).get(precursor)

    def lookup_metabolite_by_inchikey(self, inchikey: str) -> dict[str, Any] | None:
        idx = self._load_json("metabolite_index")
        return idx.get("by_inchikey", {}).get(inchikey)

    def lookup_metabolite_by_mnx(self, mnx_id: str) -> dict[str, Any] | None:
        idx = self._load_json("metabolite_index")
        return idx.get("by_mnx", {}).get(mnx_id)

    def lookup_thermo_neighborhood(self, rhea_or_rxn_id: str) -> dict[str, Any] | None:
        """Zero-token offline eQuilibrator/Rhea thermodynamic prior + covariance row lookup."""
        idx = self._load_json("thermo_index")
        return idx.get(rhea_or_rxn_id)
