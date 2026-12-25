"""Live DeepSeek API provider with Stage-A Reasoning -> Stage-B Fast JSON projection and BudgetGovernor metering."""

from __future__ import annotations

import importlib.resources
import json
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from biofax_agent.control.llm_two_stage import CallUsage, ProviderCancelled, ProviderError, TwoStageJsonResult
from biofax_agent.governance.budget_governor import BudgetGovernor

# DeepSeek V4 thinking models count `reasoning_content + content` together against `max_tokens`. Stage A therefore gets a
# generous ceiling that is bounded DOWNWARD by what the BudgetGovernor can actually hold (see `plan_stage_a_max_tokens`), so a
# $0.75 run never hits an artificial cliff and a tight cap never fails reservation needlessly. A truncated call is still
# rejected (never used) and recovered by at most ONE bounded retry (see `two_stage_json`).
STAGE_A_MAX_TOKENS_CEILING = 48000
STAGE_A_RETRY_MAX_TOKENS_CEILING = 64000
STAGE_A_MIN_MAX_TOKENS = 8000
STAGE_A_REASONING_EFFORT = "medium"
STAGE_A_RETRY_REASONING_EFFORT = "low"
STAGE_A_CHAT_MAX_TOKENS = 4000  # Stage A on the non-thinking fast model (use_reasoner=False)
STAGE_B_MAX_TOKENS = 4000
HEARTBEAT_SECS = 6.0  # progress heartbeat cadence while a call streams
IDLE_READ_TIMEOUT_SECS = 75.0  # no bytes for this long on an open stream => the call is abandoned (never a silent 3-min read)
CONNECT_TIMEOUT_SECS = 20.0
CALL_WALL_TIMEOUT_SECS = 900.0
CONCISE_RETRY_NOTE = (
    "\n\n[RETRY NOTICE] Your previous attempt was cut off by the output limit while still reasoning and was discarded. "
    "Answer efficiently this time: this is a textbook pathway - do not re-derive stoichiometry or thermodynamics from first "
    "principles; write each reaction once, check its balance once, and move on to the final answer."
)

# First-attempt framing: routine textbook pathways must not burn tens of thousands of reasoning tokens re-deriving what the sealed packs
# and the INIT_LOCK already fix. It restricts nothing the verifier checks: every number still passes the frozen exact gates.
EFFICIENCY_NOTE = (
    "\n\n[EFFICIENCY] This is a textbook pathway. Do not re-derive stoichiometry or thermodynamics from first principles: write each "
    "reaction once, check its balance once, state any required free-energy value as a declared assumption, and move on to the final answer."
)

ProgressFn = Callable[[str], None]
CancelFn = Callable[[], bool]


class StreamAborted(Exception):
    """A streamed call ended without a usable completion. Carries what was generated so spend can be settled."""

    def __init__(self, reason: str, completion_chars: int, detail: str = "", billable: bool = True) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason, self.completion_chars, self.detail = reason, completion_chars, detail
        self.billable = billable  # False when the provider never accepted the request (nothing was generated or billed)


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


def estimate_prompt_tokens(messages: list[dict[str, str]]) -> float:
    """Conservative prompt estimate shared by every worst-case hold: 1 token per 3 characters, all uncached."""
    return sum(len(m["content"]) for m in messages) / 3.0


def plan_stage_a_max_tokens(
    *,
    available_usd: float,
    pricing_a: ModelPricing,
    prompt_tokens_a: float,
    stage_b_reserve_usd: float,
    ceiling: int,
    floor: int = STAGE_A_MIN_MAX_TOKENS,
) -> int | None:
    """Largest Stage-A `max_tokens` (<= ceiling) whose worst case, plus the Stage-B reserve, still fits `available_usd`.

    Returns None when even `floor` tokens cannot be held - the caller then reports BUDGET_EXHAUSTED instead of dispatching.
    """
    prompt_cost = prompt_tokens_a * pricing_a.input_usd_per_mtok / 1_000_000.0
    room = available_usd - prompt_cost - stage_b_reserve_usd
    if room <= 0 or pricing_a.output_usd_per_mtok <= 0:
        return None
    fit = int(room * 1_000_000.0 / pricing_a.output_usd_per_mtok)
    got = min(int(ceiling), fit)
    return got if got >= floor else None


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


