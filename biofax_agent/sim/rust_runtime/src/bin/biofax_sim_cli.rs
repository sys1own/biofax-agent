//! `biofax_sim_cli`: reads a JSON LP batch on stdin, writes the JSON batch result on stdout.
//! Exit code 0 on success, 2 on malformed input. Never prints anything else on stdout.

use biofax_sim_runtime::batch::{solve_batch, BatchRequest};
use std::io::{Read, Write};

fn main() {
    // `--version` must answer immediately, without waiting for stdin to reach EOF.
    if std::env::args().nth(1).as_deref() == Some("--version") {
        println!("biofax_sim_runtime {}", env!("CARGO_PKG_VERSION"));
        return;
    }
    let mut raw = String::new();
    if std::io::stdin().read_to_string(&mut raw).is_err() {
        eprintln!("biofax_sim_cli: failed to read stdin");
        std::process::exit(2);
    }
    let req: BatchRequest = match serde_json::from_str(&raw) {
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
