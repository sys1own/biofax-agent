"""Reproducible builder for curated offline prototype data packs + DATA_PACKS.lock."""

from __future__ import annotations

import json
from pathlib import Path

from biofax_agent.schemas.bioir import ALLOWLISTED_CHASSIS_PROFILES
from biofax_agent.schemas.problem_map import DataPackEntry, DataPacksLock
from biofax_agent.storage.sealing import SealTag, seal_bytes

BUNDLED_DIR = Path(__file__).resolve().parent / "bundled"


def _build_chassis_gem(profile: str) -> dict:
    """Compact curated core GEM for each allow-listed chassis profile."""
    base_env = {
        "ecoli_iML1515": {"pH": 7.5, "I_M": 0.25, "pMg": 3.0, "T_K": 310.15, "proteome_g_gdw": 0.50, "ngam_atp": 6.86},
        "yeast_Yeast9": {"pH": 7.2, "I_M": 0.20, "pMg": 3.0, "T_K": 303.15, "proteome_g_gdw": 0.42, "ngam_atp": 1.00},
        "bsub_iYO844": {"pH": 7.4, "I_M": 0.25, "pMg": 3.0, "T_K": 310.15, "proteome_g_gdw": 0.48, "ngam_atp": 9.10},
        "cglu_iCW773": {"pH": 7.4, "I_M": 0.25, "pMg": 3.0, "T_K": 303.15, "proteome_g_gdw": 0.45, "ngam_atp": 3.50},
        "pput_iJN1463": {"pH": 7.5, "I_M": 0.25, "pMg": 3.0, "T_K": 303.15, "proteome_g_gdw": 0.50, "ngam_atp": 0.92},
        "cell_free_ecoli": {"pH": 7.5, "I_M": 0.25, "pMg": 3.0, "T_K": 310.15, "proteome_g_gdw": 0.15, "ngam_atp": 0.00},
    }[profile]
    return {
        "chassis_profile": profile,
        "version": "2026.1-offline-prototype",
        "compartment_env": {"c": base_env},
        "pinned_cofactor_ratios": {
            "atp_c/adp_c": [1.0, 10.0],
            "nadh_c/nad_c": [0.01, 0.25],
            "nadph_c/nadp_c": [1.0, 50.0],
        },
        "native_baseline_flux": {
            "biomass_max_h_inv": 0.85 if profile != "cell_free_ecoli" else 0.0,
            "glucose_uptake_max": 10.0,
            "ethanol_native_anaerobic": 15.0 if profile in {"ecoli_iML1515", "yeast_Yeast9"} else 0.0,
        },
    }


def _build_supply_envelopes() -> dict:
    return {
        profile: {
            "pyr_c": {"max_mol_per_mol_glc": 2.0, "atp_net": 2.0, "nadh_net": 2.0},
            "accoa_c": {"max_mol_per_mol_glc": 2.0, "atp_net": 2.0, "nadh_net": 4.0},
            "g6p_c": {"max_mol_per_mol_glc": 1.0, "atp_net": -1.0, "nadh_net": 0.0},
            "etoh_c": {"max_mol_per_mol_glc": 2.0, "atp_net": 2.0, "nadh_net": 0.0},
        }
        for profile in ALLOWLISTED_CHASSIS_PROFILES
    }


