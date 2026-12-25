"""Crash-resumable SQLite WAL state store for Biofax-Agent."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from biofax_agent.storage.hash_chain import GENESIS_HASH, HashChain, HashChainEntry
from biofax_agent.storage.sealing import SealTag, canonical_jcs_bytes, seal_bytes

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS run_metadata (
    key TEXT PRIMARY KEY,
    value_jcs TEXT NOT NULL,
    seal_hex TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS hypothesis_nodes (
    node_id TEXT PRIMARY KEY,
    parent_id TEXT,
    node_kind TEXT NOT NULL,          -- 'OR' | 'AND'
    status TEXT NOT NULL,             -- 'OPEN' | 'EXPANDED' | 'CERTIFIED' | 'REFUTED' | 'PRUNED'
    archetype TEXT NOT NULL,
    fidelity_rung INTEGER NOT NULL DEFAULT 0,
    visits INTEGER NOT NULL DEFAULT 0,
    value_sum REAL NOT NULL DEFAULT 0.0,
    eig_prior REAL NOT NULL DEFAULT 0.5,
    payload_jcs TEXT NOT NULL,
    seal_hex TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS map_elites_archive (
    cell_id INTEGER PRIMARY KEY,
    node_id TEXT NOT NULL,
    fitness REAL NOT NULL,
    descriptor_jcs TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS refutation_ledger (
    cert_id TEXT PRIMARY KEY,
    cert_type TEXT NOT NULL,
    category TEXT NOT NULL,           -- 'PROVEN_LIMIT' | 'REFUTED_REGION' | 'FORMULATION_FRICTION'
    policy TEXT NOT NULL DEFAULT 'NEGATIVE_CONSTRAINT_ONLY',
    payload_jcs TEXT NOT NULL,
    seal_hex TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS billing_chain (
    seq INTEGER PRIMARY KEY,
    prev_hash TEXT NOT NULL,
    tag INTEGER NOT NULL,
    payload_jcs TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sim_compile_jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    target_lang TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    status TEXT NOT NULL,          -- QUEUED | COMPILING | PARITY_CHECKING | READY | FAILED | TIMEOUT | UNSUPPORTED_TOOLCHAIN | INTERRUPTED
    payload_jcs TEXT NOT NULL,
    seal_hex TEXT NOT NULL,        -- BLAKE3 tag 0x33
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    cycle INTEGER PRIMARY KEY,
    mode TEXT NOT NULL,
    progress_score REAL NOT NULL,
    payload_jcs TEXT NOT NULL,
    seal_hex TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


class StateDB:
    """Crash-resumable SQLite WAL ledger with BLAKE3 integrity verification."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StateDB:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def set_metadata(self, key: str, value: Any, tag: SealTag = SealTag.RUN_MANIFEST) -> str:
        jcs = canonical_jcs_bytes(value).decode("utf-8")
        seal = seal_bytes(tag, jcs.encode("utf-8"))
        self._conn.execute(
            "INSERT OR REPLACE INTO run_metadata (key, value_jcs, seal_hex, updated_at) VALUES (?, ?, ?, ?)",
            (key, jcs, seal, time.time()),
        )
        self._conn.commit()
        return seal

    def get_metadata(self, key: str) -> tuple[Any, str] | None:
        row = self._conn.execute(
            "SELECT value_jcs, seal_hex FROM run_metadata WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["value_jcs"]), row["seal_hex"]

    def upsert_hypothesis_node(
        self,
        node_id: str,
        parent_id: str | None,
        node_kind: str,
        status: str,
        archetype: str,
        fidelity_rung: int,
        visits: int,
        value_sum: float,
        eig_prior: float,
        payload: dict[str, Any],
    ) -> str:
        jcs = canonical_jcs_bytes(payload).decode("utf-8")
        seal = seal_bytes(SealTag.HYPOTHESIS_NODE, f"{node_id}|{jcs}".encode("utf-8"))
        self._conn.execute(
            """
            INSERT OR REPLACE INTO hypothesis_nodes
            (node_id, parent_id, node_kind, status, archetype, fidelity_rung, visits, value_sum, eig_prior, payload_jcs, seal_hex, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node_id,
                parent_id,
                node_kind,
                status,
                archetype,
                fidelity_rung,
                visits,
                value_sum,
                eig_prior,
                jcs,
                seal,
                time.time(),
            ),
        )
        self._conn.commit()
        return seal

    def list_hypothesis_nodes(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM hypothesis_nodes ORDER BY created_at ASC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload_jcs"])
            out.append(d)
        return out

    def upsert_map_elite(self, cell_id: int, node_id: str, fitness: float, descriptor: list[float]) -> None:
        jcs = canonical_jcs_bytes(descriptor).decode("utf-8")
        self._conn.execute(
            "INSERT OR REPLACE INTO map_elites_archive (cell_id, node_id, fitness, descriptor_jcs, updated_at) VALUES (?, ?, ?, ?, ?)",
            (cell_id, node_id, fitness, jcs, time.time()),
        )
        self._conn.commit()

    def list_map_elites(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM map_elites_archive ORDER BY cell_id ASC").fetchall()
        return [
            {
                "cell_id": r["cell_id"],
                "node_id": r["node_id"],
                "fitness": r["fitness"],
                "descriptor": json.loads(r["descriptor_jcs"]),
            }
            for r in rows
        ]

    def record_refutation(
        self,
        cert_id: str,
        cert_type: str,
        category: str,
        payload: dict[str, Any],
        tag: SealTag,
    ) -> str:
        jcs = canonical_jcs_bytes(payload).decode("utf-8")
        seal = seal_bytes(tag, jcs.encode("utf-8"))
        self._conn.execute(
            """
            INSERT OR REPLACE INTO refutation_ledger
            (cert_id, cert_type, category, policy, payload_jcs, seal_hex, created_at)
            VALUES (?, ?, ?, 'NEGATIVE_CONSTRAINT_ONLY', ?, ?, ?)
            """,
            (cert_id, cert_type, category, jcs, seal, time.time()),
        )
        self._conn.commit()
        return seal

    def list_refutations(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM refutation_ledger ORDER BY created_at ASC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload_jcs"])
            out.append(d)
        return out

    def append_billing(self, payload: dict[str, Any]) -> HashChainEntry:
        row = self._conn.execute(
            "SELECT seq, entry_hash FROM billing_chain ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        seq = 0 if row is None else int(row["seq"]) + 1
        prev = GENESIS_HASH if row is None else str(row["entry_hash"])
        tag = int(SealTag.BILLING_ENTRY)
        jcs = canonical_jcs_bytes(payload).decode("utf-8")
        entry_hash = seal_bytes(tag, f"{seq}|{prev}|{jcs}".encode("utf-8"))
        self._conn.execute(
            "INSERT INTO billing_chain (seq, prev_hash, tag, payload_jcs, entry_hash, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (seq, prev, tag, jcs, entry_hash, time.time()),
        )
        self._conn.commit()
        return HashChainEntry(seq=seq, prev_hash=prev, tag=tag, payload_jcs=jcs, entry_hash=entry_hash)

    def billing_total_usd(self) -> float:
        """Sum of every settled USD amount recorded on the hash-chained billing ledger."""
        total = 0.0
        for r in self._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq ASC").fetchall():
            payload = json.loads(r["payload_jcs"])
            if payload.get("settled"):
                total += float(payload.get("amount_usd", 0.0))
        return round(total, 8)

    def verify_billing_chain(self) -> tuple[bool, str]:
        rows = self._conn.execute("SELECT * FROM billing_chain ORDER BY seq ASC").fetchall()
        entries = [
            HashChainEntry(
                seq=r["seq"],
                prev_hash=r["prev_hash"],
                tag=r["tag"],
                payload_jcs=r["payload_jcs"],
                entry_hash=r["entry_hash"],
            )
            for r in rows
        ]
        return HashChain.verify_entries(entries)

    def save_checkpoint(self, cycle: int, mode: str, progress_score: float, payload: dict[str, Any]) -> str:
        jcs = canonical_jcs_bytes(payload).decode("utf-8")
        seal = seal_bytes(SealTag.CHECKPOINT_STATE, f"{cycle}|{mode}|{jcs}".encode("utf-8"))
        self._conn.execute(
            "INSERT OR REPLACE INTO checkpoints (cycle, mode, progress_score, payload_jcs, seal_hex, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cycle, mode, progress_score, jcs, seal, time.time()),
        )
        self._conn.commit()
        return seal

    def latest_checkpoint(self) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM checkpoints ORDER BY cycle DESC LIMIT 1").fetchone()
        if row is None:
            return None
        d = dict(row)
        d["payload"] = json.loads(d["payload_jcs"])
        return d

    # ------------------------------------------------------------------ simulator compile jobs (0x33)
    def upsert_sim_compile_job(
        self,
        job_id: str,
        project_id: str,
        run_id: str,
        target_lang: str,
        content_digest: str,
        status: str,
        payload: dict[str, Any] | None = None,
        started_at: float | None = None,
    ) -> str:
        """Crash-safe job row; the seal is BLAKE3(0x33 || "{job_id}|{status}|{content_digest}|{payload_jcs}")."""
        jcs = canonical_jcs_bytes(payload or {}).decode("utf-8")
        seal = seal_bytes(SealTag.SIM_BUILD_JOB, f"{job_id}|{status}|{content_digest}|{jcs}".encode("utf-8"))
        now = time.time()
        prev = self._conn.execute("SELECT started_at FROM sim_compile_jobs WHERE job_id = ?", (job_id,)).fetchone()
        started = float(prev["started_at"]) if prev is not None else (started_at if started_at is not None else now)
        self._conn.execute(
            """
            INSERT OR REPLACE INTO sim_compile_jobs
            (job_id, project_id, run_id, target_lang, content_digest, status, payload_jcs, seal_hex, started_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, project_id, run_id, target_lang, content_digest, status, jcs, seal, started, now),
        )
        self._conn.commit()
        return seal

    def list_sim_compile_jobs(self, project_id: str | None = None) -> list[dict[str, Any]]:
        if project_id is None:
            rows = self._conn.execute("SELECT * FROM sim_compile_jobs ORDER BY started_at ASC, job_id ASC").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM sim_compile_jobs WHERE project_id = ? ORDER BY started_at ASC, job_id ASC", (project_id,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload_jcs"])
            d["seal_ok"] = seal_bytes(
                SealTag.SIM_BUILD_JOB, f"{d['job_id']}|{d['status']}|{d['content_digest']}|{d['payload_jcs']}".encode("utf-8")
            ) == d["seal_hex"]
            out.append(d)
        return out

    def recover_interrupted_sim_jobs(self) -> list[str]:
        """Mark rows left QUEUED/COMPILING/PARITY_CHECKING by an abrupt process kill as INTERRUPTED (safe to retry)."""
        stale = self._conn.execute(
            "SELECT * FROM sim_compile_jobs WHERE status IN ('QUEUED', 'COMPILING', 'PARITY_CHECKING')"
        ).fetchall()
        recovered: list[str] = []
        for r in stale:
            payload = json.loads(r["payload_jcs"])
            payload.update(error_code="BUILD_INTERRUPTED", previous_status=r["status"])
            self.upsert_sim_compile_job(
                r["job_id"], r["project_id"], r["run_id"], r["target_lang"], r["content_digest"], "INTERRUPTED", payload
            )
            recovered.append(str(r["job_id"]))
        return recovered
