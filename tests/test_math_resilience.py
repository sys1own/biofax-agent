"""Stratified math-resilience layer (Track A): registry, Q^7 typing, total-function evaluators in Python / Rust / C++20,
verify-by-inversion, the isolated Arb ball oracle, witness routing and clean-room standalone archives.

M1 registry / Q^7 / seal tags      M2 zero-crash matrix (py vs rust)   M3 32-point cross-language parity
M4 Lambert W0 verify-by-inversion  M5 Arb ladder 64->256->1024         M6 fail-closed Arb (no flint / timeout)
M7 UnsupportedMathWitness routing  M8 clean-room sim_{python,cpp20,rust}.zip builds + `math_eval`
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import math
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from biofax_agent.composition import hybrid_wiring as hw
from biofax_agent.control.preflight_scope import preflight_check_math_ast
from biofax_agent.governance.feedback_transducer import transduce_certificate_to_rss
from biofax_agent.governance.refutation_ledger import RefutationLedger
from biofax_agent.hypo_verify.ir.unit_algebra import UNIT_REGISTRY
from biofax_agent.sandbox.arb_worker import ARB_LIMITS, arb_certify, run_ladder
from biofax_agent.sandbox.limits import ResourceLimits
from biofax_agent.schemas.errors import HybridUnitMismatchError
from biofax_agent.schemas.math_ops import (
    BRANCH_POINT_F64,
    LAMBERT_W0_INVERSION_SPEC,
    MATH_OP_REGISTRY,
    NEW_PRIMITIVES,
    ArbEvalRequest,
    AstEvalError,
    MathDomainError,
    MathErrorCode,
    MathEscalationInconclusive,
    UnitRule,
    UnsupportedMathWitness,
    check_ast_supported,
)
from biofax_agent.sim import portable_math as pm
from biofax_agent.sim.native_runtime import locate_runtime_binary
from biofax_agent.storage.sealing import SealTag
from biofax_agent.storage.state_db import StateDB

REPO = Path(__file__).resolve().parent.parent
HAVE_CARGO = shutil.which("cargo") is not None
HAVE_CXX = shutil.which("g++") is not None or shutil.which("clang++") is not None
CODES = {c.value for c in MathErrorCode}


def C(v: float, unit: str = "dimensionless") -> dict[str, Any]:
    return {"op": "const", "value": v, "unit": unit}


def node(op: str, *vals: float) -> dict[str, Any]:
    return {"op": op, "args": [{"op": "const", "value": v} for v in vals]}


def splitmix64(seed: int):
    state = seed & 0xFFFFFFFFFFFFFFFF
    while True:
        state = (state + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        yield (z ^ (z >> 31)) / 2.0**64


def rel_err(a: float, b: float) -> float:
    return 0.0 if a == b else abs(a - b) / max(abs(b), 1e-300)


def rust_math_batch(asts: list[dict[str, Any]], envs: list[dict[str, float]] | None = None) -> list[dict[str, Any]]:
    binary = locate_runtime_binary()
    reqs = [{"ast": a, "env": (envs[i] if envs else {})} for i, a in enumerate(asts)]
    res = subprocess.run([str(binary), "--math-batch"], input=json.dumps({"requests": reqs}).encode(), capture_output=True, timeout=120)
    assert res.returncode == 0, res.stderr.decode()
    return json.loads(res.stdout)["results"]


def py_eval(ast: dict[str, Any], env: dict[str, float] | None = None) -> dict[str, Any]:
    return pm.math_eval_request({"ast": ast, "env": env or {}})


# ---------------------------------------------------------------------------------------------------- M1
def test_m1_registry_is_single_source_for_arity_units_and_seal_tags() -> None:
    assert len(MATH_OP_REGISTRY) == 25
    assert set(NEW_PRIMITIVES) == {"expm1", "log1p", "hypot", "logsumexp", "acosh", "atanh", "erf", "erfc", "thiele_eta", "lambert_w0"}
    assert sum(1 for s in MATH_OP_REGISTRY.values() if not s.new) == 15
    # the portable (stdlib-only) evaluator and the hybrid wiring are driven by the very same table
    assert {k: (v.arity_min, v.arity_max) for k, v in MATH_OP_REGISTRY.items()} == pm.OP_ARITY
    assert hw.AST_OPS == tuple(MATH_OP_REGISTRY)
    # collision-free BLAKE3 domain tags
    values = [t.value for t in SealTag]
    assert len(values) == len(set(values))
    assert SealTag.ARB_BALL_RECEIPT == 0x25 and SealTag.UNSUPPORTED_MATH_WITNESS == 0x26
    assert not {0x25, 0x26} & {t.value for t in SealTag if t.name not in ("ARB_BALL_RECEIPT", "UNSUPPORTED_MATH_WITNESS")}
    assert LAMBERT_W0_INVERSION_SPEC.abs_tol == 1e-13 and LAMBERT_W0_INVERSION_SPEC.rel_tol == 1e-12


def test_m1_q7_typing_of_every_operator_rule() -> None:
    one = hw.unit_dim("dimensionless")
    dims = {"x": hw.unit_dim("dimensionless"), "L": hw.unit_dim("m"), "L2": hw.unit_dim("m"), "T": hw.unit_dim("s")}
    for name, spec in MATH_OP_REGISTRY.items():
        if spec.unit_rule != UnitRule.DIMENSIONLESS_INPUTS:
            continue
        args = [hw.V("x")] * spec.arity_min
        assert hw.ast_dim({"op": name, "args": args}, dims) == one, name
        bad = [hw.V("L")] * spec.arity_min
        with pytest.raises(HybridUnitMismatchError) as ei:  # E_HYBRID_UNIT_MISMATCH
            hw.ast_dim({"op": name, "args": bad}, dims)
        assert "dimensionless" in str(ei.value), name
    assert hw.ast_dim({"op": "hypot", "args": [hw.V("L"), hw.V("L2")]}, dims) == hw.unit_dim("m")
    with pytest.raises(HybridUnitMismatchError):
        hw.ast_dim({"op": "hypot", "args": [hw.V("L"), hw.V("T")]}, dims)  # sqrt(x^2 + y^2) needs homogeneous inputs
    # the existing rules are preserved: pow / sqrt / mul / div stay exact in Q^7
    assert hw.ast_dim(hw.pw(hw.V("L"), 3.0), dims).exps[1] == 3
    assert hw.ast_dim({"op": "sqrt", "args": [hw.pw(hw.V("L"), 2.0)]}, dims) == hw.unit_dim("m")
    assert hw.ast_dim(hw.div(hw.V("L"), hw.V("T")), dims) == hw.unit_dim("m") / hw.unit_dim("s")
    # dimensionless base with a dimensionless exponent *expression* keeps the result dimensionless
    assert hw.ast_dim({"op": "pow", "args": [hw.V("x"), hw.exp_(hw.V("x"))]}, dims) == one
    with pytest.raises(HybridUnitMismatchError):
        hw.ast_dim({"op": "pow", "args": [hw.V("L"), hw.V("x")]}, dims)  # dimensional base needs a constant exponent
    assert UNIT_REGISTRY  # the frozen core's registry is consumed read-only


def test_m1_structural_validation_uses_the_registry() -> None:
    hw.ast_validate(node("logsumexp", 1.0, 2.0, 3.0))
    for bad in (node("erf"), node("hypot", 1.0), {"op": "gamma", "args": [C(1.0)]}, {"op": "lambert_w0", "args": [C(1.0), C(2.0)]}):
        with pytest.raises(AstEvalError):
            hw.ast_validate(bad)
    assert check_ast_supported(node("lambert_w0", 1.0)) is None
    w = check_ast_supported({"op": "add", "args": [C(1.0), {"op": "bessel_j0", "args": [C(1.0)]}]})
    assert w is not None and w.reason_code == "UNKNOWN_OPERATOR" and w.expression_path == "$.add[1]" and len(w.seal()) == 64


def test_m1_hybrid_contract_still_verifies_and_solves_with_the_hardened_evaluator() -> None:
    from biofax_agent.schemas.hybrid import HybridDomain

    for d in HybridDomain:
        c = hw.build_hybrid_contract(d)
        assert c.contract_seal and len(c.contract_seal) == 64
    with pytest.raises(MathDomainError) as ei:
        hw.eval_ast_safe(hw.div(C(1.0), C(0.0)), {})
    assert ei.value.code == MathErrorCode.DIVISION_BY_ZERO and isinstance(ei.value, AstEvalError)


# ---------------------------------------------------------------------------------------------------- M2
GRID = [0.0, -0.0, 1.0, -1.0, 0.5, -0.5, 2.0, 3.0, 0.1, 1e-5, 1e-320, -1e-320, 1e-300, 20.0, 21.0, 100.0, 709.0, 709.78, 710.0, 745.0, -745.0,
        1e300, -1e300, 1.7976931348623157e308, -1.7976931348623157e308, BRANCH_POINT_F64, -0.3678, -0.3, 1e8]
PAIRS = [(a, b) for a in (0.0, 1.0, -1.0, 2.0, -8.0, 0.5, 1e300, -1e300, 1e-300, 709.0) for b in (0.0, 1.0, -1.0, 0.5, 2.0, 3.0, -2.0, 1e300, 1e-300, 710.0)]


def matrix_asts() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name, spec in MATH_OP_REGISTRY.items():
        if name in ("const", "var"):
            continue
        if spec.arity_min == 1:
            out += [node(name, x) for x in GRID]
        else:
            out += [node(name, a, b) for a, b in PAIRS]
            if spec.arity_max > 2:
                out += [node(name, a, b, c) for a, b, c in [(1.0, 2.0, 3.0), (709.0, 710.0, 1.0), (1e300, 1e300, -1e300), (-1.0, -2.0, -3.0), (0.0, 0.0, 0.0)]]
    out += [{"op": "bessel_j0", "args": [C(1.0)]}, {"op": "exp"}, {"op": "exp", "args": []}, {"op": "add", "args": [C(1.0)]}, {"op": "var", "name": "nope"}, {"op": 7}, {"op": "const"}, {"op": "const", "value": "x"}, {"op": "var"}, {"op": "add", "args": "no"}]
    out.append(nested_neg(60))  # deepest AST that every parser admits (serde_json's recursion limit is 128 JSON levels)
    return out


def nested_neg(levels: int) -> dict[str, Any]:
    deep: dict[str, Any] = C(1.0)
    for _ in range(levels):
        deep = {"op": "neg", "args": [deep]}
    return deep


def agree(a: dict[str, Any], b: dict[str, Any], what: str) -> None:
    assert a["status"] == b["status"], f"{what}: {a} vs {b}"
    if a["status"] == "OK":
        va, vb = a["value"], b["value"]
        assert math.isfinite(va) and math.isfinite(vb), what
        if abs(vb) >= 1e-290 or abs(va) >= 1e-290:  # the deep erfc tail is subnormal: no relative contract there
            assert rel_err(va, vb) < 1e-12, f"{what}: {va!r} vs {vb!r}"
    else:
        assert a["error"]["code"] == b["error"]["code"] and a["error"]["op"] == b["error"]["op"], f"{what}: {a} vs {b}"


@pytest.mark.usefixtures("native_runtime")
def test_m2_zero_crash_matrix_python_vs_rust() -> None:
    asts = matrix_asts()
    envs = [{} for _ in asts]
    rust = rust_math_batch(asts, envs)
    assert len(rust) == len(asts)
    n_ok = n_err = 0
    for ast, r in zip(asts, rust):
        py = py_eval(ast)
        assert py["status"] in ("OK", "ERROR")
        if py["status"] == "OK":
            assert math.isfinite(py["value"]), ast  # zero NaN / Inf propagation
            n_ok += 1
        else:
            assert py["error"]["code"] in CODES, py
            n_err += 1
        agree(py, r, json.dumps(ast)[:120])
    assert n_ok > 1000 and n_err > 100  # both outcomes are exercised heavily


@pytest.mark.usefixtures("native_runtime")
def test_m2_pathologically_deep_ast_is_a_typed_error_never_a_crash() -> None:
    r = py_eval(nested_neg(100))  # beyond the 64-level evaluator bound
    assert r["status"] == "ERROR" and r["error"]["code"] == "UnsupportedOperator"
    n = 5000
    payload = ('{"requests":[{"ast":' + '{"op":"neg","args":[' * n + '{"op":"const","value":1.0}' + "]}" * n + "}]}").encode()
    res = subprocess.run([str(locate_runtime_binary()), "--math-batch"], input=payload, capture_output=True, timeout=60)
    assert res.returncode == 2 and b"recursion limit" in res.stderr  # rejected at parse time with a typed exit code (no stack overflow)


def test_m2_typed_error_taxonomy_python() -> None:
    cases = {
        ("div", (1.0, 0.0)): "DivisionByZero", ("pow", (0.0, -1.0)): "DivisionByZero", ("ln", (0.0,)): "DomainViolation",
        ("sqrt", (-1.0,)): "DomainViolation", ("pow", (-8.0, 0.5)): "DomainViolation", ("pow", (0.0, 0.0)): "DomainViolation",
        ("log1p", (-1.0,)): "DomainViolation", ("acosh", (0.5,)): "DomainViolation", ("atanh", (1.0,)): "DomainViolation",
        ("lambert_w0", (-0.5,)): "DomainViolation", ("exp", (710.0,)): "Overflow", ("expm1", (710.0,)): "Overflow",
        ("mul", (1e200, 1e200)): "Overflow", ("hypot", (1.7e308, 1.7e308)): "Overflow", ("min", (1.0,)): "UnsupportedOperator",
        ("gamma", (1.0,)): "UnsupportedOperator", ("lambert_w0", (BRANCH_POINT_F64 + 1e-9,)): "PrecisionCollapse",
    }
    for (op, args), code in cases.items():
        r = py_eval(node(op, *args))
        assert r["status"] == "ERROR" and r["error"]["code"] == code, (op, args, r)
    assert py_eval(node("exp", 710.0))["error"]["escalatable"] is True
    assert py_eval(node("ln", 0.0))["error"]["escalatable"] is False
    # unbound variables / malformed requests never crash the evaluator
    assert py_eval({"op": "var", "name": "q"})["error"]["code"] == "DomainViolation"
    with pytest.raises(ValueError):
        pm.math_eval_request({"env": {}})
    with pytest.raises(ValueError):
        pm.math_eval_request({"ast": C(1.0), "env": {"x": float("nan")}})


# ---------------------------------------------------------------------------------------------------- M3
def _parity_points() -> dict[str, list[float]]:
    g = splitmix64(0xB10FA8)
    erf = [(-6.0 + 12.0 * next(g)) for _ in range(32)]
    erfc = [(-5.0 + 30.0 * next(g)) for _ in range(32)]
    thiele = [math.copysign(10.0 ** (-6.0 + 8.0 * next(g)), 1.0 if next(g) < 0.5 else -1.0) for _ in range(32)]
    lam = [(-0.36 + 6.36 * next(g)) if i % 2 == 0 else 10.0 ** (7.0 * next(g)) for i in range(32)]
    return {"erf": erf, "erfc": erfc, "thiele_eta": thiele, "lambert_w0": lam}


@pytest.mark.usefixtures("native_runtime")
def test_m3_thirty_two_point_cross_language_parity_rust_vs_python() -> None:
    pts = _parity_points()
    worst: dict[str, float] = {}
    for op, xs in pts.items():
        assert len(xs) == 32
        rust = rust_math_batch([node(op, x) for x in xs])
        for x, r in zip(xs, rust):
            py = pm.eval_math_ast(node(op, x), {})
            assert r["status"] == "OK", (op, x, r)
            if abs(py) > 1e-290:
                worst[op] = max(worst.get(op, 0.0), rel_err(r["value"], py))
    print("\nparity (max relative error, Rust pure-std vs Python):", {k: f"{v:.3e}" for k, v in worst.items()})
    assert worst["erf"] < 1e-14 and worst["erfc"] < 1e-14  # Cody 3-regime rational minimax vs libm
    assert worst["thiele_eta"] < 1e-13 and worst["lambert_w0"] < 1e-14


def test_m3_thiele_eta_is_accurate_against_certified_ball_values() -> None:
    flint = pytest.importorskip("flint")
    flint.ctx.prec = 300
    worst = 0.0
    for e in range(-60, 36):  # |phi| from 1e-6 to ~4e3: both switch points (0.1 and 20) are covered densely
        for phi in (10.0 ** (e / 20.0), 0.0999999, 0.1000001, 19.999999, 20.000001):
            p = flint.arb(phi)
            ref = float((3 / p * (p.coth() - 1 / p)).mid())
            worst = max(worst, rel_err(pm.thiele_eta(phi), ref), rel_err(pm.thiele_eta(-phi), ref))
    assert worst < 5e-14, worst
    assert pm.thiele_eta(0.0) == 1.0  # the 0/0 point is exact (Taylor branch)


# ---------------------------------------------------------------------------------------------------- M4
def test_m4_lambert_w0_is_verified_by_forward_residual_inversion() -> None:
    spec = LAMBERT_W0_INVERSION_SPEC
    g = splitmix64(7)
    zs = [BRANCH_POINT_F64 + 1e-5, -0.3, -0.1, 0.0, 1e-300, 1e-8, 0.5, 1.0, math.e, 10.0, 1e3, 1e8, 1e300]
    zs += [(-0.36 + 10.0 * next(g)) for _ in range(200)] + [10.0 ** (12.0 * next(g)) for _ in range(100)]
    for z in zs:
        w = pm.lambert_w0(z)
        assert w >= -1.0
        assert abs(w * math.exp(w) - z) <= spec.abs_tol + spec.rel_tol * abs(z), (z, w)
    assert pm.lambert_w0(1.0) == pytest.approx(0.5671432904097838, rel=1e-14)
    assert pm.lambert_w0(math.e) == pytest.approx(1.0, rel=1e-14)


def test_m4_residual_check_fails_closed_and_branch_point_escalates(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(pm.MathEvalError) as ei:
        pm.lambert_w0(-0.4)
    assert ei.value.code == "DomainViolation"
    with pytest.raises(pm.MathEvalError) as ei:
        pm.lambert_w0(BRANCH_POINT_F64 + 5e-7)  # |z + 1/e| <= 1e-6: dW/dz is singular, f64 is not trusted
    assert ei.value.code == "PrecisionCollapse" and ei.value.escalatable
    # a solve that did not converge is *never* returned: sabotage the iteration and the residual gate must refuse it
    monkeypatch.setattr(pm, "LAMBERT_MAX_ITER", 1)
    monkeypatch.setattr(pm, "_lambert_initial", lambda z: 40.0)
    with pytest.raises(pm.MathEvalError) as ei:
        pm.lambert_w0(1.0)
    assert ei.value.code == "PrecisionCollapse" and "verify-by-inversion" in ei.value.detail


# ---------------------------------------------------------------------------------------------------- M5 / M6 / M7
def A(op: str, *args: dict[str, Any]) -> dict[str, Any]:
    return {"op": op, "args": list(args)}


def V(name: str) -> dict[str, Any]:
    return {"op": "var", "name": name}


HAVE_FLINT = importlib.util.find_spec("flint") is not None
needs_flint = pytest.mark.skipif(not HAVE_FLINT, reason="python-flint is not installed (M6 covers that case explicitly)")


def _worker_pids() -> list[int]:
    out: list[int] = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                if b"biofax_agent.sandbox.arb_worker" in (d / "cmdline").read_bytes():
                    out.append(int(d.name))
            except OSError:
                continue
    return out


@needs_flint
def test_m5_arb_ladder_certifies_what_f64_cannot_and_costs_nothing_otherwise() -> None:
    env = {"e": 1e-20}
    # an untriggered evaluation never spawns anything (0 ms Arb overhead)
    before = set(_worker_pids())
    assert hw.eval_ast_safe(A("add", C(1.0), C(2.0)), {}, escalate_to_arb=True) == 3.0
    assert set(_worker_pids()) == before
    # Overflow in exp(800) is escalatable: ln(exp(800)) is certified to be 800
    assert hw.eval_ast_safe(A("ln", A("exp", C(800.0))), {}, escalate_to_arb=True) == 800.0
    # catastrophic cancellation: f64 says 0, the ball oracle recovers 1e-20
    cancel = A("sub", A("add", C(1.0), V("e")), C(1.0))
    assert hw.eval_ast_safe(cancel, env) == 0.0
    assert hw.eval_ast_safe(cancel, env, escalate_to_arb=True) == 1e-20
    # branch-point proximity |z + 1/e| <= 1e-6 is a typed f64 failure; the oracle certifies W0 there
    z = BRANCH_POINT_F64 + 1e-7
    with pytest.raises(MathDomainError) as ei:
        hw.eval_ast_safe(A("lambert_w0", V("z")), {"z": z})
    assert ei.value.code == MathErrorCode.PRECISION_COLLAPSE and ei.value.escalatable
    w = hw.eval_ast_safe(A("lambert_w0", V("z")), {"z": z}, escalate_to_arb=True)
    assert abs(w * math.exp(w) - z) <= 1e-13 + 1e-12 * abs(z) and -1.0 < w < -0.99
    # non-escalatable failures are never sent to the oracle
    with pytest.raises(MathDomainError) as ed:
        hw.eval_ast_safe(A("div", C(1.0), C(0.0)), {}, escalate_to_arb=True)
    assert ed.value.code == MathErrorCode.DIVISION_BY_ZERO and not ed.value.escalatable


@needs_flint
def test_m5_ladder_modes_are_sealed_under_the_arb_receipt_tag() -> None:
    cancel = A("sub", A("add", C(1.0), V("e")), C(1.0))
    r = arb_certify(ArbEvalRequest(ast=cancel, env={"e": 1e-20}, mode="sign"))
    assert r.status == "CERTIFIED" and r.precision_bits == 256 and [t["bits"] for t in r.ladder_trace] == [64, 256]
    assert r.contains_zero is False and r.mid_f64 == 1e-20
    assert r.receipt_seal == r.compute_seal() and r.request_digest
    # a residual that is identically zero within tolerance is certified by inclusion; a violated one is not
    w = A("lambert_w0", V("z"))
    resid = A("sub", A("mul", w, A("exp", w)), V("z"))
    ok = arb_certify(ArbEvalRequest(ast=resid, env={"z": 2.5}, mode="residual_inclusion"))
    assert ok.status == "CERTIFIED" and ok.contains_zero is True
    bad = arb_certify(ArbEvalRequest(ast=A("sub", C(1.0), C(0.5)), mode="residual_inclusion"))
    assert bad.status == "INCONCLUSIVE_UNVERIFIED" and bad.reason_code == "ARB_RESIDUAL_VIOLATED"
    # definite domain violations never climb the ladder
    dom = arb_certify(ArbEvalRequest(ast=A("ln", C(-1.0)), mode="value"))
    assert dom.reason_code == "ARB_DOMAIN_VIOLATION" and len(dom.ladder_trace) == 1
    # the three tags are distinct and the receipt tag is 0x25
    assert SealTag.ARB_BALL_RECEIPT == 0x25 and ok.receipt_seal != bad.receipt_seal


@needs_flint
def test_m5_exhausted_ladder_fails_closed() -> None:
    # (1 + 1e-400-ish) cancellation below even 1024 bits of an f64 pair cannot be resolved by a 64..64 ladder
    tiny = A("sub", A("add", C(1.0), C(1e-300)), C(1.0))
    r = arb_certify(ArbEvalRequest(ast=tiny, mode="sign", ladder=(64,)))
    assert r.status == "INCONCLUSIVE_UNVERIFIED" and r.reason_code == "ARB_PRECISION_EXHAUSTED"
    with pytest.raises(MathEscalationInconclusive) as ei:
        hw.eval_ast_safe(A("exp", C(800.0)), {}, escalate_to_arb=True)
    assert ei.value.reason_code == "ARB_NOT_REPRESENTABLE"


def test_m6_missing_python_flint_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "shadow" / "flint"
    fake.mkdir(parents=True)
    (fake / "__init__.py").write_text("raise ImportError('python-flint is not installed')\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(fake.parent), os.environ.get("PYTHONPATH", "")])))
    r = arb_certify(ArbEvalRequest(ast=A("ln", A("exp", C(800.0))), mode="value"))
    assert r.status == "INCONCLUSIVE_UNVERIFIED" and r.reason_code == "ARB_WORKER_UNAVAILABLE" and r.receipt_seal == r.compute_seal()
    with pytest.raises(MathEscalationInconclusive) as ei:
        hw.eval_ast_safe(A("ln", A("exp", C(800.0))), {}, escalate_to_arb=True)
    assert ei.value.reason_code == "ARB_WORKER_UNAVAILABLE"
    # in-process too: a broken wheel is the same typed outcome
    class Broken:
        def __getattr__(self, name: str) -> Any:
            raise ImportError(name)

    monkeypatch.setitem(sys.modules, "flint", None)
    assert run_ladder(ArbEvalRequest(ast=C(1.0))).reason_code == "ARB_WORKER_UNAVAILABLE"


def test_m6_forced_subprocess_timeout_kills_the_whole_group_with_no_orphans() -> None:
    before = set(_worker_pids())
    t0 = time.monotonic()
    r = arb_certify(ArbEvalRequest(ast=A("exp", C(1.0))), limits=ResourceLimits(cpu_seconds=10, wall_seconds=0.02, max_open_files=128, address_space_mb=2048))
    assert time.monotonic() - t0 < 5.0
    assert r.status == "INCONCLUSIVE_UNVERIFIED" and r.reason_code == "ARB_TIMEOUT" and r.receipt_seal == r.compute_seal()
    deadline = time.monotonic() + 3.0
    while set(_worker_pids()) - before and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not (set(_worker_pids()) - before), "orphan arb_worker process survived the SIGKILL"


def test_m6_worker_limits_match_the_contract_and_runner_leads_its_own_session() -> None:
    assert (ARB_LIMITS.cpu_seconds, ARB_LIMITS.wall_seconds, ARB_LIMITS.address_space_mb, ARB_LIMITS.max_open_files) == (10, 15.0, 2048, 128)
    from biofax_agent.sandbox import runner
    from biofax_agent.sandbox.limits import scrubbed_env

    src = inspect.getsource(runner)
    assert "start_new_session=True" in src and "os.killpg" in src and "SIGKILL" in src
    env = scrubbed_env()
    assert (env["OMP_NUM_THREADS"], env["OPENBLAS_NUM_THREADS"], env["MKL_NUM_THREADS"], env["PYTHONHASHSEED"]) == ("1", "1", "1", "0")


def test_m6_a_resource_exhausted_worker_is_a_typed_worker_error() -> None:
    r = arb_certify(ArbEvalRequest(ast=C(1.0)), limits=ResourceLimits(cpu_seconds=10, wall_seconds=15.0, max_open_files=128, address_space_mb=16))
    assert r.status == "INCONCLUSIVE_UNVERIFIED" and r.reason_code == "ARB_WORKER_ERROR"


def test_m7_unsupported_math_witness_is_routed_to_reformulation_and_never_refutes(tmp_path: Path) -> None:
    w = check_ast_supported(A("heaviside", V("x")))
    assert isinstance(w, UnsupportedMathWitness) and w.reason_code == "UNKNOWN_OPERATOR" and w.op == "heaviside"
    assert SealTag.UNSUPPORTED_MATH_WITNESS == 0x26 and len(w.seal()) == 64
    rss = transduce_certificate_to_rss(w)
    assert rss.verdict_channel == "NUMERICAL_OR_FORMULATION" and rss.violated_invariant_channel == "MATH_FORMULATION_UNKNOWN_OPERATOR"
    assert "suggested_archetype:MILP_THERMO_LOOPLESS" in rss.allowed_repair_moves_channel
    assert "suggested_archetype:ODE_PDE" in transduce_certificate_to_rss(check_ast_supported(A("integral", V("x")))).allowed_repair_moves_channel
    arity = check_ast_supported(A("sub", C(1.0), C(2.0), C(3.0)))
    assert arity is not None and arity.reason_code == "ARITY_MISMATCH"
    assert transduce_certificate_to_rss(arity).violated_invariant_channel == "MATH_FORMULATION_ARITY_MISMATCH"
    assert "lower_to_chebyshev_envelope" in transduce_certificate_to_rss(arity).allowed_repair_moves_channel  # no archetype hint: envelope fallback
    # hard quarantine: the ledger refuses to record it and stays empty
    ledger = RefutationLedger(StateDB(tmp_path / "state.db"))
    with pytest.raises(ValueError, match="FORMULATION_WITNESS_NOT_REFUTATION"):
        ledger.record("w1", w)  # type: ignore[arg-type]
    assert ledger.list_all() == []
    # the zero-spend preflight intercepts it before any solver call
    assert preflight_check_math_ast(A("heaviside", V("x"))) is not None
    assert preflight_check_math_ast(A("add", V("x"), C(1.0))) is None


def test_m7_capabilities_advertise_the_math_resilience_layer(tmp_path: Path) -> None:
    from biofax_agent.service.project_service import ProjectService

    caps = ProjectService(tmp_path).list_capabilities()["math_resilience"]
    assert caps["arb_precision_ladder"] == [64, 256, 1024] and caps["registered_ops_count"] == 25
    assert caps["new_primitives"] == list(NEW_PRIMITIVES) and len(caps["new_primitives"]) == 10
    assert caps["arb_worker_available"] is HAVE_FLINT


# ---------------------------------------------------------------------------------------------------- M8
@pytest.fixture(scope="module")
def sim_zips(tmp_path_factory: pytest.TempPathFactory, native_runtime: dict) -> dict[str, bytes]:
    """The three standalone archives of one certified (scripted-pipeline) project, built by the real service."""
    from tests.support_llm import MIXED_ACID_NETWORK
    from tests.test_live_run_pipeline import Harness

    mp = pytest.MonkeyPatch()
    mp.setenv("BIOFAX_SIM_CACHE_DIR", str(tmp_path_factory.mktemp("simcache")))
    h = Harness(tmp_path_factory.mktemp("m8"), [MIXED_ACID_NETWORK])
    pid = h.project()
    h.run(pid)
    zips: dict[str, bytes] = {}
    for lang in ("python", "cpp20", "rust"):
        r = h.client.post(f"/api/v1/projects/{pid}/simulator/compile", json={"target": lang, "wait": True})
        assert r.status_code in (200, 202), r.text
        assert r.json()["status"] == "READY", r.json()
        d = h.client.get(f"/api/v1/projects/{pid}/simulator/download/{lang}")
        assert d.status_code == 200
        zips[lang] = d.content
    yield zips
    mp.undo()


def _unzip(data: bytes, root: Path, lang: str) -> Path:
    root.mkdir(parents=True)
    zp = root / f"sim_{lang}.zip"
    zp.write_bytes(data)
    with zipfile.ZipFile(zp) as zf:
        zf.extractall(root / "x")
    return next((root / "x").iterdir())


def _cleanroom(top: Path, root: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "LANG", "LC_ALL"}}
    env["CARGO_TARGET_DIR"] = str(root / "cargo_target")
    return subprocess.run([sys.executable, "-I", "verify_parity.py"], cwd=top, env=env, capture_output=True, text=True, timeout=1200)


def _exe(top: Path, lang: str, root: Path) -> list[str]:
    if lang == "python":
        return [sys.executable, "-E", "-s", "-B", str(top / "simulator.py")]
    if lang == "cpp20":
        return [str(top / "biofax_sim_standalone")]
    return [str(top / "target" / "release" / "biofax_sim_standalone")]


def _run_math(argv: list[str], cwd: Path, asts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    req = {"function": "batch", "args": {"requests": [{"function": "math_eval", "args": {"ast": a, "env": {}}} for a in asts]}}
    res = subprocess.run(argv, input=json.dumps(req).encode(), capture_output=True, cwd=cwd, timeout=300, env={"PATH": os.environ.get("PATH", "")})
    assert res.returncode == 0, res.stdout.decode()[:500] + res.stderr.decode()[:500]
    body = json.loads(res.stdout)
    out = []
    for r in body["responses"]:
        assert r["ok"] is True and r["function"] == "math_eval", r
        out.append(r["result"])
    return out


@pytest.mark.skipif(not (HAVE_CARGO and HAVE_CXX), reason="needs cargo and a C++20 compiler")
@pytest.mark.parametrize("lang", ["python", "cpp20", "rust"])
def test_m8_cleanroom_archives_carry_total_function_math(sim_zips: dict[str, bytes], tmp_path: Path, lang: str) -> None:
    root = tmp_path / lang
    top = _unzip(sim_zips[lang], root, lang)
    names = {p.name for p in top.iterdir()}
    if lang == "cpp20":
        assert "biofax_math.hpp" in names
    if lang == "python":
        assert "biofax_portable_math.py" in names
    if lang == "rust":
        assert (top / "vendor" / "biofax_sim_runtime" / "src" / "hybrid_eval.rs").is_file()
    res = _cleanroom(top, root)
    assert res.returncode == 0 and "PARITY PASS" in res.stdout, res.stdout[-1500:] + res.stderr[-1500:]
    asts = matrix_asts()
    out = _run_math(_exe(top, lang, root), top, asts)
    assert len(out) == len(asts)
    for ast, got in zip(asts, out):
        want = py_eval(ast)
        agree(got, want, f"{lang}: {json.dumps(ast)[:100]}")
    # the strict argument contract of the new function
    argv = _exe(top, lang, root)
    for bad in ({"function": "math_eval", "args": {}}, {"function": "math_eval", "args": {"ast": node("exp", 1.0), "env": 5}},
                {"function": "math_eval", "args": {"ast": node("exp", 1.0), "env": {"x": "1"}}}):
        r = subprocess.run(argv, input=json.dumps(bad).encode(), capture_output=True, cwd=top, timeout=60)
        assert r.returncode == 2 and json.loads(r.stdout)["error"]["code"] == "BAD_ARGUMENT", (lang, bad, r.stdout)
    deep = "[" * 100000 + "]" * 100000  # a pathologically nested document is a typed error, never a crash
    r = subprocess.run(argv, input=deep.encode(), capture_output=True, cwd=top, timeout=60)
    assert r.returncode == 2 and json.loads(r.stdout)["ok"] is False, (lang, r.returncode, r.stdout[:200], r.stderr[:200])
