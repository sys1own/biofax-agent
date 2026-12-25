"""Standalone deterministic Python simulator exporter for certified BioIR models.

The emitted script embeds the exact stoichiometric matrix, bounds and objective of the sealed BioIR and
solves the flux LP with SciPy/HiGHS when executed - it is a real simulator, not a summary.
"""

from __future__ import annotations

import json
from pathlib import Path

from biofax_agent.schemas.bioir import BioIR
from biofax_agent.sim.network_lp import build_flux_model
from biofax_agent.storage.sealing import SealTag, seal_bytes


def export_standalone_python(bioir: BioIR, out_path: str | Path) -> str:
    """Emit a self-contained deterministic flux-balance simulation script for the BioIR."""
    model = build_flux_model(bioir.symbol_table)
    obs = bioir.body.observables
    objective = obs.get("product_flux") or next(iter(obs.values()), None)
    if objective is None or objective not in model.rxn_ids:
        raise ValueError("BioIR declares no valid product_flux observable to maximise")
    payload = {
        "chassis_profile": bioir.symbol_table.chassis_profile,
        "bioir_seal": bioir.bioir_seal,
        "objective": objective,
        "species": list(model.species),
        "reactions": list(model.rxn_ids),
        "S": [[float(x) for x in row] for row in model.S],
        "lb": [None if v == float("-inf") else v for v in model.lb],
        "ub": [None if v == float("inf") else v for v in model.ub],
    }
    lines = [
        '"""Auto-generated standalone Biofax-Agent flux simulator (requires numpy, scipy)."""',
        "import json",
        "import sys",
        "",
        "import numpy as np",
        "from scipy.optimize import linprog",
        "",
        f"BIOIR_SEAL = {bioir.bioir_seal!r}",
        f"MODEL = json.loads(r'''{json.dumps(payload, sort_keys=True)}''')",
        "",
        "",
        "def simulate(overrides=None):",
        '    """Maximise the product flux subject to S v = 0 and bounds; overrides maps reaction id -> (lo, hi)."""',
        '    rxns = MODEL["reactions"]',
        '    lb = list(MODEL["lb"])',
        '    ub = list(MODEL["ub"])',
        "    for rid, (lo, hi) in (overrides or {}).items():",
        "        lb[rxns.index(rid)], ub[rxns.index(rid)] = lo, hi",
        '    c = np.zeros(len(rxns)); c[rxns.index(MODEL["objective"])] = -1.0',
        '    res = linprog(c, A_eq=np.array(MODEL["S"]), b_eq=np.zeros(len(MODEL["species"])),',
        '                  bounds=list(zip(lb, ub)), method="highs")',
        "    if not res.success:",
        '        return {"status": "INFEASIBLE_OR_FAILED", "message": res.message}',
        '    return {"status": "OPTIMAL", "objective": float(-res.fun),',
        '            "flux": {r: float(v) for r, v in zip(rxns, res.x) if abs(v) > 1e-9}}',
        "",
        "",
        'if __name__ == "__main__":',
        '    print(json.dumps({"chassis": MODEL["chassis_profile"], "bioir_seal": BIOIR_SEAL, **simulate()}, indent=2))',
        "    sys.exit(0)",
        "",
    ]
    raw = "\n".join(lines).encode("utf-8")
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    return seal_bytes(SealTag.STANDALONE_SIM, raw)
