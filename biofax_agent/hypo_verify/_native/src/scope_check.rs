//! Scope check & Kahn topological sort for acyclic let-binding DAGs.

use std::collections::{BTreeMap, BTreeSet, VecDeque};

pub fn check_acyclic_let_dag(deps: &BTreeMap<String, BTreeSet<String>>) -> Result<Vec<String>, Vec<String>> {
    let mut indeg: BTreeMap<String, usize> = BTreeMap::new();
    let mut adj: BTreeMap<String, Vec<String>> = BTreeMap::new();

    for (node, dset) in deps {
        indeg.entry(node.clone()).or_insert(0);
        for d in dset {
            if deps.contains_key(d) {
                adj.entry(d.clone()).or_default().push(node.clone());
                *indeg.entry(node.clone()).or_insert(0) += 1;
            }
        }
    }

    let mut q: VecDeque<String> = indeg
        .iter()
        .filter(|(_, &deg)| deg == 0)
        .map(|(k, _)| k.clone())
        .collect();
    let mut order = Vec::new();
    while let Some(u) = q.pop_front() {
        order.push(u.clone());
        if let Some(nbrs) = adj.get(&u) {
            for v in nbrs {
                if let Some(d) = indeg.get_mut(v) {
                    *d -= 1;
                    if *d == 0 {
                        q.push_back(v.clone());
                    }
                }
            }
        }
    }

    if order.len() == deps.len() {
        Ok(order)
    } else {
        let cycle: Vec<String> = indeg.into_iter().filter(|(_, d)| *d > 0).map(|(k, _)| k).collect();
        Err(cycle)
    }
}