PRICING_ENV_VAR = "BIOFAX_PRICING_FILE"


def default_pricing_path() -> Path:
    """Where pricing is read from when `--pricing` is not given: `$BIOFAX_PRICING_FILE`, else the copy shipped inside the package
    (`biofax_agent/pricing.json`, listed in package-data so a plain wheel install is ready without any flag)."""
    env = os.environ.get(PRICING_ENV_VAR)
    if env:
        return Path(env)
    return Path(str(importlib.resources.files("biofax_agent").joinpath("pricing.json")))


def _read_pricing(pricing_path: str | Path | None) -> dict[str, Any]:
    path = Path(pricing_path) if pricing_path else default_pricing_path()
    return dict(json.loads(path.read_text(encoding="utf-8")))


def load_deepseek_pricing(pricing_path: str | Path | None = None) -> tuple[str, dict[str, ModelPricing]]:
    raw = _read_pricing(pricing_path)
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


def load_deepseek_model_cfg(pricing_path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Raw per-model pricing.json entries (role, alias_of, capability flags)."""
    raw = _read_pricing(pricing_path)
    return {str(k): dict(v) for k, v in raw["providers"]["deepseek"]["models"].items()}


def load_deepseek_roles(pricing_path: str | Path | None = None) -> dict[str, str]:
    """Map pricing.json model `role` (fast | reasoning) -> model id. Fails closed on a missing role."""
    raw = _read_pricing(pricing_path)
    roles = {cfg["role"]: mid for mid, cfg in raw["providers"]["deepseek"]["models"].items() if "role" in cfg}
    for needed in ("fast", "reasoning"):
        if needed not in roles:
            raise ProviderError(
                "PRICING_INVALID", f"pricing.json defines no '{needed}' model for deepseek", "Add a model with that role."
            )
    return roles


class _LiveCall:
    """Shared, thread-safe view of one in-flight streamed call (read by the heartbeat thread)."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.reasoning_chars = 0
        self.content_chars = 0
        self.phase = "waiting"  # waiting -> reasoning -> drafting
        self.accepted = False  # an HTTP 200 stream was opened (the provider may bill the prompt from here on)
        self.cancelled = False
        self.response: httpx.Response | None = None

    @property
    def est_tokens(self) -> int:
        return int((self.reasoning_chars + self.content_chars) / 3.0)


class DeepSeekLiveProvider:
    """Metered DeepSeek OpenAI-compatible client enforcing BudgetGovernor caps.

    Every call streams (idle-read timeout, cooperative cancel, throttled progress heartbeats). Only the model's final
    `content` is ever used: `reasoning_content` is counted for telemetry only and is never substituted for an answer.
    """

    def __init__(
        self,
        budget: BudgetGovernor,
        api_key: str | None = None,
        pricing_path: str | Path | None = None,
        timeout_secs: float = IDLE_READ_TIMEOUT_SECS,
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
        self.model_cfg = load_deepseek_model_cfg(pricing_path)
        self.roles = load_deepseek_roles(pricing_path)
        for role, mid in self.roles.items():
            if mid not in self.pricing:
                raise ProviderError("PRICING_INVALID", f"role '{role}' names unpriced model '{mid}'")
        self.budget = budget
        self.timeout_secs = timeout_secs  # idle-read timeout of an open stream
        self.max_retries = max_retries
        self.heartbeat_secs = HEARTBEAT_SECS
        self._cycle = 0
        self._progress: ProgressFn | None = None
        self._cancel: CancelFn | None = None
        self._live: _LiveCall | None = None
        self._stage_label = "call"
        self._unsupported_params: set[tuple[str, str]] = set()  # (model, param) the endpoint rejected with 400
        self._transport: httpx.BaseTransport | None = None  # test seam (httpx.MockTransport)

    # ------------------------------------------------------------------ run hooks
    def bind_run_hooks(self, progress: ProgressFn | None = None, cancel: CancelFn | None = None) -> None:
        """Attach the run's progress sink (throttled SSE heartbeats) and cooperative cancel token."""
        self._progress, self._cancel = progress, cancel

    def _resolve(self, model: str) -> str:
        """Provider-side model id (legacy aliases in pricing.json resolve to their target)."""
        return str(self.model_cfg.get(model, {}).get("alias_of") or model)

    def _cfg_flag(self, model: str, flag: str) -> bool:
        cfg = self.model_cfg.get(self._resolve(model), {})
        return bool(cfg.get(flag, False))

    @staticmethod
    def _worst_case_usd(pricing: ModelPricing, messages: list[dict[str, str]], max_tokens: int) -> float:
        return (estimate_prompt_tokens(messages) * pricing.input_usd_per_mtok + max_tokens * pricing.output_usd_per_mtok) / 1_000_000.0

    # ------------------------------------------------------------------ transport
    def _error_for_status(self, status: int, text: str, model: Any) -> ProviderError | None:
        detail = text[:300].replace(self.api_key, "[REDACTED]")
        if status in (401, 403):
            return ProviderError("PROVIDER_AUTH_FAILED", f"HTTP {status}: {detail}", "Check DEEPSEEK_API_KEY.")
        if status == 402:
            return ProviderError("PROVIDER_INSUFFICIENT_BALANCE", f"HTTP 402: {detail}", "Top up the provider account.")
        if status in (400, 404, 422):
            return ProviderError(
                "PROVIDER_REQUEST_REJECTED",
                f"HTTP {status} for model '{model}': {detail}",
                "Verify the model ids in pricing.json are served by the provider.",
            )
        return None

    def _post_with_retry(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST one streamed chat completion and return the assembled non-streaming-shaped response dict.

        Transient transport errors BEFORE any token was produced are retried; once tokens flowed a break is surfaced as
        `StreamAborted` (the caller settles an estimate - an interrupted generation cannot be resumed).
        """
        last: ProviderError | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return self._stream_once(dict(body))
            except StreamAborted as exc:
                if exc.reason == "dropped" and exc.completion_chars == 0 and attempt < self.max_retries:
                    last = ProviderError("PROVIDER_UNREACHABLE", f"stream dropped before the first token: {exc.detail}", "Retry later.")
                else:
                    raise
            except _Transient as exc:
                last = ProviderError(exc.code, exc.message, "Transient; retry later.")
            if attempt < self.max_retries:
                time.sleep(2.0 * (attempt + 1))
        assert last is not None
        raise last

    @staticmethod
    def _abort(live: _LiveCall, reason: str, detail: str) -> StreamAborted:
        chars = live.reasoning_chars + live.content_chars
        return StreamAborted(reason, chars, detail, billable=live.accepted or chars > 0)

    def _stream_once(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json", "Accept": "text/event-stream"}
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
        live = self._live or _LiveCall()
        timeout = httpx.Timeout(connect=CONNECT_TIMEOUT_SECS, read=self.timeout_secs, write=30.0, pool=CONNECT_TIMEOUT_SECS)
        content: list[str] = []
        reasoning_chars = 0
        finish: str | None = None
        usage: dict[str, Any] | None = None
        try:
            with httpx.Client(timeout=timeout, transport=self._transport) as client, client.stream(
                "POST", f"{self.base_url}/chat/completions", headers=headers, json=body
            ) as resp:
                live.response = resp
                live.accepted = resp.status_code == 200
                if resp.status_code != 200:
                    resp.read()
                    err = self._error_for_status(resp.status_code, resp.text, body.get("model"))
                    if err is not None:
                        raise err
                    raise _Transient("PROVIDER_ERROR", f"HTTP {resp.status_code}: {resp.text[:200].replace(self.api_key, '[REDACTED]')}")
                wall0 = time.monotonic()
                for line in resp.iter_lines():
                    if live.cancelled or (self._cancel is not None and self._cancel()):
                        live.cancelled = True
                        raise self._abort(live, "cancelled", "stop requested mid-call")
                    if time.monotonic() - wall0 > CALL_WALL_TIMEOUT_SECS:
                        raise self._abort(live, "wall_timeout", f">{CALL_WALL_TIMEOUT_SECS:.0f}s")
                    if not line or line.startswith(":"):
                        continue  # SSE comment / keep-alive
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except ValueError:
                        continue
                    if chunk.get("usage"):
                        usage = dict(chunk["usage"])
                    for ch in chunk.get("choices") or []:
                        delta = ch.get("delta") or {}
                        r = delta.get("reasoning_content")
                        if r:
                            reasoning_chars += len(r)
                            live.reasoning_chars = reasoning_chars
                            if live.phase == "waiting":
                                live.phase = "reasoning"
                        c = delta.get("content")
                        if c:
                            content.append(c)
                            live.content_chars += len(c)
                            live.phase = "drafting"
                        if ch.get("finish_reason"):
                            finish = str(ch["finish_reason"])
        except (ProviderError, StreamAborted, _Transient):
            raise
        except httpx.TimeoutException as exc:
            if live.cancelled:
                raise self._abort(live, "cancelled", "stop requested mid-call") from exc
            raise self._abort(
                live, "idle_timeout" if (live.reasoning_chars + live.content_chars) else "dropped",
                f"no data for {self.timeout_secs:.0f}s ({type(exc).__name__})",
            ) from exc
        except httpx.HTTPError as exc:
            if live.cancelled:
                raise self._abort(live, "cancelled", "stop requested mid-call") from exc
            raise self._abort(live, "dropped", f"{type(exc).__name__} contacting {self.base_url}") from exc
        except Exception as exc:  # noqa: BLE001 - a socket closed by the cancel path surfaces as assorted stream errors
            if live.cancelled:
                raise self._abort(live, "cancelled", "stop requested mid-call") from exc
            raise
        finally:
            live.response = None
        if finish is None:
            raise self._abort(live, "dropped", "stream ended without a finish_reason")
        if usage is None:  # provider omitted the usage chunk: settle a conservative estimate rather than lose the spend
            usage = {"_estimated": True, "completion_tokens": int((reasoning_chars + sum(map(len, content))) / 3.0) + 1}
        return {
            "choices": [{"message": {"content": "".join(content)}, "finish_reason": finish}],
            "usage": usage,
        }

    # ------------------------------------------------------------------ heartbeat
    def _start_heartbeat(self, live: _LiveCall, label: str) -> tuple[threading.Event, threading.Thread | None]:
        stop = threading.Event()
        if self._progress is None and self._cancel is None:
            return stop, None

        def loop() -> None:
            last_emit = time.monotonic()
            while not stop.wait(0.5):
                if self._cancel is not None and not live.cancelled and self._cancel():
                    live.cancelled = True
                    resp = live.response
                    if resp is not None:
                        try:  # abort the socket so a call blocked in a read returns promptly
                            resp.close()
                        except Exception:  # noqa: BLE001
                            pass
                now = time.monotonic()
                if self._progress is not None and now - last_emit >= self.heartbeat_secs:
                    last_emit = now
                    elapsed = int(now - live.t0)
                    phase = {"waiting": "waiting for the model", "reasoning": "reasoning", "drafting": "drafting"}[live.phase]
                    toks = f", ~{live.est_tokens:,} tokens" if live.est_tokens else ""
                    try:
                        self._progress(f"{label} {phase} ({elapsed}s elapsed{toks})")
                    except Exception:  # noqa: BLE001 - telemetry must never break a paid call
                        pass

        t = threading.Thread(target=loop, name="biofax-heartbeat", daemon=True)
        t.start()
        return stop, t

    # ------------------------------------------------------------------ one metered call
    def _chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int = 1024,
        json_mode: bool = False,
        role: str = "SEARCH",
        cycle: int | None = None,
        hold_id: str | None = None,
        stage: str | None = None,
        reasoning_effort: str | None = None,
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
            return self._dispatch(model, messages, max_tokens, json_mode, role, cyc, hold_id or own_hold, stage, reasoning_effort)
        finally:
            self.budget.release(own_hold, reason="call_closed")

    def _budget_error(self, model: str, worst: float) -> ProviderError:
        return ProviderError(
            "BUDGET_EXHAUSTED",
            f"BudgetGovernor cannot hold worst-case ${worst:.4f} for {model} "
            f"(spent ${self.budget.spent_usd:.4f} of ${self.budget.cap_usd:.2f}).",
            "Raise the run budget cap or reduce cycles; the hard cap is never bypassed.",
        )

    def _build_body(
        self, model: str, messages: list[dict[str, str]], max_tokens: int, json_mode: bool, reasoning_effort: str | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self._resolve(model), "messages": messages, "max_tokens": max_tokens}
        thinking_model = model == self.roles["reasoning"]
        if json_mode and model == self.roles["fast"]:
            body["response_format"] = {"type": "json_object"}
            body["temperature"] = 0.0
        if self._cfg_flag(model, "supports_thinking_control") and (model, "thinking") not in self._unsupported_params:
            if not thinking_model:  # fast JSON projection / planning never burns chain-of-thought tokens
                body["thinking"] = {"type": "disabled"}
        if (
            thinking_model
            and reasoning_effort
            and self._cfg_flag(model, "supports_reasoning_effort")
            and (model, "reasoning_effort") not in self._unsupported_params
        ):
            body["reasoning_effort"] = reasoning_effort
        return body

    def _dispatch(
        self, model: str, messages: list[dict[str, str]], max_tokens: int, json_mode: bool, role: str, cyc: int,
        hold_id: str | None, stage: str | None = None, reasoning_effort: str | None = None,
    ) -> tuple[str, LiveCallUsage, str]:
        body = self._build_body(model, messages, max_tokens, json_mode, reasoning_effort)
        live = _LiveCall()
        self._live = live
        hb_stop, hb_thread = self._start_heartbeat(live, stage or "call")
        aborted: StreamAborted | None = None
        data: dict[str, Any] = {}
        try:
            try:
                data = self._post_with_retry(body)
            except ProviderError as exc:
                # graceful degrade: an endpoint that 400s on an optional tuning knob is retried once without it
                dropped = self._drop_rejected_param(model, body, exc)
                if not dropped:
                    raise
                data = self._post_with_retry(body)
            except StreamAborted as exc:
                aborted = exc
        finally:
            hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=2.0)
            self._live = None
        if aborted is not None:
            if aborted.billable:
                self._settle_aborted(model, messages, role, cyc, hold_id, aborted)
            if aborted.reason == "cancelled":
                raise ProviderCancelled(f"stop requested while {model} was streaming; partial output discarded")
            raise ProviderError(
                "PROVIDER_STREAM_INTERRUPTED",
                f"{model} stream ended early ({aborted.reason}: {aborted.detail}); the partial output was discarded.",
                "Retry; truncated or interrupted output is never used.",
            )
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
        if usage_raw.get("_estimated"):
            prompt_tok = int(estimate_prompt_tokens(messages)) + 1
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
            err = ProviderError(
                "PROVIDER_TRUNCATED",
                f"{model} stopped at the {max_tokens}-token completion limit (finish_reason=length); the partial output was "
                f"discarded and ${cost_usd:.5f} was settled.",
                "Retry with a larger completion budget or a narrower directive; truncated output is never used.",
            )
            err.usage = CallUsage(model, prompt_tok, cached_tok, comp_tok, cost_usd, "length")  # type: ignore[attr-defined]
            raise err
        return content, LiveCallUsage(
            model=model,
            prompt_tokens=prompt_tok,
            cached_tokens=cached_tok,
            completion_tokens=comp_tok,
            cost_usd=cost_usd,
        ), finish

    def _drop_rejected_param(self, model: str, body: dict[str, Any], exc: ProviderError) -> bool:
        if exc.code != "PROVIDER_REQUEST_REJECTED":
            return False
        for param in ("reasoning_effort", "thinking"):
            if param in body and param in exc.message:
                body.pop(param, None)
                self._unsupported_params.add((model, param))
                return True
        return False

    def _settle_aborted(self, model: str, messages: list[dict[str, str]], role: str, cyc: int, hold_id: str | None, ab: StreamAborted) -> None:
        """An aborted generation is billed by the provider for what it produced: settle a conservative estimate."""
        pr = self.pricing[model]
        prompt_tok = int(estimate_prompt_tokens(messages)) + 1
        comp_tok = int(ab.completion_chars / 3.0)
        cost = pr.compute_usd(prompt_tok, 0, comp_tok)
        self._cycle += 1
        self.budget.settle(
            cost, role=role, tier=model, cycle=cyc,
            usage={"prompt_tokens": prompt_tok, "cached_tokens": 0, "completion_tokens": comp_tok, "estimated": True},
            hold_id=hold_id, finish_reason=f"client_{ab.reason}",
        )

    # ------------------------------------------------------------------ metered structured decoding
    def _call(
        self, model: str, messages: list[dict[str, str]], max_tokens: int, json_mode: bool, role: str,
        cycle: int | None = None, hold_id: str | None = None, stage: str | None = None, reasoning_effort: str | None = None,
    ) -> tuple[str, CallUsage]:
        text, u, finish = self._chat(
            model, messages, max_tokens=max_tokens, json_mode=json_mode, role=role, cycle=cycle, hold_id=hold_id,
            stage=stage, reasoning_effort=reasoning_effort,
        )
        return text, CallUsage(u.model, u.prompt_tokens, u.cached_tokens, u.completion_tokens, u.cost_usd, finish)

    def _emit(self, message: str) -> None:
        if self._progress is not None:
            try:
                self._progress(message)
            except Exception:  # noqa: BLE001
                pass

    def _stage_b_reserve(self, fast: str, system: str, stage_b_instruction: str) -> float:
        proj_est = [{"role": "system", "content": system}, {"role": "user", "content": f"{stage_b_instruction}\n\nAnalysis:\n" + "x" * 12000}]
        return 2 * self._worst_case_usd(self.pricing[fast], proj_est, STAGE_B_MAX_TOKENS)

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
        """Stage-A (reasoning prose) -> Stage-B (fast JSON projection), every call metered and settled.

        Stage A runs with a dynamically budget-bounded `max_tokens`. If it still ends with finish_reason=length the partial
        output is discarded (never used, `reasoning_content` never substituted), its real spend stays settled, and ONE
        bounded retry with tighter concise-output framing and lower reasoning effort is attempted before PROVIDER_TRUNCATED.
        """
        model_a = self.roles["reasoning" if use_reasoner else "fast"]
        fast = self.roles["fast"]
        b_reserve = self._stage_b_reserve(fast, system, stage_b_instruction)
        attempts: list[tuple[int, str | None, str]] = (
            [
                (STAGE_A_MAX_TOKENS_CEILING, STAGE_A_REASONING_EFFORT, EFFICIENCY_NOTE),
                (STAGE_A_RETRY_MAX_TOKENS_CEILING, STAGE_A_RETRY_REASONING_EFFORT, CONCISE_RETRY_NOTE),
            ]
            if use_reasoner
            else [(STAGE_A_CHAT_MAX_TOKENS, None, "")]
        )
        spent_usages: list[CallUsage] = []
        last_trunc: ProviderError | None = None
        for n, (ceiling, effort, note) in enumerate(attempts):
            msgs_a = [{"role": "system", "content": system}, {"role": "user", "content": user + note}]
            prompt_a = estimate_prompt_tokens(msgs_a)
            if use_reasoner:
                avail = (self.budget.search_cap_usd if role != "CERTIFY" else self.budget.cap_usd) - self.budget.spent_usd - self.budget.held_usd
                max_a = plan_stage_a_max_tokens(
                    available_usd=avail, pricing_a=self.pricing[model_a], prompt_tokens_a=prompt_a,
                    stage_b_reserve_usd=b_reserve, ceiling=ceiling,
                )
            else:
                max_a = ceiling
            if max_a is None:
                if last_trunc is not None:  # the retry could not be reserved: report the real cause, never dispatch
                    raise ProviderError(
                        "PROVIDER_TRUNCATED",
                        f"{last_trunc.message} A bounded retry could not be reserved within the remaining run budget "
                        f"(spent ${self.budget.spent_usd:.4f} of ${self.budget.cap_usd:.2f}).",
                        "Raise the run budget cap or narrow the directive; truncated output is never used.",
                    ) from last_trunc
                worst = self._worst_case_usd(self.pricing[model_a], msgs_a, STAGE_A_MIN_MAX_TOKENS) + b_reserve
                raise self._budget_error(f"{model_a}+{fast}", worst)
            # Atomic A+B(+one JSON repair) worst-case hold, persisted to the hash chain BEFORE the first outbound request:
            # Stage A can never be paid for while Stage B is unaffordable, and a crash mid-flight reconciles from the hold row.
            worst = self._worst_case_usd(self.pricing[model_a], msgs_a, max_a) + b_reserve
            bundle = self.budget.hold(worst, role=role, tier=f"{model_a}+{fast}", cycle=cycle + 1, label="two_stage")
            if bundle is None:
                if last_trunc is not None:
                    raise ProviderError("PROVIDER_TRUNCATED", f"{last_trunc.message} A bounded retry could not be reserved.", last_trunc.hint) from last_trunc
                raise self._budget_error(f"{model_a}+{fast}", worst)
            if n > 0:
                self._emit("Stage A hit the completion limit; partial output discarded - retrying once with concise framing")
            try:
                return self._two_stage_locked(
                    system, stage_b_instruction, msgs_a, model_a, fast, max_a, role, cycle + 1, bundle, effort, tuple(spent_usages)
                )
            except _TruncatedStageA as tr:
                spent_usages.append(tr.usage)
                last_trunc = tr.error
            finally:
                self.budget.release(bundle, reason="two_stage_closed")
        assert last_trunc is not None
        raise last_trunc

    def _two_stage_locked(
        self, system: str, stage_b_instruction: str, msgs_a: list[dict[str, str]], model_a: str, fast: str,
        max_a: int, role: str, cyc: int, bundle: str, effort: str | None, prior: tuple[CallUsage, ...] = (),
    ) -> TwoStageJsonResult:
        try:
            text_a, usage_a = self._call(
                model_a, msgs_a, max_tokens=max_a, json_mode=False, role=role, cycle=cyc, hold_id=bundle,
                stage="Stage A", reasoning_effort=effort,
            )
        except ProviderError as exc:
            if exc.code == "PROVIDER_TRUNCATED":
                raise _TruncatedStageA(exc, exc.usage) from exc  # type: ignore[attr-defined]
            raise
        if not text_a.strip():
            raise ProviderError("PROVIDER_EMPTY_OUTPUT", f"{model_a} returned empty Stage-A content", "Retry; the reasoning text is never substituted.")
        usages = [*prior, usage_a]
        self._emit("Stage B projecting JSON")
        proj_msgs = [
            {"role": "system", "content": system},
            {"role": "user", "content": f"{stage_b_instruction}\n\nAnalysis:\n{text_a[:12000]}"},
        ]
        text_b, usage_b = self._call(
            fast, proj_msgs, max_tokens=STAGE_B_MAX_TOKENS, json_mode=True, role=role, cycle=cyc, hold_id=bundle, stage="Stage B"
        )
        usages.append(usage_b)
        try:
            parsed = _parse_json_strict_or_salvage(text_b)
        except (ValueError, json.JSONDecodeError) as exc:
            # one metered repair attempt - failure here is surfaced, never papered over
            retry_msgs = proj_msgs + [
                {"role": "assistant", "content": text_b[:4000]},
                {"role": "user", "content": f"That was not valid JSON ({exc}). Return ONLY the complete JSON object."},
            ]
            text_b2, usage_b2 = self._call(
                fast, retry_msgs, max_tokens=STAGE_B_MAX_TOKENS, json_mode=True, role=role, cycle=cyc, hold_id=bundle, stage="Stage B repair"
            )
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
        stage_a_model = self.roles["reasoning" if use_reasoner else "fast"]
        stage_a_md, usage_a, _ = self._chat(
            model=stage_a_model,
            messages=[
                {"role": "system", "content": block_a_system},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=12000 if use_reasoner else 1024,
            json_mode=False,
            role=role,
            reasoning_effort=STAGE_A_REASONING_EFFORT if use_reasoner else None,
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
            model=self.roles["fast"],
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


class _Transient(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class _TruncatedStageA(Exception):
    """Internal: Stage A ended with finish_reason=length (partial output already discarded and spend settled)."""

    def __init__(self, error: ProviderError, usage: CallUsage) -> None:
        super().__init__(str(error))
        self.error, self.usage = error, usage
