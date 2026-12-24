"""Layer 2 compositional GEM wiring and Tarjan SCC loop tearing."""

from biofax_agent.composition.gem_wiring import wire_pathway_to_chassis
from biofax_agent.composition.tarjan_scc import find_sccs, select_tear_points

__all__ = ["find_sccs", "select_tear_points", "wire_pathway_to_chassis"]
