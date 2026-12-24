"""Offline regression tests locking Phase 3 live DeepSeek provider fixes."""

from __future__ import annotations

from pathlib import Path

import pytest

from biofax_agent.control.deepseek_provider import (
    ModelPricing,
    _parse_json_strict_or_salvage,
    load_deepseek_pricing,
)
from biofax_agent.governance.budget_governor import BudgetGovernor
from biofax_agent.storage.state_db import StateDB


def test_pricing_json_loads_and_computes_cached_discount() -> None:
    base_url, models = load_deepseek_pricing()
    assert base_url.startswith("https://api.deepseek.com")
    assert "deepseek-chat" in models and "deepseek-reasoner" in models

    p: ModelPricing = models["deepseek-chat"]
    uncached_cost = p.compute_usd(prompt_tokens=2000, cached_tokens=0, completion_tokens=500)
    cached_cost = p.compute_usd(prompt_tokens=2000, cached_tokens=1200, completion_tokens=500)
    assert cached_cost < uncached_cost


def test_stage_b_json_salvage_strips_markdown_fences() -> None:
    fenced = '```json\n{"pathway_name": "ethanol", "entities": ["glc__D_c"]}\n```'
    parsed = _parse_json_strict_or_salvage(fenced)
    assert parsed["pathway_name"] == "ethanol"
    assert parsed["entities"] == ["glc__D_c"]


def test_budget_governor_enforces_hard_cap_and_reserve(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    gov = BudgetGovernor(db=db, cap_usd=1.0, reserve_fraction=0.125)
    assert gov.can_spend(0.85, role="SEARCH") is True
    assert gov.can_spend(0.90, role="SEARCH") is False  # protected 12.5% CERTIFY reserve
    assert gov.can_spend(0.90, role="CERTIFY") is True
    with pytest.raises(ValueError):
        _parse_json_strict_or_salvage("{unterminated")
