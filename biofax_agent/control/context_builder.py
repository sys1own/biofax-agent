"""Epoch-Pinned Three-Tier Context Compiler (Block A || Block B || Block C <= 10,600 tokens, k=4)."""

from __future__ import annotations

from biofax_agent.schemas.control_contracts import CycleBrief, RepairSufficientState
from biofax_agent.storage.sealing import SealTag, seal_bytes

MAX_TOKENS_A = 4500
MAX_TOKENS_B = 3500
MAX_TOKENS_C = 2600
MAX_TOKENS_TOTAL = 10600


def _estimate_tokens(text: str) -> int:
    # Deterministic conservative approximation: ~4 chars per token
    return max(1, (len(text) + 3) // 4) if text else 0


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    max_chars = max_tokens * 4
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3] + "..."


class EpochContextCompiler:
    """Pins Block B for k=4 cycles to preserve KV-cache prefix hits while bounding total context <= 10,600."""

    def __init__(self, block_a_immutable: str, refresh_interval_k: int = 4) -> None:
        self.block_a = _truncate_to_tokens(block_a_immutable, MAX_TOKENS_A)
        self.k = refresh_interval_k
        self._cached_epoch: int = -1
        self._cached_block_b: str = ""

    def compile(
        self,
        cycle: int,
        world_model_summary: str,
        active_rss: RepairSufficientState | None,
    ) -> CycleBrief:
        epoch = cycle // self.k
        if epoch != self._cached_epoch:
            self._cached_epoch = epoch
            self._cached_block_b = _truncate_to_tokens(world_model_summary, MAX_TOKENS_B)

        rss_text = active_rss.model_dump_json() if active_rss is not None else "{}"
        block_c = _truncate_to_tokens(rss_text, MAX_TOKENS_C)

        ta = _estimate_tokens(self.block_a)
        tb = _estimate_tokens(self._cached_block_b)
        tc = _estimate_tokens(block_c)

        prefix_key = seal_bytes(
            SealTag.CYCLE_BRIEF,
            f"{self.block_a}||{self._cached_block_b}".encode("utf-8"),
        )
        return CycleBrief(
            epoch=epoch,
            cycle=cycle,
            block_a_immutable=self.block_a,
            block_b_epoch_world_model=self._cached_block_b,
            block_c_active_rss=block_c,
            tokens_a=ta,
            tokens_b=tb,
            tokens_c=tc,
            total_tokens=ta + tb + tc,
            prefix_cache_key=prefix_key,
        )
