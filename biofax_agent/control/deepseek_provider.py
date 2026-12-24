"""Live DeepSeek API provider with Stage-A Reasoning -> Stage-B Fast JSON projection and BudgetGovernor metering."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from biofax_agent.governance.budget_governor import BudgetGovernor


@dataclass(frozen=True)
class ModelPricing:
    input_usd_per_mtok: float
    cached_input_usd_per_mtok: float
    output_usd_per_mtok: float

    def compute_usd(self, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> float:
        uncached = max(0, prompt_tokens - cached_tokens)
        return (
            (uncached * self.input_usd_per_mtok)
            + (cached_tokens * self.cached_input_usd_per_mtok)
            + (completion_tokens * self.output_usd_per_mtok)
        ) / 1_000_000.0


@dataclass(frozen=True)
class LiveCallUsage:
    model: str
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    cost_usd: float


@dataclass(frozen=True)
class TwoStageDecodeResult:
    stage_a_markdown: str
    stage_b_json: dict[str, Any]
    stage_a_usage: LiveCallUsage
    stage_b_usage: LiveCallUsage

    @property
    def total_cost_usd(self) -> float:
        return self.stage_a_usage.cost_usd + self.stage_b_usage.cost_usd

    @property
    def total_cached_tokens(self) -> int:
        return self.stage_a_usage.cached_tokens + self.stage_b_usage.cached_tokens

    @property
    def total_prompt_tokens(self) -> int:
        return self.stage_a_usage.prompt_tokens + self.stage_b_usage.prompt_tokens


def _parse_json_strict_or_salvage(raw: str) -> dict[str, Any]:
    """Parse Stage-B JSON; strip markdown fences or raise clearly on invalid JSON."""
    text = raw.strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    return dict(json.loads(text))


def load_deepseek_pricing(pricing_path: str | Path | None = None) -> tuple[str, dict[str, ModelPricing]]:
    path = Path(pricing_path) if pricing_path else Path(__file__).resolve().parents[2] / "pricing.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    ds = raw["providers"]["deepseek"]
    models = {
        mid: ModelPricing(
            input_usd_per_mtok=float(cfg["input_usd_per_mtok"]),
            cached_input_usd_per_mtok=float(cfg["cached_input_usd_per_mtok"]),
            output_usd_per_mtok=float(cfg["output_usd_per_mtok"]),
        )
        for mid, cfg in ds["models"].items()
    }
    return str(ds["base_url"]).rstrip("/"), models


class DeepSeekLiveProvider:
    """Metered DeepSeek OpenAI-compatible client enforcing BudgetGovernor caps."""

    def __init__(
        self,
        budget: BudgetGovernor,
        api_key: str | None = None,
        pricing_path: str | Path | None = None,
        timeout_secs: float = 90.0,
    ) -> None:
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        if not self.api_key:
            raise RuntimeError("DEEPSEEK_API_KEY environment variable is required for live provider calls")
        self.base_url, self.pricing = load_deepseek_pricing(pricing_path)
        self.budget = budget
        self.timeout_secs = timeout_secs
        self._cycle = 0

    def _chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int = 1024,
        json_mode: bool = False,
        role: str = "SEARCH",
    ) -> tuple[str, LiveCallUsage]:
        if model not in self.pricing:
            raise ValueError(f"Unknown DeepSeek model '{model}' in pricing.json")
        est_usd = max(0.005, (max_tokens * self.pricing[model].output_usd_per_mtok) / 1_000_000.0)
        if not self.budget.can_spend(est_usd, role=role):
            raise RuntimeError(f"BudgetGovernor ceiling reached before calling {model}")

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if json_mode and model == "deepseek-chat":
            body["response_format"] = {"type": "json_object"}
            body["temperature"] = 0.0

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=self.timeout_secs) as client:
            resp = client.post(f"{self.base_url}/chat/completions", headers=headers, json=body)
            resp.raise_for_status()
            data = resp.json()

        choice = data["choices"][0]["message"]
        content = str(choice.get("content") or choice.get("reasoning_content") or "")
        usage_raw = data.get("usage", {})
        prompt_tok = int(usage_raw.get("prompt_tokens", 0))
        cached_tok = int(
            usage_raw.get("prompt_cache_hit_tokens", 0)
            or usage_raw.get("prompt_tokens_details", {}).get("cached_tokens", 0)
        )
        comp_tok = int(usage_raw.get("completion_tokens", 0))
        cost_usd = self.pricing[model].compute_usd(prompt_tok, cached_tok, comp_tok)
        self._cycle += 1
        self.budget.charge(cost_usd, role=role, tier=model, cycle=self._cycle)
        return content, LiveCallUsage(
            model=model,
            prompt_tokens=prompt_tok,
            cached_tokens=cached_tok,
            completion_tokens=comp_tok,
            cost_usd=cost_usd,
        )

    def two_stage_decode(
        self,
        block_a_system: str,
        user_prompt: str,
        allowed_entities: list[str],
        use_reasoner: bool = True,
        role: str = "SEARCH",
    ) -> TwoStageDecodeResult:
        """Stage-A (Reasoning markdown) -> Stage-B (Fast JSON projection with entity allowlist parity)."""
        stage_a_model = "deepseek-reasoner" if use_reasoner else "deepseek-chat"
        stage_a_md, usage_a = self._chat(
            model=stage_a_model,
            messages=[
                {"role": "system", "content": block_a_system},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=2048 if use_reasoner else 1024,
            json_mode=False,
            role=role,
        )

        projection_prompt = (
            "Project the following metabolic analysis into compact, valid JSON with keys:\n"
            '{"pathway_name": str, "chassis_profile": str, "verdict_hypothesis": str, '
            '"entities": [str], "coupling_strategy": str, "notes": str}.\n'
            "Keep every string field concise (at most 25 words each).\n"
            f"Every item in entities MUST be chosen strictly from this allowlist: {json.dumps(allowed_entities)}.\n\n"
            f"Analysis:\n{stage_a_md[:2500]}"
        )
        stage_b_raw, usage_b = self._chat(
            model="deepseek-chat",
            messages=[
                {"role": "system", "content": block_a_system},
                {"role": "user", "content": projection_prompt},
            ],
            max_tokens=1024,
            json_mode=True,
            role=role,
        )
        parsed = _parse_json_strict_or_salvage(stage_b_raw)
        allowset = set(allowed_entities)
        raw_entities = parsed.get("entities", [])
        if isinstance(raw_entities, list):
            parsed["entities"] = [e for e in raw_entities if e in allowset]
        else:
            parsed["entities"] = []
        return TwoStageDecodeResult(
            stage_a_markdown=stage_a_md,
            stage_b_json=parsed,
            stage_a_usage=usage_a,
            stage_b_usage=usage_b,
        )
