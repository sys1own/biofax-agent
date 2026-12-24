//! Deterministic NSGA-II non-dominated Pareto frontier extractor for growth-coupled production.

#[derive(Debug, Clone, PartialEq)]
pub struct ParetoPoint {
    pub id: usize,
    pub growth_rate: f64,
    pub product_flux: f64,
}

/// Extract non-dominated frontier maximizing (growth_rate, product_flux).
pub fn extract_pareto_frontier(points: &[ParetoPoint]) -> Vec<ParetoPoint> {
    let mut front = Vec::new();
    for p in points {
        let dominated = points.iter().any(|q| {
            q.id != p.id
                && q.growth_rate >= p.growth_rate
                && q.product_flux >= p.product_flux
                && (q.growth_rate > p.growth_rate || q.product_flux > p.product_flux)
        });
        if !dominated {
            front.push(p.clone());
        }
    }
    front.sort_by(|a, b| a.growth_rate.total_cmp(&b.growth_rate));
    front
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_growth_production_pareto() {
        let pts = vec![
            ParetoPoint { id: 0, growth_rate: 0.8, product_flux: 2.0 },
            ParetoPoint { id: 1, growth_rate: 0.5, product_flux: 8.0 },
            ParetoPoint { id: 2, growth_rate: 0.4, product_flux: 5.0 }, // dominated by 1
            ParetoPoint { id: 3, growth_rate: 0.2, product_flux: 12.0 },
        ];
        let front = extract_pareto_frontier(&pts);
        let ids: Vec<usize> = front.iter().map(|p| p.id).collect();
        assert_eq!(ids, vec![3, 1, 0]);
    }
}
