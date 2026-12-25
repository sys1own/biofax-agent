//! Standalone Biofax verified multi-function simulator (`biofax.sim_archive.v1`), Rust target.
//!
//! JSON request on stdin -> JSON response on stdout. LPs are solved by the vendored `biofax_sim_runtime` (Clarabel.rs).
//! The sealed model is compiled into the binary from `model_spec.json`.

use biofax_sim_runtime::hybrid_eval::math_eval_request;
use biofax_sim_runtime::lp_highs::solve_lp_highs;
use serde_json::{json, Map, Value};
use std::io::{Read, Write};

const SPEC: &str = include_str!("../model_spec.json");
const BIG_M: f64 = 1000.0;
const ACTIVE_EPS: f64 = 1e-9;
const MDF_FLUX_EPS: f64 = 1e-6;
const R_GAS: f64 = 8.314462618e-3;
const MDF_SHADOW_EPS: f64 = 1e-3;
const IN_DOMAIN: &str = "IN_CERTIFIED_DOMAIN";
const OUT_DOMAIN: &str = "OUT_OF_CERTIFIED_DOMAIN";

struct SimErr {
    code: String,
    msg: String,
}

fn bad<T>(code: &str, msg: String) -> Result<T, SimErr> {
    Err(SimErr { code: code.to_string(), msg })
}

struct Ecm {
    kcat: Vec<Option<f64>>,
    mw: Vec<Option<f64>>,
    budget: Option<f64>,
    osm: Option<f64>,
}

struct Model {
    seal: String,
    chassis: Value,
    init_lock_seal: Value,
    species: Vec<String>,
    rxns: Vec<String>,
    is_ex: Vec<bool>,
    lb: Vec<f64>,
    ub: Vec<f64>,
    rows: Vec<(Vec<(usize, f64)>, f64, f64)>,
    col_terms: Vec<Vec<(usize, f64)>>,
    feed: usize,
    prod: usize,
    atpm: usize,
    ngam: f64,
    gam: f64,
    uptake_max: f64,
    mu_floor: f64,
    feedstock: String,
    product: String,
    dg0: Vec<Option<f64>>,
    conc: Vec<(f64, f64)>,
    pins: Vec<(String, String, f64, f64)>,
    temp_k: f64,
    act_one: Vec<String>,
    refflux: Vec<f64>,
    archetypes: Vec<String>,
    ecm: Option<Ecm>,
    ode_vol: Option<f64>,
}

fn opt_f(v: &Value) -> Option<f64> {
    v.as_f64()
}

fn load() -> Model {
    let s: Value = serde_json::from_str(SPEC).expect("embedded model_spec.json");
    let species: Vec<String> = s["species"].as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect();
    let rxns: Vec<String> = s["rxn_ids"].as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect();
    let n = rxns.len();
    let mut rows_t: Vec<Vec<(usize, f64)>> = vec![vec![]; species.len()];
    let mut col_terms: Vec<Vec<(usize, f64)>> = vec![vec![]; n];
    for t in s["S"].as_array().unwrap() {
        let i = t[0].as_u64().unwrap() as usize;
        let j = t[1].as_u64().unwrap() as usize;
        let a = t[2].as_i64().unwrap() as f64 / t[3].as_i64().unwrap() as f64;
        rows_t[i].push((j, a));
        col_terms[j].push((i, a));
    }
    let rows: Vec<(Vec<(usize, f64)>, f64, f64)> =
        rows_t.into_iter().filter(|r| !r.is_empty()).map(|r| (r, 0.0, 0.0)).collect();
    let lb: Vec<f64> = s["lb"].as_array().unwrap().iter().map(|x| opt_f(x).unwrap_or(f64::NEG_INFINITY)).collect();
    let ub: Vec<f64> = s["ub"].as_array().unwrap().iter().map(|x| opt_f(x).unwrap_or(f64::INFINITY)).collect();
    let find = |name: &str| rxns.iter().position(|r| r == name).expect("reaction in model");
    let lock = &s["lock"];
    let md = &s["mdf"];
    let mut refflux = vec![0.0; n];
    if let Some(o) = s["reference_flux"].as_object() {
        for (k, v) in o {
            if let Some(j) = rxns.iter().position(|r| r == k) {
                refflux[j] = v.as_f64().unwrap_or(0.0);
            }
        }
    }
    let ecm = if s["ecm"].is_object() {
        let e = &s["ecm"];
        Some(Ecm {
            kcat: e["kcat_s_inv"].as_array().unwrap().iter().map(opt_f).collect(),
            mw: e["mw_kda"].as_array().unwrap().iter().map(opt_f).collect(),
            budget: opt_f(&e["proteome_budget_g_gdw"]),
            osm: opt_f(&e["osmotic_ceiling_M"]),
        })
    } else {
        None
    };
    Model {
        seal: s["bioir_seal"].as_str().unwrap_or("").to_string(),
        chassis: s["chassis_profile"].clone(),
        init_lock_seal: s["init_lock_seal"].clone(),
        species,
        is_ex: s["is_exchange"].as_array().unwrap().iter().map(|x| x.as_bool().unwrap()).collect(),
        lb,
        ub,
        rows,
        col_terms,
        feed: find(s["feed_ex"].as_str().unwrap()),
        prod: find(s["prod_ex"].as_str().unwrap()),
        atpm: find(s["atpm_id"].as_str().unwrap()),
        ngam: s["ngam"].as_f64().unwrap(),
        gam: s["gam"].as_f64().unwrap(),
        uptake_max: lock["uptake_max"].as_f64().unwrap(),
        mu_floor: lock["mu_min"].as_f64().unwrap(),
        feedstock: lock["feedstock"].as_str().unwrap().to_string(),
        product: lock["product"].as_str().unwrap().to_string(),
        dg0: md["dg0"].as_array().unwrap().iter().map(opt_f).collect(),
        conc: md["conc_bounds_M"].as_array().unwrap().iter().map(|p| (p[0].as_f64().unwrap(), p[1].as_f64().unwrap())).collect(),
        pins: md["ratio_pins"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| (p[0].as_str().unwrap().to_string(), p[1].as_str().unwrap().to_string(), p[2].as_f64().unwrap(), p[3].as_f64().unwrap()))
            .collect(),
        temp_k: md["temp_k"].as_f64().unwrap_or(310.15),
        act_one: md["activity_one"].as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect(),
        refflux,
        archetypes: s["archetypes"].as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect(),
        ecm,
        ode_vol: if s["ode"].is_object() { s["ode"]["cell_volume_l_gdw"].as_f64() } else { None },
        rxns,
    }
}

