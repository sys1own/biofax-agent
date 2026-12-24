"""Append-only BLAKE3 hash chain for billing, progress, and audit trails."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from biofax_agent.storage.sealing import SealTag, canonical_jcs_bytes, seal_bytes

GENESIS_HASH = "0" * 64


@dataclass(frozen=True)
class HashChainEntry:
    seq: int
    prev_hash: str
    tag: int
    payload_jcs: str
    entry_hash: str


class HashChain:
    """Deterministic append-only BLAKE3 hash chain."""

    def __init__(self, tag: SealTag = SealTag.BILLING_ENTRY) -> None:
        self.tag = tag
        self._entries: list[HashChainEntry] = []

    @property
    def entries(self) -> list[HashChainEntry]:
        return list(self._entries)

    @property
    def head_hash(self) -> str:
        return self._entries[-1].entry_hash if self._entries else GENESIS_HASH

    def append(self, payload: Any) -> HashChainEntry:
        seq = len(self._entries)
        prev = self.head_hash
        jcs = canonical_jcs_bytes(payload).decode("utf-8")
        material = f"{seq}|{prev}|{jcs}".encode("utf-8")
        entry_hash = seal_bytes(self.tag, material)
        entry = HashChainEntry(
            seq=seq,
            prev_hash=prev,
            tag=int(self.tag),
            payload_jcs=jcs,
            entry_hash=entry_hash,
        )
        self._entries.append(entry)
        return entry

    @staticmethod
    def verify_entries(entries: list[HashChainEntry]) -> tuple[bool, str]:
        prev = GENESIS_HASH
        for idx, e in enumerate(entries):
            if e.seq != idx:
                return False, f"Sequence mismatch at index {idx}: got {e.seq}"
            if e.prev_hash != prev:
                return False, f"Broken prev_hash link at seq {idx}"
            material = f"{e.seq}|{e.prev_hash}|{e.payload_jcs}".encode("utf-8")
            expected = seal_bytes(e.tag, material)
            if expected != e.entry_hash:
                return False, f"BLAKE3 digest mismatch at seq {idx}"
            prev = e.entry_hash
        return True, "ok"
