"""SBML Level 3 (fbc v3 + groups + distrib) XML exporter for BioIR v1."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.storage.sealing import SealTag, seal_bytes


def export_sbml_l3(bioir: BioIR, out_path: str | Path) -> str:
    """Export BioIR to SBML Level 3 Version 2 with fbc v3, groups, and distrib namespaces."""
    sbml = ET.Element(
        "sbml",
        {
            "xmlns": "http://www.sbml.org/sbml/level3/version2/core",
            "xmlns:fbc": "http://www.sbml.org/sbml/level3/version1/fbc/version3",
            "xmlns:groups": "http://www.sbml.org/sbml/level3/version1/groups/version1",
            "xmlns:distrib": "http://www.sbml.org/sbml/level3/version1/distrib/version1",
            "level": "3",
            "version": "2",
            "fbc:required": "false",
            "groups:required": "false",
            "distrib:required": "false",
        },
    )
    model = ET.SubElement(sbml, "model", {"id": f"biofax_{bioir.symbol_table.chassis_profile}"})
    list_comp = ET.SubElement(model, "listOfCompartments")
    for comp_id in sorted({sp.compartment for sp in bioir.symbol_table.species}):
        ET.SubElement(list_comp, "compartment", {"id": comp_id, "constant": "true"})
    list_sp = ET.SubElement(model, "listOfSpecies")
    for sp in bioir.symbol_table.species:
        formula_str = "".join(f"{el}{cnt if cnt != 1 else ''}" for el, cnt in sorted(sp.formula.items()))
        ET.SubElement(
            list_sp,
            "species",
            {
                "id": sp.symbol,
                "compartment": sp.compartment,
                "fbc:charge": str(sp.charge),
                "fbc:chemicalFormula": formula_str,
                "hasOnlySubstanceUnits": "false",
                "boundaryCondition": "false",
                "constant": "false",
            },
        )
    # FBC flux bounds as global parameters referenced by each reaction
    list_par = ET.SubElement(model, "listOfParameters")
    bound_ids: dict[float, str] = {}

    def _bound_param(value: float) -> str:
        if value not in bound_ids:
            pid = f"fluxbound_{len(bound_ids)}"
            bound_ids[value] = pid
            ET.SubElement(list_par, "parameter", {"id": pid, "value": repr(float(value)), "constant": "true"})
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
                "id": rxn.rxn_id,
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
                ET.SubElement(reactants, "speciesReference", {"species": sym, "stoichiometry": str(-f), "constant": "true"})
            elif f > 0:
                ET.SubElement(products, "speciesReference", {"species": sym, "stoichiometry": str(f), "constant": "true"})

    product_rxn = bioir.body.observables.get("product_flux")
    if product_rxn:
        objectives = ET.SubElement(model, "fbc:listOfObjectives", {"fbc:activeObjective": "obj_max_product"})
        obj = ET.SubElement(objectives, "fbc:objective", {"fbc:id": "obj_max_product", "fbc:type": "maximize"})
        flux_objs = ET.SubElement(obj, "fbc:listOfFluxObjectives")
        ET.SubElement(flux_objs, "fbc:fluxObjective", {"fbc:reaction": product_rxn, "fbc:coefficient": "1"})

    raw = ET.tostring(sbml, encoding="utf-8", xml_declaration=True)
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    return seal_bytes(SealTag.SBML_EXPORT, raw)