impl Model {
    fn has(&self, a: &str) -> bool {
        self.archetypes.iter().any(|x| x == a)
    }
    fn n(&self) -> usize {
        self.rxns.len()
    }
}

// ------------------------------------------------------------------------------------------------ LP
struct Sol {
    status: &'static str,
    obj: f64,
    flux: Vec<f64>,
}

fn solve_flux(m: &Model, c: &[f64], lb: &[f64], ub: &[f64], maximize: bool) -> Sol {
    let r = solve_lp_highs(c, lb, ub, &m.rows, maximize);
    if r.status == "OPTIMAL" {
        let flux = r.primal.iter().map(|v| if v.abs() < ACTIVE_EPS { 0.0 } else { *v }).collect();
        Sol { status: "OPTIMAL", obj: r.objective, flux }
    } else if r.status == "INFEASIBLE" {
        Sol { status: "INFEASIBLE", obj: f64::NAN, flux: vec![] }
    } else {
        Sol { status: "INCONCLUSIVE", obj: f64::NAN, flux: vec![] }
    }
}

type Overrides = Vec<(usize, f64, f64)>;

fn operating_bounds(m: &Model, uptake: f64, mu: f64, ov: &Overrides) -> (Vec<f64>, Vec<f64>) {
    let mut lb = m.lb.clone();
    let mut ub = m.ub.clone();
    lb[m.feed] = -uptake;
    ub[m.feed] = 0.0;
    lb[m.atpm] = m.ngam + m.gam * mu;
    ub[m.atpm] = BIG_M;
    for (j, lo, hi) in ov {
        lb[*j] = *lo;
        ub[*j] = *hi;
    }
    (lb, ub)
}

fn residual(m: &Model, lb: &[f64], ub: &[f64], v: &[f64]) -> f64 {
    let mut worst = 0.0f64;
    for (terms, _, _) in &m.rows {
        let s: f64 = terms.iter().map(|(j, a)| a * v[*j]).sum();
        worst = worst.max(s.abs());
    }
    for j in 0..v.len() {
        if lb[j].is_finite() {
            worst = worst.max(lb[j] - v[j]);
        }
        if ub[j].is_finite() {
            worst = worst.max(v[j] - ub[j]);
        }
    }
    worst.max(0.0)
}

// ----------------------------------------------------------------------------------------------- MDF
struct MdfSetup {
    active: Vec<usize>,
    rows: Vec<Vec<f64>>,
    dg0: Vec<f64>,
    ln_b: Vec<(f64, f64)>,
    pins: Vec<(usize, usize, f64, f64)>,
}

fn mdf_setup(m: &Model, flux: &[f64]) -> Result<MdfSetup, String> {
    let active: Vec<usize> = (0..m.n()).filter(|&j| !m.is_ex[j] && flux[j].abs() > MDF_FLUX_EPS).collect();
    if active.is_empty() {
        return Err("no active internal reactions".into());
    }
    if active.iter().any(|&j| m.dg0[j].is_none()) {
        return Err("missing dG0' for active reactions".into());
    }
    let mut mets: Vec<usize> = vec![];
    for &j in &active {
        for (i, _) in &m.col_terms[j] {
            if !m.act_one.contains(&m.species[*i]) && !mets.contains(i) {
                mets.push(*i);
            }
        }
    }
    mets.sort_by(|a, b| m.species[*a].cmp(&m.species[*b]));
    let mut rows = vec![];
    let mut dg0 = vec![];
    for &j in &active {
        let sign = if flux[j] > 0.0 { 1.0 } else { -1.0 };
        let mut row = vec![0.0; mets.len()];
        for (i, a) in &m.col_terms[j] {
            if let Some(p) = mets.iter().position(|x| x == i) {
                row[p] = sign * a;
            }
        }
        rows.push(row);
        dg0.push(sign * m.dg0[j].unwrap());
    }
    let ln_b: Vec<(f64, f64)> = mets.iter().map(|&i| (m.conc[i].0.ln(), m.conc[i].1.ln())).collect();
    let mut pins = vec![];
    for (a, b, lo, hi) in &m.pins {
        let pa = mets.iter().position(|&i| &m.species[i] == a);
        let pb = mets.iter().position(|&i| &m.species[i] == b);
        if let (Some(x), Some(y)) = (pa, pb) {
            pins.push((x, y, lo.ln(), hi.ln()));
        }
    }
    Ok(MdfSetup { active, rows, dg0, ln_b, pins })
}

fn mdf_solve(st: &MdfSetup, dg0: &[f64], temp_k: f64) -> Option<f64> {
    let rt = R_GAS * temp_k;
    let nm = st.ln_b.len();
    let mut rows: Vec<(Vec<(usize, f64)>, f64, f64)> = vec![];
    for (i, g) in dg0.iter().enumerate() {
        let mut t = vec![(0usize, 1.0)];
        for q in 0..nm {
            t.push((1 + q, rt * st.rows[i][q]));
        }
        rows.push((t, f64::NEG_INFINITY, -g));
    }
    for (num, den, lo, hi) in &st.pins {
        rows.push((vec![(1 + num, 1.0), (1 + den, -1.0)], f64::NEG_INFINITY, *hi));
        rows.push((vec![(1 + num, -1.0), (1 + den, 1.0)], f64::NEG_INFINITY, -lo));
    }
    let mut c = vec![0.0; nm + 1];
    c[0] = 1.0;
    let mut cl = vec![f64::NEG_INFINITY];
    let mut cu = vec![f64::INFINITY];
    for (lo, hi) in &st.ln_b {
        cl.push(*lo);
        cu.push(*hi);
    }
    let r = solve_lp_highs(&c, &cl, &cu, &rows, true);
    if r.status == "OPTIMAL" {
        Some(r.primal[0])
    } else {
        None
    }
}