def _build_metabolite_index() -> dict:
    entries = [
        {
            "symbol": "glc__D_c",
            "mnx_id": "MNXM41",
            "chebi_id": "CHEBI:17634",
            "inchikey": "WQZGKKKJIJFFOK-GASJEMHNSA-N",
            "formula": {"C": 6, "H": 12, "O": 6},
            "charge": 0,
        },
        {
            "symbol": "etoh_c",
            "mnx_id": "MNXM303",
            "chebi_id": "CHEBI:16236",
            "inchikey": "LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
            "formula": {"C": 2, "H": 6, "O": 1},
            "charge": 0,
        },
        {
            "symbol": "acald_c",
            "mnx_id": "MNXM75",
            "chebi_id": "CHEBI:15343",
            "inchikey": "IKHGUXGNUITLKF-UHFFFAOYSA-N",
            "formula": {"C": 2, "H": 4, "O": 1},
            "charge": 0,
        },
        {
            "symbol": "h_c",
            "mnx_id": "MNXM1",
            "chebi_id": "CHEBI:15378",
            "inchikey": "GPRLSGONYQIRFK-UHFFFAOYSA-N",
            "formula": {"H": 1},
            "charge": 1,
            "pmf_proton_role": "aqueous_buffer",
        },
        {
            "symbol": "h_pmf",
            "mnx_id": "MNXM01",
            "chebi_id": "CHEBI:15378",
            "inchikey": "GPRLSGONYQIRFK-UHFFFAOYSA-N",
            "formula": {"H": 1},
            "charge": 1,
            "pmf_proton_role": "translocated_pmf",
        },
        {
            "symbol": "nad_c",
            "mnx_id": "MNXM8",
            "chebi_id": "CHEBI:57540",
            "inchikey": "BAWFJGJZGIEFAR-NNYOXOHSSA-M",
            "formula": {"C": 21, "H": 26, "N": 7, "O": 14, "P": 2},
            "charge": -1,
        },
        {
            "symbol": "nadh_c",
            "mnx_id": "MNXM10",
            "chebi_id": "CHEBI:57945",
            "inchikey": "BOPGDPNILDQYTO-NNYOXOHSSA-L",
            "formula": {"C": 21, "H": 27, "N": 7, "O": 14, "P": 2},
            "charge": -2,
        },
        {
            "symbol": "atp_c",
            "mnx_id": "MNXM3",
            "chebi_id": "CHEBI:30616",
            "inchikey": "ZKHQWZAMYRWXGA-KQYNXXCUSA-J",
            "formula": {"C": 10, "H": 12, "N": 5, "O": 13, "P": 3},
            "charge": -4,
        },
        {
            "symbol": "adp_c",
            "mnx_id": "MNXM7",
            "chebi_id": "CHEBI:456216",
            "inchikey": "XTWYTFMLZFPYCI-KQYNXXCUSA-K",
            "formula": {"C": 10, "H": 12, "N": 5, "O": 10, "P": 2},
            "charge": -3,
        },
    ]
    return {
        "by_inchikey": {e["inchikey"]: e for e in entries},
        "by_mnx": {e["mnx_id"]: e for e in entries},
    }


def _build_thermo_index() -> dict:
    return {
        "RHEA:25290": {"dg0_prime_kj_mol": -21.5, "sigma_kj_mol": 1.2, "cov_row_idx": 0, "source": "TECRDB_EXP"},
        "RHEA:10001": {"dg0_prime_kj_mol": -16.7, "sigma_kj_mol": 0.9, "cov_row_idx": 1, "source": "EQUILIBRATOR_CC"},
        "RHEA:16109": {"dg0_prime_kj_mol": 2.1, "sigma_kj_mol": 1.5, "cov_row_idx": 2, "source": "EQUILIBRATOR_CC"},
        "RHEA:15421": {"dg0_prime_kj_mol": -30.5, "sigma_kj_mol": 0.6, "cov_row_idx": 3, "source": "TECRDB_EXP"},
    }


def build_all_packs(out_dir: Path = BUNDLED_DIR) -> DataPacksLock:
    out_dir.mkdir(parents=True, exist_ok=True)
    specs: list[tuple[str, str, str, dict]] = []
    for profile in ALLOWLISTED_CHASSIS_PROFILES:
        specs.append((f"gem_{profile}", f"gems/{profile}.json", "CHASSIS_GEM", _build_chassis_gem(profile)))
    specs.append(("supply_envelopes", "indices/supply_envelopes.json", "SUPPLY_ENVELOPE", _build_supply_envelopes()))
    specs.append(("metabolite_index", "indices/metabolite_index.json", "METABOLITE_INDEX", _build_metabolite_index()))
    specs.append(("thermo_index", "indices/thermo_index.json", "THERMO_COV", _build_thermo_index()))

    entries: list[DataPackEntry] = []
    for pack_id, rel_path, kind, payload in specs:
        fpath = out_dir / rel_path
        fpath.parent.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        fpath.write_bytes(raw)
        digest = seal_bytes(SealTag.DATA_PACK_LOCK, raw)
        entries.append(
            DataPackEntry(
                pack_id=pack_id,
                version="2026.1-offline-prototype",
                rel_path=rel_path,
                blake3=digest,
                kind=kind,
            )
        )

    agg_parts = [f"{e.pack_id}:{e.blake3}" for e in sorted(entries, key=lambda x: x.pack_id)]
    agg = seal_bytes(SealTag.DATA_PACK_LOCK, "\n".join(agg_parts).encode("utf-8"))
    lock = DataPacksLock(packs=entries, aggregate_blake3=agg)
    (out_dir / "DATA_PACKS.lock").write_text(
        json.dumps(lock.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return lock


if __name__ == "__main__":
    lock = build_all_packs()
    print(f"Built {len(lock.packs)} sealed data packs; aggregate_blake3={lock.aggregate_blake3}")
