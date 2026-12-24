"""Isolated RDKit SMARTS rule-matching and atom-mapping worker."""

from __future__ import annotations

import json
import sys
from typing import Any

from biofax_agent.sandbox.limits import ResourceLimits
from biofax_agent.sandbox.runner import run_isolated_worker


def _handle_request(req: dict[str, Any]) -> dict[str, Any]:
    try:
        from rdkit import Chem
        from rdkit.Chem import AllChem
    except ImportError:
        return {"status": "UNAVAILABLE", "error": "rdkit not installed"}

    substrate_smiles = req.get("substrate_smiles", "")
    product_smiles = req.get("product_smiles", "")
    rxn_smarts = req.get("rxn_smarts", "")

    sub_mol = Chem.MolFromSmiles(substrate_smiles)
    prod_mol = Chem.MolFromSmiles(product_smiles)
    if sub_mol is None or prod_mol is None:
        return {
            "status": "INVALID_SMILES",
            "matched": False,
            "unmapped_atoms": ["invalid_smiles"],
        }

    rxn = AllChem.ReactionFromSmarts(rxn_smarts)
    if rxn is None:
        return {"status": "INVALID_SMARTS", "matched": False, "unmapped_atoms": ["invalid_smarts"]}

    target_inchikey = Chem.MolToInchiKey(prod_mol)
    outputs = rxn.RunReactants((sub_mol,))
    matched = False
    for prod_tuple in outputs:
        for p in prod_tuple:
            try:
                Chem.SanitizeMol(p)
                if Chem.MolToInchiKey(p) == target_inchikey:
                    matched = True
                    break
            except Exception:
                continue
        if matched:
            break

    return {
        "status": "OK",
        "matched": matched,
        "substrate_inchikey": Chem.MolToInchiKey(sub_mol),
        "product_inchikey": target_inchikey,
        "unmapped_atoms": [] if matched else ["product_inchikey_mismatch"],
    }


def check_smarts_rule(
    substrate_smiles: str,
    product_smiles: str,
    rxn_smarts: str,
    limits: ResourceLimits | None = None,
) -> dict[str, Any]:
    return run_isolated_worker(
        "biofax_agent.sandbox.rdkit_worker",
        {
            "substrate_smiles": substrate_smiles,
            "product_smiles": product_smiles,
            "rxn_smarts": rxn_smarts,
        },
        limits=limits,
    )


if __name__ == "__main__":
    raw = sys.stdin.read()
    resp = _handle_request(json.loads(raw))
    sys.stdout.write(json.dumps(resp))