fn mdf_analysis(m: &Model, flux: &[f64], shadow: bool) -> Value {
    let st = match mdf_setup(m, flux) {
        Ok(s) => s,
        Err(reason) => return json!({"status": "UNAVAILABLE", "mdf_kj_mol": null, "reason": reason}),
    };
    let base = match mdf_solve(&st, &st.dg0, m.temp_k) {
        Some(b) => b,
        None => return json!({"status": "INFEASIBLE", "mdf_kj_mol": null, "reason": "MDF LP not optimal"}),
    };
    let mut out = json!({"status": "OPTIMAL", "mdf_kj_mol": base, "n_active_reactions": st.active.len()});
    if shadow {
        let mut sh = Map::new();
        for (k, &j) in st.active.iter().enumerate() {
            let mut bumped = st.dg0.clone();
            bumped[k] += MDF_SHADOW_EPS;
            let v = mdf_solve(&st, &bumped, m.temp_k);
            sh.insert(m.rxns[j].clone(), json!(match v { Some(x) => ((x - base) / MDF_SHADOW_EPS).abs(), None => 0.0 }));
        }
        out["shadow_prices"] = Value::Object(sh);
    }
    out
}

fn ecm_evaluation(m: &Model, flux: &[f64]) -> Value {
    let e = match &m.ecm {
        Some(e) => e,
        None => return json!({"status": "UNAVAILABLE", "reason": "model carries no kcat / molecular-weight data"}),
    };
    let st = match mdf_setup(m, flux) {
        Ok(s) => s,
        Err(r) => return json!({"status": "UNAVAILABLE", "reason": r}),
    };
    let ln_ref: Vec<f64> = st.ln_b.iter().map(|(a, b)| 0.5 * (a + b)).collect();
    let rt = R_GAS * m.temp_k;
    let mut total = 0.0;
    let mut min_df = f64::INFINITY;
    for (k, &j) in st.active.iter().enumerate() {
        let mut dot = 0.0;
        for q in 0..ln_ref.len() {
            dot += st.rows[k][q] * ln_ref[q];
        }
        let df = -(st.dg0[k] + rt * dot);
        min_df = min_df.min(df);
        if df <= 1e-6 {
            return json!({"status": "INFEASIBLE", "reason": format!("near_equilibrium_stall_rxn_{}", m.rxns[j]),
                          "min_driving_force_kj_mol": df, "profile": "geometric_mean_reference"});
        }
        let (kc, mw) = match (e.kcat[j], e.mw[j]) {
            (Some(a), Some(b)) => (a, b),
            _ => return json!({"status": "UNAVAILABLE", "reason": format!("no kcat/MW for active reaction {}", m.rxns[j])}),
        };
        let thermo = 1.0 / (1.0 - (-df / rt).exp());
        total += (flux[j].abs() / 3.6e6) * (mw * 1000.0) / kc.max(1e-9) * thermo;
    }
    let osm: f64 = ln_ref.iter().map(|x| x.exp()).sum();
    let mut reason = "ok";
    if let Some(c) = e.osm {
        if osm > c + 1e-9 {
            reason = "osmotic_ceiling_exceeded";
        }
    }
    if reason == "ok" {
        if let Some(b) = e.budget {
            if total > b + 1e-9 {
                reason = "proteome_budget_exceeded";
            }
        }
    }
    json!({"status": if reason == "ok" { "OPTIMAL" } else { "INFEASIBLE" }, "reason": reason, "total_enzyme_mass_g_gdw": total,
           "proteome_budget_g_gdw": e.budget, "total_osm_M": osm, "osmotic_ceiling_M": e.osm,
           "min_driving_force_kj_mol": min_df, "profile": "geometric_mean_reference"})
}

// ------------------------------------------------------------------------------------------- domain
#[derive(Clone)]
struct Dom {
    ok: bool,
    violations: Vec<String>,
}

fn g(x: f64) -> String {
    format!("{}", x)
}

fn check_domain(m: &Model, uptake: f64, mu: f64, ov: &Overrides) -> Dom {
    let mut v = vec![];
    if uptake > m.uptake_max + 1e-9 {
        v.push(format!("glucose_uptake={} > {} mmol/gDW/h (INIT_LOCK uptake ceiling)", g(uptake), g(m.uptake_max)));
    }
    if uptake < 0.0 {
        v.push(format!("glucose_uptake={} < 0 mmol/gDW/h", g(uptake)));
    }
    if mu < m.mu_floor - 1e-12 {
        v.push(format!("mu_min={} < {} 1/h (INIT_LOCK growth floor)", g(mu), g(m.mu_floor)));
    }
    for (j, lo, hi) in ov {
        if *lo < m.lb[*j] - 1e-12 || *hi > m.ub[*j] + 1e-12 {
            v.push(format!("bound override {}=[{}, {}] widens sealed bounds [{}, {}]", m.rxns[*j], g(*lo), g(*hi), g(m.lb[*j]), g(m.ub[*j])));
        }
    }
    Dom { ok: v.is_empty(), violations: v }
}

