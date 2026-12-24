"""Deterministic Tarjan strongly connected components (SCC) and loop tear-point selection."""

from __future__ import annotations


def find_sccs(graph: dict[str, list[str]]) -> list[list[str]]:
    """Return strongly connected components in deterministic reverse-topological order."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = index
        lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)

        for w in sorted(graph.get(v, [])):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])

        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(sorted(comp))

    for node in sorted(graph.keys()):
        if node not in indices:
            strongconnect(node)
    return sccs


def select_tear_points(graph: dict[str, list[str]]) -> list[str]:
    """Select deterministic tear nodes for every nontrivial SCC (size > 1 or self-loop)."""
    tears: list[str] = []
    for comp in find_sccs(graph):
        if len(comp) > 1:
            tears.append(comp[0])
        elif len(comp) == 1 and comp[0] in graph.get(comp[0], []):
            tears.append(comp[0])
    return sorted(tears)
