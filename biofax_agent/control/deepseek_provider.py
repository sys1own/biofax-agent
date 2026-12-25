"""Live DeepSeek API provider with Stage-A Reasoning -> Stage-B Fast JSON projection and BudgetGovernor metering."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from biofax_agent.control.llm_two_stage import CallUsage, ProviderError, TwoStageJsonResult
from biofax_agent.governance.budget_governor import BudgetGovernor

# Stage-A (reasoner) completion budget. deepseek-reasoner counts its chain-of-thought inside `max_tokens`; the former
# 8000 cap was routinely exhausted before any answer was produced. A truncated call is rejected (PROVIDER_TRUNCATED).
STAGE_A_MAX_TOKENS = 24000
STAGE_A_CHAT_MAX_TOKENS = 4000
STAGE_B_MAX_TOKENS = 4000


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
    try:
        return dict(json.loads(text))
    except json.JSONDecodeError:
        # tolerate prose around a single top-level object, but never invent content
        m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if m is None:
            raise
        return dict(json.loads(m.group(0)))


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


def load_deepseek_roles(pricing_path: str | Path | None = None) -> dict[str, str]:
    """Map pricing.json model `role` (fast | reasoning) -> model id. Fails closed on a missing role."""
    path = Path(pricing_path) if pricing_path else Path(__file__).resolve().parents[2] / "pricing.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    roles = {cfg["role"]: mid for mid, cfg in raw["providers"]["deepseek"]["models"].items() if "role" in cfg}
    for needed in ("fast", "reasoning"):
        if needed not in roles:
            raise ProviderError(
                "PRICING_INVALID", f"pricing.json defines no '{needed}' model for deepseek", "Add a model with that role."
            )
    return roles


class DeepSeekLiveProvider:
    """Metered DeepSeek OpenAI-compatible client enforcing BudgetGovernor caps."""

    def __init__(
        self,
        budget: BudgetGovernor,
        api_key: str | None = None,
        pricing_path: str | Path | None = None,
        timeout_secs: float = 120.0,
        max_retries: int = 2,
    ) -> None:
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        if not self.api_key:
            raise ProviderError(
                "PROVIDER_API_KEY_MISSING",
                "DEEPSEEK_API_KEY is not set in the server environment.",
                "Export DEEPSEEK_API_KEY before starting `biofax serve`; no placeholder output is ever substituted.",
            )
        self.base_url, self.pricing = load_deepseek_pricing(pricing_path)
        self.roles = load_deepseek_roles(pricing_path)
        for role, mid in self.roles.items():
            if mid not in self.pricing:
                raise ProviderError("PRICING_INVALID", f"role '{role}' names unpriced model '{mid}'")
        self.budget = budget
        self.timeout_secs = timeout_secs
        self.max_retries = max_retries
        self._cycle = 0

    @staticmethod
    def _worst_case_usd(pricing: ModelPricing, messages: list[dict[str, str]], max_tokens: int) -> float:
        # conservative prompt estimate: 1 token per 3 characters, all uncached
        prompt_est = sum(len(m["content"]) for m in messages) / 3.0
        return (prompt_est * pricing.input_usd_per_mtok + max_tokens * pricing.output_usd_per_mtok) / 1_000_000.0

    def _post_with_retry(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        last: ProviderError | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with httpx.Client(timeout=self.timeout_secs) as client:
                    resp = client.post(f"{self.base_url}/chat/completions", headers=headers, json=body)
            except httpx.HTTPError as exc:
                last = ProviderError(
                    "PROVIDER_UNREACHABLE",
                    f"{type(exc).__name__} contacting {self.base_url}",
                    "Check network egress to the provider host and retry.",
                )
            else:
                if resp.status_code == 200:
                    try:
                        return dict(resp.json())
                    except ValueError as exc:
                        raise ProviderError("PROVIDER_BAD_RESPONSE", "provider returned non-JSON body") from exc
                detail = resp.text[:200].replace(self.api_key, "[REDACTED]")
                if resp.status_code in (401, 403):
                    raise ProviderError("PROVIDER_AUTH_FAILED", f"HTTP {resp.status_code}: {detail}", "Check DEEPSEEK_API_KEY.")
                if resp.status_code == 402:
                    raise ProviderError("PROVIDER_INSUFFICIENT_BALANCE", f"HTTP 402: {detail}", "Top up the provider account.")
                if resp.status_code in (400, 404, 422):
                    raise ProviderError(
                        "PROVIDER_REQUEST_REJECTED",
                        f"HTTP {resp.status_code} for model '{body.get('model')}': {detail}",
                        "Verify the model ids in pricing.json are served by the provider.",
                    )
                last = ProviderError("PROVIDER_ERROR", f"HTTP {resp.status_code}: {detail}", "Transient; retry later.")
            if attempt < self.max_retries:
                time.sleep(2.0 * (attempt + 1))
        assert last is not None
        raise last

    def _chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int = 1024,
        json_mode: bool = False,
        role: str = "SEARCH",
        cycle: int | None = None,
        hold_id: str | None = None,
    ) -> tuple[str, LiveCallUsage, str]:
        """One metered call. With `hold_id` the caller already holds the worst case (A+B bundle); otherwise a hold is
        taken here, persisted to the hash chain before dispatch, and released after settlement."""
        if model not in self.pricing:
            raise ProviderError("PROVIDER_MODEL_UNPRICED", f"Unknown model '{model}' in pricing.json")
        cyc = self._cycle if cycle is None else cycle
        own_hold: str | None = None
        if hold_id is None:
            worst = self._worst_case_usd(self.pricing[model], messages, max_tokens)
            own_hold = self.budget.hold(worst, role=role, tier=model, cycle=cyc, label="single")
            if own_hold is None:
                raise self._budget_error(model, worst)
        try:
            return self._dispatch(model, messages, max_tokens, json_mode, role, cyc, hold_id or own_hold)
        finally:
            self.budget.release(own_hold, reason="call_closed")

    def _budget_error(self, model: str, worst: float) -> ProviderError:
        return ProviderError(
            "BUDGET_EXHAUSTED",
            f"BudgetGovernor cannot hold worst-case ${worst:.4f} for {model} "
            f"(spent ${self.budget.spent_usd:.4f} of ${self.budget.cap_usd:.2f}).",
            "Raise the run budget cap or reduce cycles; the hard cap is never bypassed.",
        )

    def _dispatch(
        self, model: str, messages: list[dict[str, str]], max_tokens: int, json_mode: bool, role: str, cyc: int, hold_id: str | None
    ) -> tuple[str, LiveCallUsage, str]:
        body: dict[str, Any] = {"model": model, "messages": messages, "max_tokens": max_tokens}
        if json_mode and model == self.roles["fast"]:
            body["response_format"] = {"type": "json_object"}
            body["temperature"] = 0.0
        data = self._post_with_retry(body)

        try:
            choice = data["choices"][0]
            message = choice["message"]
            # Only the model's final answer is ever used. `reasoning_content` is chain-of-thought and is NEVER substituted.
            content = str(message.get("content") or "")
            finish = str(choice.get("finish_reason") or "stop")
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("PROVIDER_BAD_RESPONSE", "response lacks choices[0].message") from exc
        usage_raw = data.get("usage") or {}
        prompt_tok = int(usage_raw.get("prompt_tokens", 0))
        cached_tok = int(
            usage_raw.get("prompt_cache_hit_tokens", 0)
            or (usage_raw.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        )
        comp_tok = int(usage_raw.get("completion_tokens", 0))
        if prompt_tok == 0 and comp_tok == 0:
            raise ProviderError("PROVIDER_NO_USAGE", "provider reported no token usage; refusing to settle $0")
        cost_usd = self.pricing[model].compute_usd(prompt_tok, cached_tok, comp_tok)
        self._cycle += 1
        # real spend is settled (with the finish reason) BEFORE a truncated answer is rejected
        self.budget.settle(
            cost_usd,
            role=role,
            tier=model,
            cycle=cyc,
            usage={"prompt_tokens": prompt_tok, "cached_tokens": cached_tok, "completion_tokens": comp_tok},
            hold_id=hold_id,
            finish_reason=finish,
        )
        if finish == "length":
            raise ProviderError(
                "PROVIDER_TRUNCATED",
                f"{model} stopped at the {max_tokens}-token completion limit (finish_reason=length); the partial output was "
                f"discarded and ${cost_usd:.5f} was settled.",
                "Retry with a larger completion budget or a narrower directive; truncated output is never used.",
            )
        return content, LiveCallUsage(
            model=model,
            prompt_tokens=prompt_tok,
            cached_tokens=cached_tok,
            completion_tokens=comp_tok,
            cost_usd=cost_usd,
        ), finish

    # ------------------------------------------------------------------ metered structured decoding
    def _call(
        self, model: str, messages: list[dict[str, str]], max_tokens: int, json_mode: bool, role: str,
        cycle: int | None = None, hold_id: str | None = None,
    ) -> tuple[str, CallUsage]:
        text, u, finish = self._chat(model, messages, max_tokens=max_tokens, json_mode=json_mode, role=role, cycle=cycle, hold_id=hold_id)
        return text, CallUsage(u.model, u.prompt_tokens, u.cached_tokens, u.completion_tokens, u.cost_usd, finish)

    def two_stage_json(
        self,
        *,
        system: str,
        user: str,
        stage_b_instruction: str,
        cycle: int,
        role: str = "SEARCH",
        use_reasoner: bool = True,
    ) -> TwoStageJsonResult:
        """Stage-A (reasoning prose) -> Stage-B (fast JSON projection), every call metered and settled."""
        model_a = self.roles["reasoning" if use_reasoner else "fast"]
        fast = self.roles["fast"]
        max_a = STAGE_A_MAX_TOKENS if use_reasoner else STAGE_A_CHAT_MAX_TOKENS
        msgs_a = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        # Atomic A+B(+one JSON repair) worst-case hold, persisted to the hash chain BEFORE the first outbound request:
        # Stage A can never be paid for while Stage B is unaffordable, and a crash mid-flight reconciles from the hold row.
        proj_est = [{"role": "system", "content": system}, {"role": "user", "content": f"{stage_b_instruction}\n\nAnalysis:\n" + "x" * 12000}]
        worst = (
            self._worst_case_usd(self.pricing[model_a], msgs_a, max_a)
            + 2 * self._worst_case_usd(self.pricing[fast], proj_est, STAGE_B_MAX_TOKENS)
        )
        bundle = self.budget.hold(worst, role=role, tier=f"{model_a}+{fast}", cycle=cycle + 1, label="two_stage")
        if bundle is None:
            raise self._budget_error(f"{model_a}+{fast}", worst)
        try:
            return self._two_stage_locked(system, stage_b_instruction, msgs_a, model_a, fast, max_a, role, cycle + 1, bundle)
        finally:
            self.budget.release(bundle, reason="two_stage_closed")

    def _two_stage_locked(
        self, system: str, stage_b_instruction: str, msgs_a: list[dict[str, str]], model_a: str, fast: str,
        max_a: int, role: str, cyc: int, bundle: str,
    ) -> TwoStageJsonResult:
        text_a, usage_a = self._call(model_a, msgs_a, max_tokens=max_a, json_mode=False, role=role, cycle=cyc, hold_id=bundle)
        if not text_a.strip():
            raise ProviderError("PROVIDER_EMPTY_OUTPUT", f"{model_a} returned empty Stage-A content", "Retry; the reasoning text is never substituted.")
        usages = [usage_a]
        proj_msgs = [
            {"role": "system", "content": system},
            {"role": "user", "content": f"{stage_b_instruction}\n\nAnalysis:\n{text_a[:12000]}"},
        ]
        text_b, usage_b = self._call(fast, proj_msgs, max_tokens=STAGE_B_MAX_TOKENS, json_mode=True, role=role, cycle=cyc, hold_id=bundle)
        usages.append(usage_b)
        try:
            parsed = _parse_json_strict_or_salvage(text_b)
        except (ValueError, json.JSONDecodeError) as exc:
            # one metered repair attempt - failure here is surfaced, never papered over
            retry_msgs = proj_msgs + [
                {"role": "assistant", "content": text_b[:4000]},
                {"role": "user", "content": f"That was not valid JSON ({exc}). Return ONLY the complete JSON object."},
            ]
            text_b2, usage_b2 = self._call(fast, retry_msgs, max_tokens=STAGE_B_MAX_TOKENS, json_mode=True, role=role, cycle=cyc, hold_id=bundle)
            usages.append(usage_b2)
            try:
                parsed = _parse_json_strict_or_salvage(text_b2)
            except (ValueError, json.JSONDecodeError) as exc2:
                raise ProviderError("PROVIDER_INVALID_JSON", f"Stage-B JSON unparseable after retry: {exc2}") from exc2
        return TwoStageJsonResult(stage_a_text=text_a, stage_b_json=parsed, usages=tuple(usages))

    def fast_json(
        self, *, system: str, user: str, cycle: int, role: str = "SEARCH", max_tokens: int = 1200
    ) -> tuple[dict[str, Any], CallUsage]:
        text, usage = self._call(
            self.roles["fast"],
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=max_tokens,
            json_mode=True,
            role=role,
        )
        try:
            return _parse_json_strict_or_salvage(text), usage
        except (ValueError, json.JSONDecodeError) as exc:
            raise ProviderError("PROVIDER_INVALID_JSON", f"fast JSON unparseable: {exc}") from exc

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
        stage_a_md, usage_a, _ = self._chat(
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
        stage_b_raw, usage_b, _ = self._chat(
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