fn merge_domain(checks: &[Dom], what: &str) -> Dom {
    let bad: Vec<&Dom> = checks.iter().filter(|c| !c.ok).collect();
    if bad.is_empty() {
        return Dom { ok: true, violations: vec![] };
    }
    let mut uniq: Vec<String> = vec![];
    for c in &bad {
        for s in &c.violations {
            let key = s.split('=').next().unwrap_or(s).to_string();
            if !uniq.iter().any(|u| u.starts_with(&key)) {
                uniq.push(s.clone());
            }
        }
    }
    uniq.push(format!("{} of {} {} lie outside the certified domain", bad.len(), checks.len(), what));
    Dom { ok: false, violations: uniq }
}

fn dom_tag(d: &Dom) -> &'static str {
    if d.ok { IN_DOMAIN } else { OUT_DOMAIN }
}

fn dom_json(d: &Dom) -> Value {
    json!({"in_certified_domain": d.ok, "status_tag": dom_tag(d), "violations": d.violations})
}

// ------------------------------------------------------------------------------------------- args
// Strict argument contract (identical in the python / rust / cpp20 targets; see parity_compare.NEGATIVE_VECTORS):
// finite JSON numbers only (never bool / null / string), integer literals for step counts, no silent coercion to a default.
fn finite_number(x: &Value, what: &str) -> Result<f64, SimErr> {
    match x {
        Value::Number(n) => match n.as_f64() {
            Some(f) if f.is_finite() => Ok(f),
            _ => bad("BAD_ARGUMENT", format!("{} must be a finite JSON number", what)),
        },
        _ => bad("BAD_ARGUMENT", format!("{} must be a finite JSON number", what)),
    }
}

fn num(args: &Value, key: &str, default: f64, lo: f64, hi: f64) -> Result<f64, SimErr> {
    let v = match args.get(key) {
        None => default,
        Some(x) => finite_number(x, &format!("'{}'", key))?,
    };
    if !(lo <= v && v <= hi) {
        return bad("BAD_ARGUMENT", format!("'{}' must be within [{}, {}]", key, g(lo), g(hi)));
    }
    Ok(v)
}

fn int_arg(args: &Value, key: &str, default: i64, lo: i64, hi: i64) -> Result<usize, SimErr> {
    let v = match args.get(key) {
        None => default,
        Some(Value::Number(n)) if n.is_i64() || n.is_u64() => match n.as_i64() {
            Some(i) => i,
            None => return bad("BAD_ARGUMENT", format!("'{}' must be within [{}, {}]", key, lo, hi)),
        },
        Some(_) => return bad("BAD_ARGUMENT", format!("'{}' must be an integer", key)),
    };
    if v < lo || v > hi {
        return bad("BAD_ARGUMENT", format!("'{}' must be within [{}, {}]", key, lo, hi));
    }
    Ok(v as usize)
}

fn flag_arg(args: &Value, key: &str) -> Result<bool, SimErr> {
    match args.get(key) {
        None => Ok(false),
        Some(Value::Bool(b)) => Ok(*b),
        Some(_) => bad("BAD_ARGUMENT", format!("'{}' must be a JSON boolean", key)),
    }
}

/// NaN / Infinity / overflowing numeric literals are not RFC-8259 JSON; reject them with the same typed error as the other targets.
fn reject_nonfinite_literals(raw: &str) -> Result<(), SimErr> {
    let b = raw.as_bytes();
    let (mut i, mut in_str) = (0usize, false);
    while i < b.len() {
        let c = b[i];
        if in_str {
            if c == b'\\' {
                i += 1;
            } else if c == b'"' {
                in_str = false;
            }
            i += 1;
            continue;
        }
        if c == b'"' {
            in_str = true;
            i += 1;
        } else if b[i..].starts_with(b"NaN") || b[i..].starts_with(b"Infinity") || b[i..].starts_with(b"-Infinity") {
            return bad("BAD_ARGUMENT", "non-finite JSON literal (NaN / Infinity) is not allowed".to_string());
        } else if c == b'-' || c.is_ascii_digit() {
            let st = i;
            while i < b.len() && (b[i].is_ascii_digit() || matches!(b[i], b'-' | b'+' | b'.' | b'e' | b'E')) {
                i += 1;
            }
            if let Ok(f) = raw[st..i].parse::<f64>() {
                if f.is_infinite() {
                    return bad("BAD_ARGUMENT", "numeric literal overflows a finite double".to_string());
                }
            }
        } else {
            i += 1;
        }
    }
    Ok(())
}

fn point(m: &Model, args: &Value) -> Result<(f64, f64, Overrides), SimErr> {
    if let Some(o) = args.as_object() {
        for k in o.keys() {
            if !["glucose_uptake", "mu_min", "bound_overrides", "include_flux"].contains(&k.as_str()) {
                return bad("BAD_ARGUMENT", format!("unknown probe argument(s): {}", k));
            }
        }
    }
    let uptake = num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0)?;
    let mu = num(args, "mu_min", m.mu_floor, 0.0, 10.0)?;
    Ok((uptake, mu, overrides_of(m, args)?))
}

fn overrides_of(m: &Model, args: &Value) -> Result<Overrides, SimErr> {
    let mut ov: Overrides = vec![];
    if let Some(raw) = args.get("bound_overrides") {
        let o = match raw.as_object() {
            Some(o) => o,
            None => return bad("BAD_ARGUMENT", "bound_overrides must be an object {reaction_id: [lo, hi]}".to_string()),
        };
        for (rid, pair) in o {
            let j = match m.rxns.iter().position(|r| r == rid) {
                Some(j) => j,
                None => return bad("BAD_ARGUMENT", format!("unknown reaction '{}' in bound_overrides", rid)),
            };
            let arr = match pair.as_array() {
                Some(a) if a.len() == 2 => a,
                _ => return bad("BAD_ARGUMENT", format!("bound_overrides[{}] must be exactly [lo, hi]", rid)),
            };
            let lo = finite_number(&arr[0], &format!("bound_overrides[{}][0]", rid))?;
            let hi = finite_number(&arr[1], &format!("bound_overrides[{}][1]", rid))?;
            if lo > hi {
                return bad("BAD_ARGUMENT", format!("bound_overrides[{}] needs lo <= hi", rid));
            }
            ov.push((j, lo, hi));
        }
    }
    Ok(ov)
}

