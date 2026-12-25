"""SBML Level 3 Version 2 + FBC v3 + groups exporter for BioIR v1 (libSBML-consistent, strict FBC, sealed).

Identifiers are SId-safe and reversible: species ids are ``M_<symbol>`` and reaction ids ``R_<rxn_id>`` (BiGG convention), so a
symbol such as ``13dpg_c`` that begins with a digit still yields a legal SId, and the original is recovered by dropping the
two-character prefix. The BioIR BLAKE3 seal (tag 0x01) is embedded in the model ``<annotation>`` so the file can be tied back
to the certified model; the SBML bytes themselves are sealed with the SBML_EXPORT tag by the caller.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.storage.sealing import SealTag, seal_bytes

NS_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
NS_BQBIOL = "http://biomodels.net/biology-qualifiers/"
NS_BIOFAX = "urn:biofax:receipt:v1"
SPECIES_PREFIX = "M_"
REACTION_PREFIX = "R_"
FLUX_UNIT = "mmol_per_gDW_per_h"
_SID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def species_sid(symbol: str) -> str:
    """Reversible SId for a species symbol (always prefixed, so digit-leading symbols are legal)."""
    sid = SPECIES_PREFIX + re.sub(r"[^A-Za-z0-9_]", "_", symbol)
    assert _SID.match(sid), sid
    return sid


def reaction_sid(rxn_id: str) -> str:
    sid = REACTION_PREFIX + re.sub(r"[^A-Za-z0-9_]", "_", rxn_id)
    assert _SID.match(sid), sid
    return sid


def original_id(sid: str) -> str:
    """Inverse of species_sid/reaction_sid for ids the exporter produced."""
    return sid[2:] if sid.startswith((SPECIES_PREFIX, REACTION_PREFIX)) else sid


def _bigg_metabolite(symbol: str) -> str:
    return re.sub(r"_[a-z]{1,2}$", "", symbol)


def _q(ns: str, tag: str) -> str:
    return f"{{{ns}}}{tag}"


def export_sbml_l3(bioir: BioIR, out_path: str | Path) -> str:
    """Export BioIR to SBML L3V2 with strict FBC v3 + groups; returns the BLAKE3 (SBML_EXPORT) seal of the written bytes."""
    ET.register_namespace("", "http://www.sbml.org/sbml/level3/version2/core")
    ET.register_namespace("fbc", "http://www.sbml.org/sbml/level3/version1/fbc/version3")
    ET.register_namespace("groups", "http://www.sbml.org/sbml/level3/version1/groups/version1")
    ET.register_namespace("rdf", NS_RDF)
    ET.register_namespace("bqbiol", NS_BQBIOL)
    ET.register_namespace("biofax", NS_BIOFAX)
    sbml = ET.Element(
        "sbml",
        {
            "xmlns": "http://www.sbml.org/sbml/level3/version2/core",
            "xmlns:fbc": "http://www.sbml.org/sbml/level3/version1/fbc/version3",
            "xmlns:groups": "http://www.sbml.org/sbml/level3/version1/groups/version1",
            "level": "3",
            "version": "2",
            "fbc:required": "false",
            "groups:required": "false",
        },
    )
    model = ET.SubElement(
        sbml,
        "model",
        {
            "id": f"biofax_{bioir.symbol_table.chassis_profile}",
            "metaid": "meta_model",
            "substanceUnits": "mole",
            "timeUnits": "second",
            "extentUnits": "mole",
            "fbc:strict": "true",
        },
    )
    # model-level annotation carrying the BioIR seal receipt
    ann = ET.SubElement(model, "annotation")
    rec = ET.SubElement(ann, _q(NS_BIOFAX, "receipt"))
    ET.SubElement(rec, _q(NS_BIOFAX, "bioirSeal"), {"tag": "0x01", "algorithm": "BLAKE3"}).text = bioir.bioir_seal
    ET.SubElement(rec, _q(NS_BIOFAX, "chassisProfile")).text = str(bioir.symbol_table.chassis_profile)

    # flux unit: mmol / gDW / h (so every bound parameter has defined units)
    list_ud = ET.SubElement(model, "listOfUnitDefinitions")
    ud = ET.SubElement(list_ud, "unitDefinition", {"id": FLUX_UNIT})
    units = ET.SubElement(ud, "listOfUnits")
    ET.SubElement(units, "unit", {"kind": "mole", "exponent": "1", "scale": "-3", "multiplier": "1"})
    ET.SubElement(units, "unit", {"kind": "gram", "exponent": "-1", "scale": "0", "multiplier": "1"})
    ET.SubElement(units, "unit", {"kind": "second", "exponent": "-1", "scale": "0", "multiplier": "3600"})

    list_comp = ET.SubElement(model, "listOfCompartments")
    for comp_id in sorted({sp.compartment for sp in bioir.symbol_table.species}):
        ET.SubElement(
            list_comp, "compartment", {"id": comp_id, "spatialDimensions": "3", "size": "1", "units": "litre", "constant": "true"}
        )
    list_sp = ET.SubElement(model, "listOfSpecies")
    for sp in bioir.symbol_table.species:
        formula_str = "".join(f"{el}{cnt if cnt != 1 else ''}" for el, cnt in sorted(sp.formula.items()))
        sid = species_sid(sp.symbol)
        s_el = ET.SubElement(
            list_sp,
            "species",
            {
                "id": sid,
                "metaid": f"meta_{sid}",
                "compartment": sp.compartment,
                "fbc:charge": str(sp.charge),
                "fbc:chemicalFormula": formula_str,
                "initialAmount": "0",
                "substanceUnits": "mole",
                "hasOnlySubstanceUnits": "false",
                "boundaryCondition": "false",
                "constant": "false",
            },
        )
        s_ann = ET.SubElement(s_el, "annotation")
        rdf = ET.SubElement(s_ann, _q(NS_RDF, "RDF"))
        desc = ET.SubElement(rdf, _q(NS_RDF, "Description"), {_q(NS_RDF, "about"): f"#meta_{sid}"})
        is_el = ET.SubElement(desc, _q(NS_BQBIOL, "is"))
        bag = ET.SubElement(is_el, _q(NS_RDF, "Bag"))
        refs = [f"https://identifiers.org/bigg.metabolite/{_bigg_metabolite(sp.symbol)}"]
        if sp.chebi_id:
            refs.append(f"https://identifiers.org/{sp.chebi_id}")
        if sp.mnx_id:
            refs.append(f"https://identifiers.org/metanetx.chemical/{sp.mnx_id}")
        for ref in refs:
            ET.SubElement(bag, _q(NS_RDF, "li"), {_q(NS_RDF, "resource"): ref})

    # FBC flux bounds as constant global parameters referenced by each reaction
    list_par = ET.SubElement(model, "listOfParameters")
    bound_ids: dict[float, str] = {}

    def _bound_param(value: float) -> str:
        if value not in bound_ids:
            pid = f"fluxbound_{len(bound_ids)}"
            bound_ids[value] = pid
            ET.SubElement(list_par, "parameter", {"id": pid, "value": repr(float(value)), "units": FLUX_UNIT, "constant": "true"})
        return bound_ids[value]

    list_rxn = ET.SubElement(model, "listOfReactions")
    for rxn in bioir.symbol_table.reactions:
        lo, hi = rxn.flux_bounds_mmol_gdw_h
        if not rxn.reversible:
            lo = max(lo, 0.0)
        r_el = ET.SubElement(
            list_rxn,
            "reaction",
            {
                "id": reaction_sid(rxn.rxn_id),
                "reversible": "true" if rxn.reversible else "false",
                "fbc:lowerFluxBound": _bound_param(lo),
                "fbc:upperFluxBound": _bound_param(hi),
            },
        )
        reactants = ET.SubElement(r_el, "listOfReactants")
        products = ET.SubElement(r_el, "listOfProducts")
        for sym, coeff in rxn.stoichiometry.items():
            f = float(coeff.to_fraction())
            if f < 0:
                ET.SubElement(reactants, "speciesReference", {"species": species_sid(sym), "stoichiometry": repr(-f), "constant": "true"})
            elif f > 0:
                ET.SubElement(products, "speciesReference", {"species": species_sid(sym), "stoichiometry": repr(f), "constant": "true"})
        if not len(reactants):
            r_el.remove(reactants)
        if not len(products):
            r_el.remove(products)

    product_rxn = bioir.body.observables.get("product_flux")
    if product_rxn:
        objectives = ET.SubElement(model, "fbc:listOfObjectives", {"fbc:activeObjective": "obj_max_product"})
        obj = ET.SubElement(objectives, "fbc:objective", {"id": "obj_max_product", "fbc:type": "maximize"})
        flux_objs = ET.SubElement(obj, "fbc:listOfFluxObjectives")
        ET.SubElement(flux_objs, "fbc:fluxObjective", {"fbc:reaction": reaction_sid(product_rxn), "fbc:coefficient": "1", "fbc:variableType": "linear"})

    raw = ET.tostring(sbml, encoding="utf-8", xml_declaration=True)
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    return seal_bytes(SealTag.SBML_EXPORT, raw)
