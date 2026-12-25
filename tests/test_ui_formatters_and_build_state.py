"""The shared display formatter and the command-bar build indicator: both are pure browser modules, exercised here under Node."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

STATIC = Path(__file__).resolve().parent.parent / "biofax_agent" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
APP = (STATIC / "app.js").read_text(encoding="utf-8")
SIM = (STATIC / "simulator.js").read_text(encoding="utf-8")
CSS = (STATIC / "styles.css").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _node(module: str, body: str) -> Any:
    """Run `body` (which assigns `out`) with the module bound to `m`; returns `out` decoded from JSON."""
    script = f"const m = require({json.dumps(str(STATIC / module))}); let out; {body}; process.stdout.write(JSON.stringify(out));"
    res = subprocess.run([str(NODE), "-e", script], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _calls(expressions: list[str]) -> list[str]:
    return _node("formatters.js", f"out = [{', '.join('m.' + e for e in expressions)}]")


def _check(cases: dict[str, str]) -> None:
    got = dict(zip(cases, _calls(list(cases)), strict=True))
    assert got == cases


# ------------------------------------------------------------------------------------------------ decimals
@needs_node
def test_metric_tier_is_four_decimals_without_float_noise_or_negative_zero() -> None:
    _check({
        "formatMetric(0)": "0.0000",
        "formatMetric(-0)": "0.0000",
        "formatMetric(-1e-17)": "0.0000",
        "formatMetric(0.1 + 0.2)": "0.3000",
        "formatMetric(1.2000000000000002)": "1.2000",
        "formatMetric(10)": "10.0000",
        "formatMetric(-3.5)": "-3.5000",
        "formatMetric(0.001)": "0.0010",
        "formatMetric(0.0000125)": "1.25e-5",
        "formatMetric(3400000)": "3.40e+6",
        "formatMetric(99999.99999)": "1.00e+5",
        "formatMetric(0.1 + 0.2, {compact: true})": "0.3",
        "formatMetric(10, {compact: true})": "10",
        "formatMetric(0, {compact: true})": "0",
        "formatMetric(0.00005, {compact: true})": "5e-5",
    })


@needs_node
def test_missing_and_non_finite_values_never_render_nan_or_undefined() -> None:
    dash = "\u2014"
    _check({
        "formatMetric(null)": dash,
        "formatMetric(undefined)": dash,
        "formatMetric(NaN)": dash,
        "formatMetric('')": dash,
        "formatMetric('abc')": dash,
        "formatMetric(Infinity)": "\u221e",
        "formatMetric(-Infinity)": "-\u221e",
        "formatUsd(undefined)": dash,
        "formatUsd(NaN)": dash,
        "formatPercent(null)": dash,
        "formatDuration(undefined)": dash,
        "formatExact(null)": dash,
        "formatTick(NaN, 1)": dash,
    })


@needs_node
def test_error_exact_and_tick_tiers() -> None:
    _check({
        "formatError(0)": "0",
        "formatError(-0)": "0",
        "formatError(2.5e-13)": "2.50e-13",  # a tiny residual is evidence, never rounded to zero
        "formatExact(0.1 + 0.2)": "0.3",
        "formatExact(-0)": "0",
        "formatExact(0.000123456789)": "0.000123456789",
        "formatTick(0, 3.5)": "0",
        "formatTick(3.5, 3.5)": "3.5",
        "formatTick(14, 3.5)": "14",
        "formatTick(0.1 + 0.2, 0.1)": "0.3",
        "formatTick(0.99995, 0.00005)": "0.99995",
        "formatTick(0.0005, 0.0005)": "5e-4",
    })


@needs_node
def test_usd_percent_and_duration_precision_is_uniform() -> None:
    _check({
        "formatUsd(0)": "$0.0000",
        "formatUsd(-0)": "$0.0000",
        "formatUsd(0.1 + 0.2)": "$0.3000",
        "formatUsd(0.00423)": "$0.0042",
        "formatUsd(0.00001)": "<$0.0001",  # real spend never reads as free
        "formatUsd(2.5, {kind: 'cap'})": "$2.50",
        "formatUsd(0.75, {kind: 'cap'})": "$0.75",
        "formatUsd(0, {kind: 'cap'})": "$0.00",
        "formatUsd(0.005, {kind: 'cap'})": "$0.0050",
        "formatPercent(0.945)": "94.5%",
        "formatPercent(1)": "100.0%",
        "formatPercent(-0.000001)": "0.0%",
        "formatDuration(0.005)": "5 ms",
        "formatDuration(1.42)": "1.42 s",
        "formatDuration(135)": "02:15",
        "formatClock(3725)": "1:02:05",
    })


@needs_node
def test_server_log_text_and_json_views_are_tidied_without_touching_hashes() -> None:
    seal = "3788f8aad309bd0171b6a137c7d1ef83c96d11c6c651cb460de62caa410e6abf"
    out = _node("formatters.js", "out = [" + ", ".join([
        "m.formatText('Settled spend $0.001234 of hard cap $0.75; -0.00 drift 0.30000000000000004 kJ.')",
        "m.formatText('(cached), $0.00012; settled total $0.01234')",
        f"m.formatText('parity seal {seal} python 3.13.18 CHEBI:16236 range 1-0')",
        "m.formatJson({a: 0.1 + 0.2, b: -0, n: 3, s: '0.30000000000000004', m: 5.9540443984, e: 1.11285292093e-8}, 0)",
        "m.formatText('residual 0.00e+00 (max err 8.3e-09); SystemModelIR 1e07b0f999fb')",
    ]) + "]")
    assert out[0] == "Settled spend $0.0012 of hard cap $0.75; 0.00 drift 0.3 kJ."
    assert out[1] == "(cached), $0.0001; settled total $0.0123"
    assert out[2] == f"parity seal {seal} python 3.13.18 CHEBI:16236 range 1-0"
    assert json.loads(out[3]) == {"a": 0.3, "b": 0, "n": 3, "s": "0.30000000000000004", "m": 5.954, "e": 1.11e-8}  # strings are never rewritten
    assert out[4] == "residual 0 (max err 8.30e-9); SystemModelIR 1e07b0f999fb"


def test_ui_renders_numbers_only_through_the_shared_formatter() -> None:
    assert HTML.index('src="/formatters.js"') < HTML.index('src="/build_state.js"') < HTML.index('src="/app.js"') < HTML.index('src="/simulator.js"')
    assert "toExponential" not in APP + SIM
    for src in (APP, SIM):
        assert not re.search(r"\$\$\{[^}]*toFixed", src), "USD amounts go through formatUsd"
    assert "tabular-nums" in CSS.split("input, select, textarea, button, table, svg text")[1][:80]


# ------------------------------------------------------------------------------------------ build indicator
def _target(status: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, **extra}


PARITY = {"status_match": 40, "status_total": 40, "n_probe_points": 32}


def _ctx(**over: Any) -> dict[str, Any]:
    ctx: dict[str, Any] = {
        "projectId": "proj_a",
        "project": {"project_id": "proj_a", "status": "CERTIFIED_FEASIBLE"},
        "runActive": False,
        "info": {"ready": True, "targets": {"python": _target("READY", parity=PARITY), "rust": _target("NOT_BUILT"), "cpp20": _target("NOT_BUILT")}},
        "pending": False,
        "failure": None,
    }
    ctx.update(over)
    return ctx


def _derive(ctx: dict[str, Any]) -> dict[str, Any]:
    return _node("build_state.js", f"out = m.deriveBuildIndicator({json.dumps(ctx)})")


def _targets(**langs: dict[str, Any]) -> dict[str, Any]:
    base = {"python": _target("NOT_BUILT"), "rust": _target("NOT_BUILT"), "cpp20": _target("NOT_BUILT")}
    return {"ready": True, "targets": {**base, **langs}}


@needs_node
def test_build_indicator_unbuilt_building_built_lifecycle() -> None:
    v = _derive(_ctx())
    assert (v["state"], v["label"], v["target"]) == ("unbuilt", "Unbuilt", "rust")
    assert "click to build" in v["title"] and "Already built: Python (32/32 parity)" in v["title"]
    for status in ("COMPILING", "QUEUED"):
        v = _derive(_ctx(info=_targets(rust=_target(status))))
        assert (v["state"], v["target"]) == ("building", "rust")
    assert _derive(_ctx(pending=True))["state"] == "building"
    v = _derive(_ctx(info=_targets(rust=_target("READY", parity=PARITY), python=_target("READY", parity=PARITY))))
    assert v["state"] == "built" and "Rust (32/32 parity)" in v["title"] and "Python (32/32 parity)" in v["title"]
    # a build of another target is already in flight: never offer a second job
    v = _derive(_ctx(info=_targets(python=_target("COMPILING"))))
    assert (v["state"], v["target"]) == ("building", "python")


@needs_node
def test_build_indicator_falls_back_when_the_preferred_target_cannot_be_built() -> None:
    no_cargo = _target("UNSUPPORTED_TOOLCHAIN")
    assert _derive(_ctx(info=_targets(rust=no_cargo)))["target"] == "python"
    assert _derive(_ctx(info=_targets(rust=no_cargo, python=_target("READY"))))["state"] == "built"
    assert _derive(_ctx(info=_targets(rust=_target("UNSUPPORTED_ARCHETYPE"))))["target"] == "python"


@needs_node
@pytest.mark.parametrize("status", ["FAILED", "TIMEOUT", "INTERRUPTED"])
def test_build_indicator_offers_a_retry_after_a_failed_build(status: str) -> None:
    v = _derive(_ctx(info=_targets(rust=_target(status, detail="BUILD_INTERRUPTED"))))
    assert (v["state"], v["target"]) == ("failed", "rust") and "click to retry" in v["title"]


@needs_node
def test_build_indicator_remembers_a_failure_the_status_endpoint_does_not_keep() -> None:
    v = _derive(_ctx(failure={"lang": "rust", "message": "SIM_BUILD_FAILED: linker error"}))
    assert v["state"] == "failed" and "linker error" in v["title"]


@needs_node
@pytest.mark.parametrize(("over", "needle"), [
    ({"project": {"status": "DRAFT"}}, "after certified feasible run"),
    ({"project": {"status": "RUNNING"}}, "after this run finishes"),
    ({"runActive": True}, "after this run finishes"),
    ({"project": {"status": "RUN_PAUSED"}}, "after certified feasible run"),
    ({"project": {"status": "AWAITING_ASSUMPTIONS"}}, "after certified feasible run"),
    ({"project": {"status": "INCONCLUSIVE_UNVERIFIED"}}, "after certified feasible run"),
    ({"project": {"status": "DEFINITIVE_INFEASIBILITY_CERTIFIED"}}, "Infeasible proof"),
    ({"project": {"status": "CERTIFIED_FEASIBLE", "integrity": "TAMPERED"}}, "failed verification"),
    ({"info": {"ready": False, "code": "AUDIT_FAILED"}}, "failed verification"),
    ({"info": {"ready": False, "code": "NOT_CERTIFIED", "detail": "no completed verification run"}}, "no completed verification run"),
    ({"info": {"ready": True, "targets": {k: _target("UNSUPPORTED_ARCHETYPE", detail="MILP_THERMO_LOOPLESS") for k in ("python", "rust", "cpp20")}}}, "MILP_THERMO_LOOPLESS"),
])
def test_build_indicator_never_offers_a_doomed_compile(over: dict[str, Any], needle: str) -> None:
    v = _derive(_ctx(**over))
    assert v["state"] == "ineligible" and v["target"] is None
    assert needle in v["title"]


@needs_node
def test_build_indicator_hidden_without_a_project_and_neutral_while_loading() -> None:
    assert _derive(_ctx(projectId=None))["state"] == "hidden"
    assert _derive(_ctx(project=None))["state"] == "hidden"
    assert _derive(_ctx(info=None))["state"] == "checking"


def test_command_bar_has_the_indicator_and_no_not_compiled_block() -> None:
    bar = HTML.split('<div class="slash-bar">')[1].split('<pre id="slash-output"')[0]
    assert 'id="sim-build-indicator"' in bar and 'id="sim-build-label"' in bar
    for src in (HTML, APP, SIM, CSS):
        assert "NOT COMPILED YET" not in src
    assert "out.hidden = Boolean(res && res.unbuilt)" in APP
    for state in ("unbuilt", "building", "built", "failed"):
        assert f'.build-indicator[data-state="{state}"]' in CSS