fn fin(x: f64) -> Value {
    if x.is_finite() { json!(x) } else { Value::Null }
}

// -------------------------------------------------------------------------------------- functions
struct Probe {
    json: Value,
    dom: Dom,
}

fn probe_core(m: &Model, uptake: f64, mu: f64, ov: &Overrides, full: bool, flux_out: bool) -> Probe {
    let (lb, ub) = operating_bounds(m, uptake, mu, ov);
    let mut c = vec![0.0; m.n()];
    c[m.prod] = 1.0;
    let sol = solve_flux(m, &c, &lb, &ub, true);
    let dom = check_domain(m, uptake, mu, ov);
    let mut o = json!({"glucose_uptake": uptake, "mu_min": mu, "fba_status": sol.status,
        "v_prod_max": if sol.status == "OPTIMAL" { fin(sol.obj) } else { Value::Null },
        "domain_status": dom_tag(&dom), "violations": dom.violations});
    if sol.status == "OPTIMAL" && full {
        let flux = &sol.flux;
        o["residual"] = json!(residual(m, &lb, &ub, flux));
        let mdf = mdf_analysis(m, flux, false);
        o["mdf_status"] = mdf["status"].clone();
        o["mdf_kj_mol"] = mdf["mdf_kj_mol"].clone();
        o["active_reactions"] = json!((0..m.n()).filter(|&j| !m.is_ex[j] && flux[j].abs() > ACTIVE_EPS).count());
        if m.has("CONVEX_ECM_ALLOCATION") && m.ecm.is_some() {
            o["ecm"] = ecm_evaluation(m, flux);
        }
        if flux_out {
            let mut f = Map::new();
            for j in 0..m.n() {
                if flux[j] != 0.0 {
                    f.insert(m.rxns[j].clone(), json!(flux[j]));
                }
            }
            o["flux"] = Value::Object(f);
        }
    }
    Probe { json: o, dom }
}

type FnOut = Result<(Value, Dom), SimErr>;

fn fn_probe(m: &Model, args: &Value) -> FnOut {
    let (u, mu, ov) = point(m, args)?;
    let want_flux = flag_arg(args, "include_flux")?;
    let p = probe_core(m, u, mu, &ov, true, want_flux);
    Ok((p.json, p.dom))
}

fn axis_of(args: &Value, key: &str, default: &str) -> Result<String, SimErr> {
    let a = match args.get(key) {
        None => default.to_string(),
        Some(Value::String(x)) => x.clone(),
        Some(_) => return bad("BAD_ARGUMENT", "axis must be one of glucose_uptake, mu_min".to_string()),
    };
    if a != "glucose_uptake" && a != "mu_min" {
        return bad("BAD_ARGUMENT", "axis must be one of glucose_uptake, mu_min".to_string());
    }
    Ok(a)
}

fn axis_default_hi(m: &Model, axis: &str) -> f64 {
    if axis == "glucose_uptake" { 1.4 * m.uptake_max } else { (2.0 * m.mu_floor).max(0.5) }
}

fn axis_values(args: &Value, prefix: &str, hi: f64, max_steps: f64, default_steps: f64) -> Result<Vec<f64>, SimErr> {
    let start = num(args, &format!("{}start", prefix), 0.0, 0.0, 1000.0)?;
    let stop = num(args, &format!("{}stop", prefix), hi, 0.0, 1000.0)?;
    let steps = int_arg(args, &format!("{}steps", prefix), default_steps as i64, 2, max_steps as i64)?;
    Ok((0..steps).map(|k| start + (stop - start) * (k as f64) / ((steps - 1) as f64)).collect())
}

fn boundary(m: &Model, axis: &str) -> f64 {
    if axis == "glucose_uptake" { m.uptake_max } else { m.mu_floor }
}

fn kind(axis: &str) -> &'static str {
    if axis == "glucose_uptake" { "upper" } else { "lower" }
}

fn fn_sweep_1d(m: &Model, args: &Value) -> FnOut {
    let axis = axis_of(args, "axis", "glucose_uptake")?;
    let xs = axis_values(args, "", axis_default_hi(m, &axis), 201.0, 25.0)?;
    let u0 = num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0)?;
    let mu0 = num(args, "mu_min", m.mu_floor, 0.0, 10.0)?;
    let mut pts = vec![];
    let mut checks = vec![];
    for x in xs {
        let (u, mu) = if axis == "glucose_uptake" { (x, mu0) } else { (u0, x) };
        let p = probe_core(m, u, mu, &vec![], false, false);
        pts.push(json!({"x": x, "fba_status": p.json["fba_status"], "v_prod_max": p.json["v_prod_max"], "domain_status": p.json["domain_status"]}));
        checks.push(p.dom);
    }
    Ok((json!({"axis": axis, "points": pts, "certified_boundary": boundary(m, &axis), "boundary_kind": kind(&axis)}), merge_domain(&checks, "sweep points")))
}

fn fn_sweep_2d(m: &Model, args: &Value) -> FnOut {
    let xa = axis_of(args, "x_axis", "glucose_uptake")?;
    let ya = axis_of(args, "y_axis", "mu_min")?;
    if xa == ya {
        return bad("BAD_ARGUMENT", "x_axis and y_axis must differ".to_string());
    }
    let xs = axis_values(args, "x_", axis_default_hi(m, &xa), 41.0, 5.0)?;
    let ys = axis_values(args, "y_", axis_default_hi(m, &ya), 41.0, 5.0)?;
    let mut cells = vec![];
    let mut checks = vec![];
    for y in &ys {
        for x in &xs {
            let (u, mu) = if xa == "glucose_uptake" { (*x, *y) } else { (*y, *x) };
            let p = probe_core(m, u, mu, &vec![], false, false);
            cells.push(json!({"x": x, "y": y, "fba_status": p.json["fba_status"], "v_prod_max": p.json["v_prod_max"], "domain_status": p.json["domain_status"]}));
            checks.push(p.dom);
        }
    }
    Ok((json!({"x_axis": xa, "y_axis": ya, "xs": xs, "ys": ys, "cells": cells, "x_boundary": boundary(m, &xa), "y_boundary": boundary(m, &ya),
        "x_boundary_kind": kind(&xa), "y_boundary_kind": kind(&ya)}), merge_domain(&checks, "grid cells")))
}

