"""M1 regression: streaming transport + heartbeats + mid-stream cancel, dynamic Stage-A budget, single bounded
truncation retry, DeepSeek V4 pricing / model ids, and the repairable missing-dG0 refutation."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from biofax_agent.control.deepseek_provider import (
    STAGE_A_MAX_TOKENS_CEILING,
    STAGE_A_MIN_MAX_TOKENS,
    DeepSeekLiveProvider,
    load_deepseek_model_cfg,
    load_deepseek_pricing,
    load_deepseek_roles,
    plan_stage_a_max_tokens,
)
from biofax_agent.control.live_pipeline import render_history
from biofax_agent.control.llm_two_stage import (
    ProviderCancelled,
    ProviderError,
    build_block_a,
    build_stage_a_user,
)
from biofax_agent.governance.budget_governor import BudgetGovernor, open_holds
from biofax_agent.storage.state_db import StateDB


# ------------------------------------------------------------------------------------------------ pricing / ids
def test_pricing_json_carries_v4_peak_rates_roles_and_legacy_aliases() -> None:
    _, models = load_deepseek_pricing()
    pro, flash = models["deepseek-v4-pro"], models["deepseek-flash"]
    assert (pro.input_usd_per_mtok, pro.cached_input_usd_per_mtok, pro.output_usd_per_mtok) == (1.32, 0.044, 3.96)
    assert (flash.input_usd_per_mtok, flash.cached_input_usd_per_mtok, flash.output_usd_per_mtok) == (0.30, 0.006, 1.20)
    roles = load_deepseek_roles()
    assert roles == {"reasoning": "deepseek-v4-pro", "fast": "deepseek-flash"}  # aliases never claim a role
    cfg = load_deepseek_model_cfg()
    assert cfg["deepseek-chat"]["alias_of"] == "deepseek-flash" and cfg["deepseek-reasoner"]["alias_of"] == "deepseek-flash"
    assert "deepseek-chat" in models and "deepseek-reasoner" in models  # existing configs keep resolving


# ------------------------------------------------------------------------------------------------ dynamic budget
def test_dynamic_stage_a_max_tokens_is_bounded_by_budget_headroom() -> None:
    _, models = load_deepseek_pricing()
    pro = models["deepseek-v4-pro"]
    kw: dict[str, Any] = {"pricing_a": pro, "prompt_tokens_a": 8000, "stage_b_reserve_usd": 0.013, "ceiling": STAGE_A_MAX_TOKENS_CEILING}
    assert plan_stage_a_max_tokens(available_usd=0.656, **kw) == STAGE_A_MAX_TOKENS_CEILING  # $0.75 cap: generous ceiling, no 24K cliff
    tight = plan_stage_a_max_tokens(available_usd=0.219, **kw)  # $0.25 cap, first cycle
    assert tight is not None and STAGE_A_MIN_MAX_TOKENS <= tight < STAGE_A_MAX_TOKENS_CEILING + 1
    assert tight * pro.output_usd_per_mtok / 1e6 + 8000 * pro.input_usd_per_mtok / 1e6 + 0.013 <= 0.219  # the worst case really fits
    shrunk = plan_stage_a_max_tokens(available_usd=0.06, **kw)
    assert shrunk is not None and shrunk < tight
    assert plan_stage_a_max_tokens(available_usd=0.02, **kw) is None  # cannot hold even the floor -> BUDGET_EXHAUSTED upstream


# ------------------------------------------------------------------------------------------------ mocked transport
def _sse(chunks: list[dict[str, Any]]) -> bytes:
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


def _delta(content: str | None = None, reasoning: str | None = None, finish: str | None = None, usage: dict | None = None) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": {"content": content, "reasoning_content": reasoning}, "finish_reason": finish}], "usage": usage}


class _SlowStream(httpx.SyncByteStream):
    def __init__(self, pieces: list[bytes], delay: float, closed: threading.Event) -> None:
        self.pieces, self.delay, self.closed = pieces, delay, closed

    def __iter__(self):  # type: ignore[no-untyped-def]
        for p in self.pieces:
            if self.closed.is_set():
                return
            time.sleep(self.delay)
            yield p

    def close(self) -> None:
        self.closed.set()


def _provider(tmp_path: Path, handler: Any, cap: float = 0.75) -> tuple[DeepSeekLiveProvider, StateDB, BudgetGovernor]:
    db = StateDB(tmp_path / "state.db")
    gov = BudgetGovernor(db, cap_usd=cap)
    prov = DeepSeekLiveProvider(gov, api_key="test-key")
    prov._transport = httpx.MockTransport(handler)  # noqa: SLF001
    prov.max_retries = 0
    return prov, db, gov


def _ok_stream(model_text: str, usage: dict[str, Any] | None = None, reasoning: str = "think ") -> bytes:
    usage = usage or {"prompt_tokens": 900, "completion_tokens": 300, "prompt_cache_hit_tokens": 0}
    return _sse([_delta(reasoning=reasoning), _delta(content=model_text), _delta(finish="stop"), {"choices": [], "usage": usage}])


def test_stream_assembles_content_only_and_bodies_disable_thinking_for_stage_b(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        text = "analysis text" if body["model"] == "deepseek-v4-pro" else '{"pathway_name": "p", "reactions": []}'
        return httpx.Response(200, content=_ok_stream(text, reasoning="SECRET-CHAIN-OF-THOUGHT"))

    prov, _, gov = _provider(tmp_path, handler)
    res = prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert res.stage_a_text == "analysis text" and res.stage_b_json["pathway_name"] == "p"
    a, b = seen
    assert a["stream"] is True and a["stream_options"] == {"include_usage": True}
    assert a["model"] == "deepseek-v4-pro" and a["reasoning_effort"] == "medium" and "thinking" not in a
    assert a["max_tokens"] == STAGE_A_MAX_TOKENS_CEILING
    assert b["model"] == "deepseek-flash" and b["thinking"] == {"type": "disabled"} and b["response_format"] == {"type": "json_object"}
    assert "SECRET-CHAIN-OF-THOUGHT" not in json.dumps(b)  # reasoning_content is never projected or substituted
    assert gov.spent_usd > 0 and open_holds(gov.db) == {}


def test_progress_heartbeats_are_throttled_and_carry_no_cot_prose(tmp_path: Path) -> None:
    closed = threading.Event()
    pieces = [b"data: " + json.dumps(_delta(reasoning="SECRET reasoning words " * 3)).encode() + b"\n\n" for _ in range(6)]
    tail = _sse([_delta(content="final"), _delta(finish="stop"), {"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 200}}])

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if body["model"] == "deepseek-flash":
            return httpx.Response(200, content=_ok_stream('{"reactions": []}'))
        return httpx.Response(200, stream=_SlowStream([*pieces, tail], 0.18, closed))

    prov, _, _ = _provider(tmp_path, handler)
    prov.heartbeat_secs = 0.3
    beats: list[str] = []
    prov.bind_run_hooks(progress=beats.append)
    prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    stage_a = [b for b in beats if b.startswith("Stage A")]
    assert 2 <= len(stage_a) <= 6, beats  # periodic, not per-chunk
    assert all("s elapsed" in b for b in stage_a) and any("reasoning" in b and "tokens" in b for b in stage_a)
    assert not any("SECRET" in b for b in beats)  # chain-of-thought prose never reaches the Processing Log
    assert "Stage B projecting JSON" in beats


def test_cancel_mid_stream_aborts_promptly_settles_estimate_and_discards_partial(tmp_path: Path) -> None:
    closed = threading.Event()
    pieces = [b'data: ' + json.dumps(_delta(reasoning="x" * 400)).encode() + b"\n\n" for _ in range(200)]

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_SlowStream(pieces, 0.05, closed))

    prov, db, gov = _provider(tmp_path, handler)
    flag = threading.Event()
    prov.bind_run_hooks(progress=lambda m: None, cancel=flag.is_set)
    threading.Timer(0.4, flag.set).start()
    t0 = time.monotonic()
    with pytest.raises(ProviderCancelled):
        prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert time.monotonic() - t0 < 3.0  # 200 chunks x 50 ms would be 10 s: the call really was aborted mid-stream
    rows = [json.loads(r["payload_jcs"]) for r in db._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq")]  # noqa: SLF001
    settled = [r for r in rows if r.get("settled") and r.get("finish_reason")]
    assert settled and settled[0]["finish_reason"] == "client_cancelled" and settled[0]["amount_usd"] > 0
    assert open_holds(db) == {} and gov.spent_usd == pytest.approx(db.billing_total_usd())


def test_idle_read_timeout_abandons_a_stalled_stream(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no bytes", request=req)

    prov, _, _ = _provider(tmp_path, handler)
    with pytest.raises(ProviderError) as ei:
        prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert ei.value.code == "PROVIDER_STREAM_INTERRUPTED"
    assert open_holds(prov.budget.db) == {} and prov.budget.spent_usd == 0.0  # the provider never accepted the request: nothing billed


# ------------------------------------------------------------------------------------------------ truncation recovery
def _length_resp(completion: int = 20000) -> dict[str, Any]:
    return {"choices": [{"finish_reason": "length", "message": {"content": "PARTIAL-TRUNCATED", "reasoning_content": "PARTIAL-COT"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": completion}}


def _ok_resp(text: str) -> dict[str, Any]:
    return {"choices": [{"finish_reason": "stop", "message": {"content": text}}], "usage": {"prompt_tokens": 1000, "completion_tokens": 400}}


def _fake_post(prov: DeepSeekLiveProvider, queue: list[dict[str, Any]], bodies: list[dict[str, Any]]) -> None:
    def post(body: dict[str, Any]) -> dict[str, Any]:
        bodies.append(body)
        return queue.pop(0)

    prov._post_with_retry = post  # type: ignore[method-assign]  # noqa: SLF001


def test_truncation_gets_exactly_one_bounded_retry_and_never_leaks_partial_output(tmp_path: Path) -> None:
    prov, db, gov = _provider(tmp_path, lambda r: httpx.Response(500))
    bodies: list[dict[str, Any]] = []
    beats: list[str] = []
    prov.bind_run_hooks(progress=beats.append)
    _fake_post(prov, [_length_resp(), _ok_resp("good analysis"), _ok_resp('{"reactions": [], "pathway_name": "ok"}')], bodies)
    res = prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    a1, a2, b = bodies
    assert a1["model"] == a2["model"] == "deepseek-v4-pro" and b["model"] == "deepseek-flash"
    assert a1["reasoning_effort"] == "medium" and a2["reasoning_effort"] == "low"
    assert a2["max_tokens"] >= a1["max_tokens"]
    assert "efficiently" in json.dumps(a2["messages"]) and "efficiently" not in json.dumps(a1["messages"])
    # the first attempt carries the short efficiency framing (no first-principles re-derivation) but never the retry notice
    assert "[EFFICIENCY]" in json.dumps(a1["messages"]) and "[RETRY NOTICE]" not in json.dumps(a1["messages"])
    assert "[RETRY NOTICE]" in json.dumps(a2["messages"])
    assert "PARTIAL" not in json.dumps(b) and res.stage_a_text == "good analysis"  # truncated output / reasoning_content never reach Stage B
    assert any("retrying once" in m for m in beats)
    assert sum(1 for u in res.usages if u.model == "deepseek-v4-pro") == 2  # the discarded attempt's real spend is on the result
    rows = [json.loads(r["payload_jcs"]) for r in db._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq")]  # noqa: SLF001
    assert [r["finish_reason"] for r in rows if r.get("settled") and r.get("finish_reason")] == ["length", "stop", "stop"]
    assert gov.spent_usd == pytest.approx(db.billing_total_usd()) and open_holds(db) == {}


def test_second_truncation_fails_closed_without_stage_b(tmp_path: Path) -> None:
    prov, db, gov = _provider(tmp_path, lambda r: httpx.Response(500))
    bodies: list[dict[str, Any]] = []
    _fake_post(prov, [_length_resp(), _length_resp()], bodies)
    with pytest.raises(ProviderError) as ei:
        prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert ei.value.code == "PROVIDER_TRUNCATED"
    assert [b["model"] for b in bodies] == ["deepseek-v4-pro", "deepseek-v4-pro"]  # exactly one retry, never a Stage B
    assert gov.spent_usd > 0 and open_holds(db) == {}


def test_retry_that_the_budget_cannot_reserve_reports_truncation(tmp_path: Path) -> None:
    prov, db, _ = _provider(tmp_path, lambda r: httpx.Response(500), cap=0.30)
    bodies: list[dict[str, Any]] = []
    _fake_post(prov, [_length_resp(completion=58000)], bodies)  # settles ~$0.23 of the $0.2625 search budget
    with pytest.raises(ProviderError) as ei:
        prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert ei.value.code == "PROVIDER_TRUNCATED" and "could not be reserved" in ei.value.message
    assert len(bodies) == 1 and open_holds(db) == {}  # no second dispatch was attempted


def test_param_rejected_by_endpoint_is_dropped_once_and_remembered(tmp_path: Path) -> None:
    prov, _, _ = _provider(tmp_path, lambda r: httpx.Response(500))
    calls: list[dict[str, Any]] = []

    def post(body: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(body))
        if "reasoning_effort" in body:
            raise ProviderError("PROVIDER_REQUEST_REJECTED", "HTTP 400: reasoning_effort: unknown variant")
        return _ok_resp("fine") if body["model"] == "deepseek-v4-pro" else _ok_resp('{"reactions": []}')

    prov._post_with_retry = post  # type: ignore[method-assign]  # noqa: SLF001
    prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert "reasoning_effort" in calls[0] and "reasoning_effort" not in calls[1]
    prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=1)
    assert "reasoning_effort" not in calls[3]  # remembered: no repeated 400 round-trip


# ------------------------------------------------------------------------------------------------ prompts / repair
def test_prompts_require_numeric_dg0_and_missing_dg0_is_repairable_history() -> None:
    species = {"glc__D_c": {"formula": {"C": 6, "H": 12, "O": 6}, "charge": 0}}
    lock = {"aeration": "anaerobic_batch", "feedstock": "glc__D_c", "uptake_max": 10, "product": "etoh_c", "mu_min": 0.2,
            "prod_min": 1.0, "directive": "d"}
    block_a = build_block_a("ecoli_iML1515", species, lock)
    assert "MUST give dg0_prime_kj_mol" in block_a and "ONLY the ATP-maintenance reaction" in block_a
    assert "dg0_prime_kj_mol NUMBER for every reaction" in build_stage_a_user("b", "c", 0, 4)
    hist = render_history([{"cycle": 1, "stage": "Simulate", "network": "R1: a -> b", "repairable": True,
                            "reasons": ["Thermodynamics unavailable: missing dG0' ['R11']"], "diagnosis": []}])
    assert "NOT refuted" in hist and "change the chemistry" not in hist  # a missing declaration never forces a chemistry change
    chem = render_history([{"cycle": 1, "stage": "Verify", "network": "R1", "reasons": ["x"], "diagnosis": []}])
    assert "change the chemistry" in chem


# ------------------------------------------------------------------------------------------------ pipeline seam
def test_missing_dg0_refutation_does_not_ban_the_chemistry_so_the_repair_certifies(tmp_path: Path, native_runtime: None) -> None:
    import copy

    from tests.support_llm import MIXED_ACID_NETWORK
    from tests.test_live_run_pipeline import Harness

    missing = copy.deepcopy(MIXED_ACID_NETWORK)
    for r in missing["reactions"]:
        if r["id"] in ("PFL", "ALCD"):
            r["dg0_prime_kj_mol"] = None  # exactly the audited failure: dG0' absent for some flux-carrying reactions
    h = Harness(tmp_path, [missing, MIXED_ACID_NETWORK])
    pid = h.project()
    body = h.run(pid)
    st = h.wait(body["run_id"])
    assert st["result"]["verdict"] == "CERTIFIED_FEASIBLE", st
    all_run_ids = [body.get("paused_run_id"), body["run_id"]]
    logs = [d["message"] for rid in all_run_ids if rid for _, t, d in h.events(rid) if t == "step_log"]
    assert any("Thermodynamics unavailable" in m for m in logs)  # cycle 1 was refuted for the missing declaration ...
    assert not any("DUPLICATE_CANDIDATE" in m for m in logs)  # ... and the same chemistry was NOT banned on re-submission


def test_provider_cancel_mid_call_pauses_the_run_instead_of_failing_it(tmp_path: Path, native_runtime: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support_llm import MIXED_ACID_NETWORK, ScriptedProvider
    from tests.test_live_run_pipeline import Harness

    def boom(self: Any, **kw: Any) -> Any:
        raise ProviderCancelled("stop requested while deepseek-v4-pro was streaming; partial output discarded")

    monkeypatch.setattr(ScriptedProvider, "two_stage_json", boom)
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    pid = h.project()
    body = h.run(pid, approve=False)
    st = h.wait(body["run_id"])
    assert st["status"] == "RUN_PAUSED", st  # resumable checkpoint, never a failure
    evs = h.events(body["run_id"])
    assert evs[-1][1] == "run_paused" and not any(t == "run_failed" for _, t, _ in evs)
