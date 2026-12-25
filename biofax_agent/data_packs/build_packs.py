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
    # Growth-associated ATP maintenance (mmol ATP / gDW) is only curated where a published value is
    # bundled; verification fails closed (never invents a value) for chassis without one.
    gam_atp = {"ecoli_iML1515": 75.37}.get(profile)
    return {
        "chassis_profile": profile,
        "version": "2026.1-offline-prototype",
        "gam_atp_mmol_gdw": gam_atp,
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


_ELEMENT_ORDER = ("C", "H", "N", "O", "P", "S")


def _f(**kw: int) -> dict[str, int]:
    return {k: v for k, v in kw.items() if v}


# Curated central-carbon / cofactor species (BiGG-style identifiers, cytosolic, pH ~7 protonation states).
# Identifiers are only recorded where known with confidence; formulas/charges are authoritative for Pass-3.
_SPECIES: list[dict] = [
    {"symbol": "glc__D_c", "names": ["D-glucose", "glucose"], "mnx_id": "MNXM41", "chebi_id": "CHEBI:17634",
     "inchikey": "WQZGKKKJIJFFOK-GASJEMHNSA-N", "formula": _f(C=6, H=12, O=6), "charge": 0},
    {"symbol": "etoh_c", "names": ["ethanol"], "mnx_id": "MNXM303", "chebi_id": "CHEBI:16236",
     "inchikey": "LFQSCWFLJHTTHZ-UHFFFAOYSA-N", "formula": _f(C=2, H=6, O=1), "charge": 0},
    {"symbol": "acald_c", "names": ["acetaldehyde"], "mnx_id": "MNXM75", "chebi_id": "CHEBI:15343",
     "inchikey": "IKHGUXGNUITLKF-UHFFFAOYSA-N", "formula": _f(C=2, H=4, O=1), "charge": 0},
    {"symbol": "h_c", "names": ["proton", "h+"], "mnx_id": "MNXM1", "chebi_id": "CHEBI:15378",
     "inchikey": "GPRLSGONYQIRFK-UHFFFAOYSA-N", "formula": _f(H=1), "charge": 1,
     "pmf_proton_role": "aqueous_buffer"},
    {"symbol": "h_pmf", "names": ["translocated proton"], "mnx_id": "MNXM01", "chebi_id": "CHEBI:15378",
     "inchikey": "GPRLSGONYQIRFK-UHFFFAOYSA-N", "formula": _f(H=1), "charge": 1,
     "pmf_proton_role": "translocated_pmf"},
    {"symbol": "nad_c", "names": ["NAD+", "nad"], "mnx_id": "MNXM8", "chebi_id": "CHEBI:57540",
     "inchikey": "BAWFJGJZGIEFAR-NNYOXOHSSA-M", "formula": _f(C=21, H=26, N=7, O=14, P=2), "charge": -1},
    {"symbol": "nadh_c", "names": ["NADH"], "mnx_id": "MNXM10", "chebi_id": "CHEBI:57945",
     "inchikey": "BOPGDPNILDQYTO-NNYOXOHSSA-L", "formula": _f(C=21, H=27, N=7, O=14, P=2), "charge": -2},
    {"symbol": "atp_c", "names": ["ATP"], "mnx_id": "MNXM3", "chebi_id": "CHEBI:30616",
     "inchikey": "ZKHQWZAMYRWXGA-KQYNXXCUSA-J", "formula": _f(C=10, H=12, N=5, O=13, P=3), "charge": -4},
    {"symbol": "adp_c", "names": ["ADP"], "mnx_id": "MNXM7", "chebi_id": "CHEBI:456216",
     "inchikey": "XTWYTFMLZFPYCI-KQYNXXCUSA-K", "formula": _f(C=10, H=12, N=5, O=10, P=2), "charge": -3},
    {"symbol": "amp_c", "names": ["AMP"], "chebi_id": "CHEBI:456215", "formula": _f(C=10, H=12, N=5, O=7, P=1),
     "charge": -2},
    {"symbol": "nadp_c", "names": ["NADP+", "nadp"], "chebi_id": "CHEBI:58349",
     "formula": _f(C=21, H=25, N=7, O=17, P=3), "charge": -3},
    {"symbol": "nadph_c", "names": ["NADPH"], "chebi_id": "CHEBI:57783",
     "formula": _f(C=21, H=26, N=7, O=17, P=3), "charge": -4},
    {"symbol": "coa_c", "names": ["coenzyme A", "coa"], "chebi_id": "CHEBI:57287",
     "formula": _f(C=21, H=32, N=7, O=16, P=3, S=1), "charge": -4},
    {"symbol": "accoa_c", "names": ["acetyl-CoA", "acetyl coenzyme A"], "chebi_id": "CHEBI:57288",
     "formula": _f(C=23, H=34, N=7, O=17, P=3, S=1), "charge": -4},
    {"symbol": "h2o_c", "names": ["water", "h2o"], "chebi_id": "CHEBI:15377", "formula": _f(H=2, O=1), "charge": 0},
    {"symbol": "co2_c", "names": ["carbon dioxide", "co2"], "chebi_id": "CHEBI:16526", "formula": _f(C=1, O=2),
     "charge": 0},
    {"symbol": "pi_c", "names": ["phosphate", "inorganic phosphate", "pi"], "chebi_id": "CHEBI:43474",
     "formula": _f(H=1, O=4, P=1), "charge": -2},
    {"symbol": "g6p_c", "names": ["glucose 6-phosphate", "g6p"], "formula": _f(C=6, H=11, O=9, P=1), "charge": -2},
    {"symbol": "f6p_c", "names": ["fructose 6-phosphate", "f6p"], "formula": _f(C=6, H=11, O=9, P=1), "charge": -2},
    {"symbol": "fdp_c", "names": ["fructose 1,6-bisphosphate", "fdp"], "formula": _f(C=6, H=10, O=12, P=2),
     "charge": -4},
    {"symbol": "dhap_c", "names": ["dihydroxyacetone phosphate", "dhap"], "formula": _f(C=3, H=5, O=6, P=1),
     "charge": -2},
    {"symbol": "g3p_c", "names": ["glyceraldehyde 3-phosphate", "g3p"], "formula": _f(C=3, H=5, O=6, P=1),
     "charge": -2},
    {"symbol": "13dpg_c", "names": ["1,3-bisphosphoglycerate", "13dpg"], "formula": _f(C=3, H=4, O=10, P=2),
     "charge": -4},
    {"symbol": "3pg_c", "names": ["3-phosphoglycerate", "3pg"], "formula": _f(C=3, H=4, O=7, P=1), "charge": -3},
    {"symbol": "2pg_c", "names": ["2-phosphoglycerate", "2pg"], "formula": _f(C=3, H=4, O=7, P=1), "charge": -3},
    {"symbol": "pep_c", "names": ["phosphoenolpyruvate", "pep"], "chebi_id": "CHEBI:58702",
     "formula": _f(C=3, H=2, O=6, P=1), "charge": -3},
    {"symbol": "pyr_c", "names": ["pyruvate", "pyruvic acid"], "chebi_id": "CHEBI:15361",
     "formula": _f(C=3, H=3, O=3), "charge": -1},
    {"symbol": "lac__D_c", "names": ["D-lactate", "lactate"], "formula": _f(C=3, H=5, O=3), "charge": -1},
    {"symbol": "ac_c", "names": ["acetate"], "chebi_id": "CHEBI:30089", "formula": _f(C=2, H=3, O=2),
     "charge": -1},
    {"symbol": "for_c", "names": ["formate"], "formula": _f(C=1, H=1, O=2), "charge": -1},
    {"symbol": "oaa_c", "names": ["oxaloacetate", "oaa"], "chebi_id": "CHEBI:16452",
     "formula": _f(C=4, H=2, O=5), "charge": -2},
    {"symbol": "mal__L_c", "names": ["L-malate", "malate"], "chebi_id": "CHEBI:30797",
     "formula": _f(C=4, H=4, O=5), "charge": -2},
    {"symbol": "fum_c", "names": ["fumarate"], "chebi_id": "CHEBI:29806", "formula": _f(C=4, H=2, O=4),
     "charge": -2},
    {"symbol": "succ_c", "names": ["succinate", "succinic acid"], "chebi_id": "CHEBI:30031",
     "formula": _f(C=4, H=4, O=4), "charge": -2},
]


def _build_metabolite_index() -> dict:
    entries = [dict(e) for e in _SPECIES]
    by_inchikey = {e["inchikey"]: e for e in entries if e.get("inchikey")}
    by_mnx = {e["mnx_id"]: e for e in entries if e.get("mnx_id")}
    by_symbol = {e["symbol"]: e for e in entries}
    return {"by_inchikey": by_inchikey, "by_mnx": by_mnx, "by_symbol": by_symbol}


def _build_thermo_index() -> dict:
    return {
        "RHEA:25290": {"dg0_prime_kj_mol": -21.5, "sigma_kj_mol": 1.2, "cov_row_idx": 0, "source": "TECRDB_EXP"},
        "RHEA:10001": {"dg0_prime_kj_mol": -16.7, "sigma_kj_mol": 0.9, "cov_row_idx": 1, "source": "EQUILIBRATOR_CC"},
        "RHEA:16109": {"dg0_prime_kj_mol": 2.1, "sigma_kj_mol": 1.5, "cov_row_idx": 2, "source": "EQUILIBRATOR_CC"},
        "RHEA:15421": {"dg0_prime_kj_mol": -30.5, "sigma_kj_mol": 0.6, "cov_row_idx": 3, "source": "TECRDB_EXP"},
        "ATP_HYDROLYSIS": {"dg0_prime_kj_mol": -30.5, "sigma_kj_mol": 1.0, "cov_row_idx": 4, "source": "TECRDB_EXP"},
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