fn fn_sensitivity(m: &Model, args: &Value) -> FnOut {
    let (uptake, mu, ov) = point(m, args)?;
    let base = probe_core(m, uptake, mu, &ov, false, false);
    let dom = base.dom.clone();
    let mut out = json!({"glucose_uptake": uptake, "mu_min": mu, "fba_status": base.json["fba_status"], "v_prod_max": base.json["v_prod_max"],
        "dv_du": null, "dv_dmu": null, "binding_constraints": [], "mdf_shadow_prices": {}, "method": "one-sided finite difference"});
    if base.json["fba_status"] != "OPTIMAL" {
        return Ok((out, dom));
    }
    let bv = base.json["v_prod_max"].as_f64().unwrap();
    let fd = |axis_u: bool| -> Value {
        let h = 1e-3 * (if axis_u { uptake } else { mu }).abs().max(1.0);
        for sgn in [1.0f64, -1.0] {
            let (u2, m2) = if axis_u { (uptake + sgn * h, mu) } else { (uptake, mu + sgn * h) };
            if u2 < 0.0 || m2 < 0.0 {
                continue;
            }
            let r = probe_core(m, u2, m2, &ov, false, false);
            if r.json["fba_status"] == "OPTIMAL" {
                return json!(sgn * (r.json["v_prod_max"].as_f64().unwrap() - bv) / h);
            }
        }
        Value::Null
    };
    out["dv_du"] = fd(true);
    out["dv_dmu"] = fd(false);
    let (lb, ub) = operating_bounds(m, uptake, mu, &ov);
    let mut c = vec![0.0; m.n()];
    c[m.prod] = 1.0;
    let sol = solve_flux(m, &c, &lb, &ub, true);
    let mut bind = vec![];
    for j in 0..m.n() {
        let v = sol.flux[j];
        for (kind, bound) in [("lower", lb[j]), ("upper", ub[j])] {
            if bound.is_finite() && bound.abs() < BIG_M - 1.0 && (v - bound).abs() <= 1e-7 * bound.abs().max(1.0) {
                bind.push(json!({"reaction": m.rxns[j], "kind": kind, "bound": bound, "flux": v}));
            }
        }
    }
    out["binding_constraints"] = json!(bind);
    let mdf = mdf_analysis(m, &sol.flux, true);
    out["mdf_status"] = mdf["status"].clone();
    out["mdf_kj_mol"] = mdf["mdf_kj_mol"].clone();
    out["mdf_shadow_prices"] = mdf.get("shadow_prices").cloned().unwrap_or(json!({}));
    Ok((out, dom))
}

fn fn_bound_scan(m: &Model, args: &Value) -> FnOut {
    let mut lv: Vec<f64> = vec![0.0, 0.25, 0.5];
    if let Some(x) = args.get("levels") {
        let arr = match x.as_array() {
            Some(a) if !a.is_empty() && a.len() <= 8 => a,
            _ => return bad("BAD_ARGUMENT", "levels must be a list of 1-8 capacity fractions in [0, 1)".to_string()),
        };
        lv.clear();
        for e in arr {
            match e.as_f64() {
                Some(f) if (0.0..1.0).contains(&f) => lv.push(f),
                _ => return bad("BAD_ARGUMENT", "levels must be capacity fractions in [0, 1)".to_string()),
            }
        }
    }
    let uptake = num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0)?;
    let mu = num(args, "mu_min", m.mu_floor, 0.0, 10.0)?;
    let base = probe_core(m, uptake, mu, &vec![], false, false);
    let dom = base.dom.clone();
    let mut out = json!({"glucose_uptake": uptake, "mu_min": mu, "levels": lv, "baseline_v_prod_max": base.json["v_prod_max"],
        "baseline_status": base.json["fba_status"], "reactions": [],
        "attenuation": "flux capacity of one reaction limited to level x its sealed reference flux"});
    if base.json["fba_status"] != "OPTIMAL" {
        return Ok((out, dom));
    }
    let bv = base.json["v_prod_max"].as_f64().unwrap();
    let (lb0, ub0) = operating_bounds(m, uptake, mu, &vec![]);
    let mut c = vec![0.0; m.n()];
    c[m.prod] = 1.0;
    let mut reactions = vec![];
    for j in 0..m.n() {
        let r = m.refflux[j];
        if m.is_ex[j] || r.abs() <= ACTIVE_EPS {
            continue;
        }
        let mut cells = vec![];
        for f in &lv {
            let mut lb = lb0.clone();
            let mut ub = ub0.clone();
            if r > 0.0 {
                ub[j] = ub[j].min(f * r);
            } else {
                lb[j] = lb[j].max(f * r);
            }
            let sol = solve_flux(m, &c, &lb, &ub, true);
            let v = if sol.status == "OPTIMAL" { fin(sol.obj) } else { Value::Null };
            let ret = if sol.status == "OPTIMAL" && bv != 0.0 { json!(sol.obj / bv) } else { Value::Null };
            cells.push(json!({"level": f, "fba_status": sol.status, "v_prod_max": v, "retention": ret}));
        }
        let essential = lv[0] == 0.0 && cells[0]["fba_status"] != "OPTIMAL";
        reactions.push(json!({"rxn_id": m.rxns[j], "reference_flux": r, "cells": cells, "essential": essential}));
    }
    out["reactions"] = json!(reactions);
    Ok((out, dom))
}

