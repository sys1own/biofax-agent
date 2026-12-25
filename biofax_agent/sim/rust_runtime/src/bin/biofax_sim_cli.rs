//! `biofax_sim_cli`: reads a JSON LP batch on stdin, writes the JSON batch result on stdout.
//! Exit code 0 on success, 2 on malformed input. Never prints anything else on stdout.
//!
//! Modes (all JSON in / JSON out; the default LP batch protocol is unchanged):
//! * *(no flag)*       LP batch (`BatchRequest`), or `{"hybrid_batch": ...}` for the hybrid block solver
//! * `{"hybrid_enclosure": ...}`  interval Krawczyk root enclosure + interval Hurwitz stability of a cyclic hybrid block (G5/G12)
//! * `--math-batch`    `{"requests": [{"ast": ..., "env": {...}}, ...]}` -> total-function math results (typed errors, never NaN/Inf)
//! * `--version`       prints the runtime version without reading stdin

use biofax_sim_runtime::batch::{solve_batch, BatchRequest};
use biofax_sim_runtime::fixed_point_krawczyk::enclosure_batch;
use biofax_sim_runtime::hybrid_eval::{math_batch, solve_hybrid_batch, HybridBatchIn};
use std::io::{Read, Write};

fn main() {
    // `--version` must answer immediately, without waiting for stdin to reach EOF.
    if std::env::args().nth(1).as_deref() == Some("--version") {
        println!("biofax_sim_runtime {}", env!("CARGO_PKG_VERSION"));
        return;
    }
    let math_mode = std::env::args().skip(1).any(|a| a == "--math-batch");
    let mut raw = String::new();
    if std::io::stdin().read_to_string(&mut raw).is_err() {
        eprintln!("biofax_sim_cli: failed to read stdin");
        std::process::exit(2);
    }
    let value: serde_json::Value = match serde_json::from_str(&raw) {
        Ok(v) => v,
        Err(e) => {
            eprintln!("biofax_sim_cli: invalid request JSON: {e}");
            std::process::exit(2);
        }
    };
    if math_mode {
        match math_batch(&value) {
            Ok(resp) => {
                std::io::stdout().write_all(resp.to_string().as_bytes()).expect("stdout write");
            }
            Err(e) => {
                eprintln!("biofax_sim_cli: {e}");
                std::process::exit(2);
            }
        }
        return;
    }
    if let Some(h) = value.get("hybrid_enclosure") {
        match enclosure_batch(h) {
            Ok(resp) => {
                std::io::stdout().write_all(resp.to_string().as_bytes()).expect("stdout write");
            }
            Err(e) => {
                eprintln!("biofax_sim_cli: invalid hybrid_enclosure request: {e}");
                std::process::exit(2);
            }
        }
        return;
    }
    // Optional hybrid coupled-modeling dispatch; every other request is the unchanged LP batch protocol.
    if let Some(h) = value.get("hybrid_batch") {
        let hreq: HybridBatchIn = match serde_json::from_value(h.clone()) {
            Ok(r) => r,
            Err(e) => {
                eprintln!("biofax_sim_cli: invalid hybrid_batch request: {e}");
                std::process::exit(2);
            }
        };
        match solve_hybrid_batch(&hreq) {
            Ok(resp) => {
                let out = match serde_json::to_string(&resp) {
                    Ok(s) => s,
                    Err(e) => {
                        eprintln!("biofax_sim_cli: hybrid response not serialisable: {e}");
                        std::process::exit(2);
                    }
                };
                std::io::stdout().write_all(out.as_bytes()).expect("stdout write");
            }
            Err(e) => {
                eprintln!("biofax_sim_cli: {e}");
                std::process::exit(2);
            }
        }
        return;
    }
    let req: BatchRequest = match serde_json::from_value(value) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("biofax_sim_cli: invalid request JSON: {e}");
            std::process::exit(2);
        }
    };
    match solve_batch(&req) {
        Ok(resp) => {
            let out = serde_json::to_string(&resp).expect("serialisable response");
            std::io::stdout().write_all(out.as_bytes()).expect("stdout write");
        }
        Err(e) => {
            eprintln!("biofax_sim_cli: {e}");
            std::process::exit(2);
        }
    }
}
