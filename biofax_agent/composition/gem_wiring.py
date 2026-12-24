"""Deterministic pathway-to-chassis GEM wiring producing SystemModelIR."""

from __future__ import annotations

from biofax_agent.composition.tarjan_scc import select_tear_points
from biofax_agent.schemas.bioir import FrozenBioSymbolTable
from biofax_agent.schemas.problem_map import SystemModelIR, SystemModuleIR, SystemPort


def wire_pathway_to_chassis(symbol_table: FrozenBioSymbolTable) -> SystemModelIR:
    """Wire native chassis reactions and heterologous pathway reactions into a SystemModelIR."""
    sp_map = {s.symbol: s for s in symbol_table.species}
    native_rxns = [r for r in symbol_table.reactions if not r.is_heterologous]
    het_rxns = [r for r in symbol_table.reactions if r.is_heterologous]

    def _ports(rxns, sign: int) -> list[SystemPort]:
        syms: set[str] = set()
        for r in rxns:
            for sym, c in r.stoichiometry.items():
                if (sign < 0 and c.num < 0) or (sign > 0 and c.num > 0):
                    syms.add(sym)
        return [
            SystemPort(
                symbol=s,
                compartment=sp_map[s].compartment if s in sp_map else "c",
                inchikey=sp_map[s].inchikey if s in sp_map else None,
                mnx_id=sp_map[s].mnx_id if s in sp_map else None,
            )
            for s in sorted(syms)
        ]

    chassis_mod = SystemModuleIR(
        module_id="chassis_gem",
        role="CHASSIS_GEM",
        inputs=_ports(native_rxns, -1),
        outputs=_ports(native_rxns, 1),
        reaction_ids=[r.rxn_id for r in native_rxns],
    )
    het_mod = SystemModuleIR(
        module_id="heterologous_pathway",
        role="HETEROLOGOUS_PATHWAY",
        inputs=_ports(het_rxns, -1),
        outputs=_ports(het_rxns, 1),
        reaction_ids=[r.rxn_id for r in het_rxns],
    )

    chassis_outs = {p.symbol for p in chassis_mod.outputs}
    het_ins = {p.symbol for p in het_mod.inputs}
    het_outs = {p.symbol for p in het_mod.outputs}
    chassis_ins = {p.symbol for p in chassis_mod.inputs}

    edges: list[tuple[str, str, str]] = []
    for sym in sorted(chassis_outs & het_ins):
        edges.append(("chassis_gem", "heterologous_pathway", sym))
    for sym in sorted(het_outs & chassis_ins):
        edges.append(("heterologous_pathway", "chassis_gem", sym))

    graph: dict[str, list[str]] = {"chassis_gem": [], "heterologous_pathway": []}
    for src, dst, _ in edges:
        if dst not in graph[src]:
            graph[src].append(dst)

    return SystemModelIR(
        chassis_profile=symbol_table.chassis_profile,
        modules=[chassis_mod, het_mod],
        wiring_edges=edges,
        scc_tear_points=select_tear_points(graph),
    )