fn fn_pareto(m: &Model, args: &Value) -> FnOut {
    let uptake = num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0)?;
    let n = int_arg(args, "n_points", 9, 2, 101)?;
    let (lb, ub) = operating_bounds(m, uptake, 0.0, &vec![]);
    let mut c = vec![0.0; m.n()];
    c[m.atpm] = 1.0;
    let top = solve_flux(m, &c, &lb, &ub, true);
    if top.status != "OPTIMAL" || m.gam <= 0.0 {
        return Ok((json!({"glucose_uptake": uptake, "mu_max": null, "points": [], "fba_status": top.status}), check_domain(m, uptake, m.mu_floor, &vec![])));
    }
    let mu_max = ((top.obj - m.ngam) / m.gam).max(0.0);
    let mu_lo = num(args, "mu_lo", m.mu_floor, 0.0, 10.0)?;
    let mu_hi = num(args, "mu_hi", mu_max, 0.0, 10.0)?;
    let mut pts = vec![];
    let mut checks = vec![];
    for k in 0..n {
        let mu = mu_lo + (mu_hi - mu_lo) * (k as f64) / ((n - 1) as f64);
        let p = probe_core(m, uptake, mu, &vec![], false, false);
        pts.push(json!({"mu": mu, "fba_status": p.json["fba_status"], "v_prod": p.json["v_prod_max"], "domain_status": p.json["domain_status"]}));
        checks.push(p.dom);
    }
    Ok((json!({"glucose_uptake": uptake, "mu_max": mu_max, "mu_lo": mu_lo, "mu_hi": mu_hi, "points": pts, "fba_status": "OPTIMAL"}), merge_domain(&checks, "frontier points")))
}

fn fn_trajectory(m: &Model, args: &Value) -> FnOut {
    let vol = match (m.ode_vol, m.has("ODE_PDE")) {
        (Some(v), true) => v,
        _ => return bad("SIM_FUNCTION_DISABLED", "trajectory requires the ODE_PDE archetype, which is not active for this certified model".to_string()),
    };
    let t_end = num(args, "t_end_h", 0.002, 1e-6, 10.0)?;
    let steps = int_arg(args, "steps", 200, 4, 5000)?;
    let pert = num(args, "perturbation", 0.5, 0.05, 20.0)?;
    let scale = num(args, "flux_scale", 1.0, 0.0, 10.0)?;
    let mut pools: Vec<usize> = vec![];
    for i in 0..m.species.len() {
        if m.act_one.contains(&m.species[i]) {
            continue;
        }
        let mut f = 0.0;
        for j in 0..m.n() {
            for (ii, a) in &m.col_terms[j] {
                if *ii == i {
                    f += a.abs() * m.refflux[j].abs();
                }
            }
        }
        if 0.5 * f > ACTIVE_EPS {
            pools.push(i);
        }
    }
    let np = pools.len();
    let ref_x: Vec<f64> = pools.iter().map(|&i| 1e3 * (m.conc[i].0 * m.conc[i].1).sqrt()).collect();
    let v: Vec<f64> = m.refflux.iter().map(|x| scale * x).collect();
    let mut terms: Vec<(f64, Vec<(usize, f64)>, Vec<(usize, f64)>)> = vec![];
    for j in 0..m.n() {
        if v[j].abs() <= ACTIVE_EPS {
            continue;
        }
        let d = if v[j] > 0.0 { 1.0 } else { -1.0 };
        let mut subs = vec![];
        let mut prods = vec![];
        for (i, a) in &m.col_terms[j] {
            if let Some(k) = pools.iter().position(|p| p == i) {
                let s = d * a;
                if s < 0.0 { subs.push((k, s.abs())); } else { prods.push((k, s.abs())); }
            }
        }
        terms.push((v[j].abs(), subs, prods));
    }
    let pd = |x: &Vec<f64>| -> (Vec<f64>, Vec<f64>) {
        let mut p = vec![0.0; np];
        let mut dd = vec![0.0; np];
        for (av, subs, prods) in &terms {
            let mut r = *av;
            for (k, a) in subs {
                r *= if *a != 1.0 { (x[*k] / ref_x[*k]).powf(*a) } else { x[*k] / ref_x[*k] };
            }
            for (k, a) in prods {
                p[*k] += a * r / vol;
            }
            for (k, a) in subs {
                dd[*k] += a * r / vol;
            }
        }
        (p, dd)
    };
    let mut x: Vec<f64> = ref_x.iter().map(|r| pert * r).collect();
    let dt = t_end / (steps as f64);
    let every = std::cmp::max(1, steps / 40);
    let mut times = vec![0.0];
    let mut min_val = x.iter().cloned().fold(f64::INFINITY, f64::min);
    for s in 0..steps {
        let (p0, d0) = pd(&x);
        let y1: Vec<f64> = (0..np).map(|k| (x[k] + dt * p0[k]) / (1.0 + dt * d0[k] / x[k])).collect();
        let (p1, d1) = pd(&y1);
        x = (0..np).map(|k| (x[k] + dt * 0.5 * (p0[k] + p1[k])) / (1.0 + dt * 0.5 * (d0[k] + d1[k]) / y1[k])).collect();
        min_val = min_val.min(x.iter().cloned().fold(f64::INFINITY, f64::min));
        if (s + 1) % every == 0 || s == steps - 1 {
            times.push((s as f64 + 1.0) * dt);
        }
    }
    let (pr, dr) = pd(&ref_x);
    let rho = (0..np).map(|k| dr[k] / ref_x[k]).fold(f64::INFINITY, f64::min);
    let rho = if rho.is_finite() { rho } else { 0.0 };
    let mut final_m = Map::new();
    let mut refs = Map::new();
    for k in 0..np {
        final_m.insert(m.species[pools[k]].clone(), json!(x[k]));
        refs.insert(m.species[pools[k]].clone(), json!(ref_x[k]));
    }
    let maxdev = (0..np).map(|k| (x[k] - ref_x[k]).abs() / ref_x[k]).fold(0.0, f64::max);
    let resid = (0..np).map(|k| (pr[k] - dr[k]).abs()).fold(0.0, f64::max);
    let uptake_eff = v[m.feed].abs();
    let dom = check_domain(m, uptake_eff, m.mu_floor, &vec![]);
    let names: Vec<&String> = pools.iter().map(|&i| &m.species[i]).collect();
    Ok((json!({"t_end_h": t_end, "steps": steps, "perturbation": pert, "flux_scale": scale, "integrator": "MPRK22(1.0)", "pools": names,
        "reference_mM": refs, "final_mM": final_m, "times_h": times, "series": {}, "max_rel_deviation_final": maxdev, "min_value_mM": min_val,
        "positivity_ok": min_val > 0.0, "min_rho_conv": rho, "rho_conv_ok": rho > 0.05, "steady_state_residual_mM_h": resid}), dom))
}

