"""Milestone-1 regression tests: scope preflight, input validation, provider integrity, billing holds, injection safety."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from biofax_agent.control.deepseek_provider import DeepSeekLiveProvider
from biofax_agent.control.llm_two_stage import ProviderError
from biofax_agent.control.preflight_scope import has_modeling_intent
from biofax_agent.docs_writer.pathway_dossier import inline_code
from biofax_agent.governance.budget_governor import BudgetGovernor, open_holds, reconcile_orphaned_holds
from biofax_agent.service.validation import MAX_DIRECTIVE_CHARS, MAX_NAME_CHARS, validate_directive
from biofax_agent.storage.state_db import StateDB
from tests.support_llm import MIXED_ACID_NETWORK
from tests.test_live_run_pipeline import SPEC, Harness

NON_MODELING = [
    "Design a structural steel I-beam for a bridge",
    "Write me a poem about autumn",
    "Optimise my React bundle size",
    "Plan a wedding seating chart",
]
MODELING = [
    "Verify anaerobic glucose fermentation carbon and redox balance to ethanol",
    "high-yield ethanol",
    "Growth-coupled succinate production with pinned cofactors",
]


@pytest.mark.parametrize("directive", NON_MODELING)
def test_non_modeling_directive_is_refused_everywhere_with_zero_spend(tmp_path: Path, directive: str) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    r = h.client.post("/api/v1/projects", json={**SPEC, "directive": directive})
    assert r.status_code == 422 and r.json()["error"] == "REFUSED_UNSUITABLE"
    assert list(h.projects.glob("proj_*")) == []  # no workspace was created
    r = h.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": directive})
    assert r.status_code == 422 and r.json()["error"] == "REFUSED_UNSUITABLE"
    assert h.providers == []  # the provider factory was never invoked, so no LLM call was possible


@pytest.mark.parametrize("directive", MODELING)
def test_modeling_directives_pass_positive_scope_gate(directive: str) -> None:
    assert has_modeling_intent(directive)


def test_pipeline_refuses_non_modeling_directive_before_ledger_or_provider(tmp_path: Path) -> None:
    from biofax_agent.control.live_pipeline import LiveVerificationPipeline, RunLock
    from biofax_agent.data_packs.registry import get_default_loader
    from biofax_agent.schemas.errors import PreflightRefusalError

    built: list[Any] = []
    with StateDB(tmp_path / "state.db") as db:
        pipe = LiveVerificationPipeline(db=db, provider_factory=lambda g: built.append(g), loader=get_default_loader(), emit=lambda *a, **k: None)
        lock = RunLock("p", "ecoli_iML1515", "Design a structural steel I-beam", "glc__D_c", "etoh_c", 10.0, 0.2, 1.0, "anaerobic_batch", 2, 0.5, 1)
        with pytest.raises(PreflightRefusalError) as ei:
            pipe.run(lock)
        assert ei.value.code == "REFUSED_UNSUITABLE"
        assert built == []
        assert db.billing_total_usd() == 0.0
        assert db._conn.execute("SELECT COUNT(*) AS n FROM billing_chain").fetchone()["n"] == 0  # noqa: SLF001


@pytest.mark.parametrize(
    ("n", "ok"), [(0, False), (1, True), (MAX_DIRECTIVE_CHARS, True), (MAX_DIRECTIVE_CHARS + 1, False)]
)
def test_directive_length_boundaries_http_400_and_no_workspace(tmp_path: Path, n: int, ok: bool) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    directive = ("e" * n)[:n] if n < 8 else ("ethanol " * 1100)[:n]
    r = h.client.post("/api/v1/projects", json={**SPEC, "directive": directive})
    if ok:  # passes validation (a 1-char directive is then legitimately refused by the positive scope gate, never a 400)
        assert r.status_code in (200, 422), r.text
        assert r.status_code != 400
    else:
        assert r.status_code == 400
        assert list(h.projects.glob("proj_*")) == []


def test_directive_whitespace_name_and_control_char_rules(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        validate_directive("n", "   \n\t ")
    with pytest.raises(ValueError):
        validate_directive("n" * (MAX_NAME_CHARS + 1), "ethanol")
    with pytest.raises(ValueError):
        validate_directive("n", "ethanol\x00glucose")
    assert validate_directive("  a  ", "  ethanol\nfrom glucose  ") == ("a", "ethanol\nfrom glucose")
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    assert h.client.post("/api/v1/projects", json={**SPEC, "name": "x" * 500}).status_code == 400
    assert h.client.post("/api/v1/plan", json={"chassis_profile": "ecoli_iML1515", "directive": "  "}).status_code == 400


def test_impossible_yield_is_a_synchronous_422_not_200_then_run_failed(tmp_path: Path) -> None:
    h = Harness(tmp_path, [MIXED_ACID_NETWORK])
    early = h.client.post("/api/v1/projects", json={**SPEC, "prod_min": 500.0})  # 2 C x 500 > 6 C x 10 uptake (R-05: refused at creation)
    assert early.status_code == 422 and early.json()["error"] == "REFUSED_IMPOSSIBLE" and not list(h.projects.glob("proj_*"))
    pid = h.project()
    meta_p = h.pdir(pid) / "project_meta.json"  # a stored project that predates the creation gate must still be refused by /runs
    meta_p.write_text(json.dumps({**json.loads(meta_p.read_text(encoding="utf-8")), "prod_min": 500.0}), encoding="utf-8")
    r = h.client.post("/api/v1/runs", json={"project_id": pid, "budget_cap_usd": 0.5, "assumptions_approved": True})
    assert r.status_code == 422 and r.json()["error"] == "REFUSED_IMPOSSIBLE"
    assert h.providers == []
    assert not (h.pdir(pid) / "state.db").exists()


# ----------------------------------------------------------------------------------------------- provider
class _FakeResp:
    def __init__(self, finish: str, content: str = "partial", reasoning: str = "chain of thought") -> None:
        self.body = {
            "choices": [{"finish_reason": finish, "message": {"content": content, "reasoning_content": reasoning}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        }


def _provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, responses: list[_FakeResp], cap: float = 1.0) -> tuple[DeepSeekLiveProvider, StateDB, BudgetGovernor]:
    db = StateDB(tmp_path / "state.db")
    gov = BudgetGovernor(db, cap_usd=cap)
    prov = DeepSeekLiveProvider(gov, api_key="test-key")
    queue = list(responses)
    seen_holds: list[int] = []

    def fake_post(body: dict[str, Any]) -> dict[str, Any]:
        seen_holds.append(len(open_holds(db)))
        return queue.pop(0).body

    monkeypatch.setattr(prov, "_post_with_retry", fake_post)
    prov.seen_holds = seen_holds  # type: ignore[attr-defined]
    return prov, db, gov


def test_finish_reason_length_is_rejected_settled_and_never_uses_reasoning_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Stage A truncates, gets exactly ONE bounded retry, truncates again -> fail closed (see tests/test_provider_streaming.py)
    prov, db, gov = _provider(tmp_path, monkeypatch, [_FakeResp("length", content=""), _FakeResp("length", content="")])
    with pytest.raises(ProviderError) as ei:
        prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert ei.value.code == "PROVIDER_TRUNCATED"
    rows = [json.loads(r["payload_jcs"]) for r in db._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq")]  # noqa: SLF001
    settled = [r for r in rows if r.get("settled") and r.get("finish_reason")]
    assert len(settled) == 2 and all(r["finish_reason"] == "length" and r["amount_usd"] > 0 for r in settled)  # real spend of both is recorded
    assert gov.spent_usd == pytest.approx(db.billing_total_usd())
    assert open_holds(db) == {}  # hold closed even on failure


def test_reasoning_content_is_never_substituted_for_empty_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prov, _, _ = _provider(tmp_path, monkeypatch, [_FakeResp("stop", content="")])
    with pytest.raises(ProviderError) as ei:
        prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert ei.value.code == "PROVIDER_EMPTY_OUTPUT"


def test_two_stage_holds_a_plus_b_before_dispatch_and_records_cegis_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prov, db, _ = _provider(tmp_path, monkeypatch, [_FakeResp("stop", "analysis"), _FakeResp("stop", '{"a": 1}')])
    res = prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=2)
    assert res.stage_b_json == {"a": 1}
    assert prov.seen_holds == [1, 1]  # the single A+B hold was already persisted when each HTTP request left
    rows = [json.loads(r["payload_jcs"]) for r in db._conn.execute("SELECT payload_jcs FROM billing_chain ORDER BY seq")]  # noqa: SLF001
    assert [r["kind"] for r in rows if "kind" in r] == ["HOLD", "RELEASE"]
    assert {r["cycle"] for r in rows if r.get("settled")} == {3}  # real 1-based CEGIS cycle, not a call counter
    assert open_holds(db) == {}


def test_hold_refused_when_stage_a_plus_b_cannot_both_fit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prov, db, _ = _provider(tmp_path, monkeypatch, [_FakeResp("stop")], cap=0.04)
    with pytest.raises(ProviderError) as ei:
        prov.two_stage_json(system="s", user="u", stage_b_instruction="json", cycle=0)
    assert ei.value.code == "BUDGET_EXHAUSTED"
    assert prov.seen_holds == []  # nothing was dispatched, nothing was paid for
    assert db.billing_total_usd() == 0.0


def test_crash_mid_flight_reconciles_worst_case_hold_on_next_open(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    gov = BudgetGovernor(db, cap_usd=1.0)
    hid = gov.hold(0.20, role="SEARCH", tier="deepseek-reasoner", cycle=1)
    assert hid and gov.held_usd == pytest.approx(0.20) and db.billing_total_usd() == 0.0
    assert not gov.can_spend(0.7, role="SEARCH")  # open holds count against the cap
    db.close()  # simulated kill -9 before settle/release
    db2 = StateDB(tmp_path / "state.db")
    gov2 = BudgetGovernor(db2, cap_usd=1.0)
    assert gov2.spent_usd == pytest.approx(0.20)  # orphaned hold booked at worst case
    assert open_holds(db2) == {}
    assert reconcile_orphaned_holds(db2) == 0.0  # idempotent
    ok, _ = db2.verify_billing_chain()
    assert ok


# ------------------------------------------------------------------------------------------- injection
def test_dossier_directive_is_fenced_as_inert_code_span() -> None:
    evil = "<img src=x onerror=alert(1)>\n## Fake heading `tick` <script>x</script>"
    out = inline_code(evil)
    assert "\n" not in out and out.startswith("``") and out.endswith("``")
    assert "`tick`" in out  # backticks inside survive via a longer fence


def test_marked_output_sanitizer_allow_list_is_strict_and_keeps_katex_and_tables() -> None:
    """Structural lock on the DOM allow-list; the behavioural check (zero injected <img>, zero /x request) is the Playwright re-run."""
    app_js = (Path(__file__).resolve().parent.parent / "biofax_agent" / "static" / "app.js").read_text(encoding="utf-8")
    block = app_js[app_js.index("const SAFE_TAGS"): app_js.index("function renderMarkdownWithKatex")]
    tags = block.split("new Set([", 1)[1].split("]);", 1)[0]
    for banned in ('"img"', '"script"', '"iframe"', '"object"', '"embed"', '"style"', '"form"', '"input"', '"link"', '"base"', '"video"', '"audio"'):
        assert banned not in tags
    for needed in ('"table"', '"span"', '"math"', '"svg"', '"path"', '"code"'):
        assert needed in tags
    assert 'startsWith("on")' in block and "DOMParser" in block  # inert parse + event-handler attributes always stripped
    assert "sanitizeHtml(html)" in app_js[app_js.index("function renderMarkdownWithKatex"):]