fn info(m: &Model) -> Value {
    let ode = m.ode_vol.is_some() && m.has("ODE_PDE");
    let mut fns = vec![];
    for n in ["info", "probe", "sweep_1d", "sweep_2d", "sensitivity", "bound_scan", "trajectory", "pareto_query", "batch"] {
        if n == "trajectory" && !ode {
            fns.push(json!({"name": n, "enabled": false, "reason": "Trajectory requires the ODE_PDE archetype, which is not active for this certified model."}));
        } else {
            fns.push(json!({"name": n, "enabled": true, "reason": ""}));
        }
    }
    json!({"schema": "biofax.sim_archive.v1", "model_seal": m.seal, "chassis_profile": m.chassis, "init_lock_seal": m.init_lock_seal,
        "n_reactions": m.n(), "n_species": m.species.len(), "feedstock": m.feedstock, "product": m.product, "archetypes": m.archetypes,
        "functions": fns, "domain_box": {"glucose_uptake": [0.0, m.uptake_max], "mu_min": [m.mu_floor, null], "reaction_bounds": "no sealed bound may be widened"},
        "ecm_enabled": m.ecm.is_some() && m.has("CONVEX_ECM_ALLOCATION"), "target": "rust",
        "growth_model": if m.gam > 0.0 { "gam_atp_proxy" } else { "none" }, "mu_min_binding": m.gam > 0.0})
}

fn handle(m: &Model, req: &Value) -> Result<Value, SimErr> {
    if !req.is_object() {
        return bad("BAD_REQUEST", "request must be a JSON object".to_string());
    }
    let fname = req.get("function").and_then(|x| x.as_str()).unwrap_or("").to_string();
    let empty = json!({});
    let args = match req.get("args") {
        None | Some(Value::Null) => &empty,
        Some(a) if a.is_object() => a,
        _ => return bad("BAD_REQUEST", "args must be an object".to_string()),
    };
    if fname == "info" {
        return Ok(json!({"ok": true, "function": "info", "domain_status": IN_DOMAIN,
            "domain_check": {"in_certified_domain": true, "status_tag": IN_DOMAIN, "violations": []}, "result": info(m), "model_seal": m.seal}));
    }
    if fname == "batch" {
        let reqs = match args.get("requests").and_then(|x| x.as_array()) {
            Some(r) => r,
            None => return bad("BAD_REQUEST", "batch needs args.requests (list)".to_string()),
        };
        let mut resps = vec![];
        for r in reqs {
            match handle(m, r) {
                Ok(v) => resps.push(v),
                Err(e) => resps.push(json!({"ok": false, "function": r.get("function"), "error": {"code": e.code, "message": e.msg}})),
            }
        }
        return Ok(json!({"ok": true, "function": "batch", "responses": resps, "model_seal": m.seal}));
    }
    if fname == "math_eval" {
        // total-function math (25-operator registry): a mathematical failure is a typed *result*, a malformed request a BAD_ARGUMENT
        return match math_eval_request(args) {
            Ok(result) => Ok(json!({"ok": true, "function": "math_eval", "result": result, "model_seal": m.seal})),
            Err(msg) => bad("BAD_ARGUMENT", msg),
        };
    }
    let (result, dom) = match fname.as_str() {
        "probe" => fn_probe(m, args)?,
        "sweep_1d" => fn_sweep_1d(m, args)?,
        "sweep_2d" => fn_sweep_2d(m, args)?,
        "sensitivity" => fn_sensitivity(m, args)?,
        "bound_scan" => fn_bound_scan(m, args)?,
        "trajectory" => fn_trajectory(m, args)?,
        "pareto_query" => fn_pareto(m, args)?,
        other => return bad("UNKNOWN_FUNCTION", format!("unknown function '{}'", other)),
    };
    Ok(json!({"ok": true, "function": fname, "domain_status": dom_tag(&dom), "domain_check": dom_json(&dom), "result": result, "model_seal": m.seal}))
}

fn main() {
    let mut raw = String::new();
    if std::io::stdin().read_to_string(&mut raw).is_err() {
        println!("{}", json!({"ok": false, "error": {"code": "BAD_REQUEST", "message": "cannot read stdin"}}));
        std::process::exit(2);
    }
    let model = load();
    if let Err(e) = reject_nonfinite_literals(&raw) {
        println!("{}", json!({"ok": false, "error": {"code": e.code, "message": e.msg}}));
        std::process::exit(2);
    }
    let req: Value = match serde_json::from_str(&raw) {
        Ok(v) => v,
        Err(e) => {
            println!("{}", json!({"ok": false, "error": {"code": "BAD_REQUEST", "message": e.to_string()}}));
            std::process::exit(2);
        }
    };
    match handle(&model, &req) {
        Ok(v) => {
            std::io::stdout().write_all(v.to_string().as_bytes()).expect("stdout");
        }
        Err(e) => {
            println!("{}", json!({"ok": false, "error": {"code": e.code, "message": e.msg}}));
            std::process::exit(2);
        }
    }
}
