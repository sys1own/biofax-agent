"""Sandboxed Z3 worker for hybrid coupled-interface infeasibility proofs (QF_NRA, labelled assertions, deletion-based MUS).

Receives a JSON list of labelled assertions over a safe JSON AST (never code) and answers SAT (with a witness model),
UNSAT (with a minimal unsatisfiable subset of labels) or UNKNOWN / UNENCODABLE (fail closed: never a guess).
"""

from __future__ import annotations

import json
import sys
from fractions import Fraction
from typing import Any

from biofax_agent.sandbox.limits import ResourceLimits
from biofax_agent.sandbox.runner import run_isolated_worker

ENCODABLE = {"const", "var", "add", "sub", "mul", "div", "pow", "neg", "abs", "min", "max", "sqrt"}


class Unencodable(Exception):
    pass


def _rv(z3: Any, x: float) -> Any:
    fr = Fraction(repr(float(x)))
    return z3.RealVal(f"{fr.numerator}/{fr.denominator}")


def _enc(z3: Any, node: dict[str, Any], vs: dict[str, Any], side: list[Any]) -> Any:
    op = node["op"]
    if op == "const":
        return _rv(z3, node["value"])
    if op == "var":
        return vs[node["name"]]
    if op not in ENCODABLE:
        raise Unencodable(op)
    kids = [_enc(z3, k, vs, side) for k in node["args"]]
    if op == "add":
        return z3.Sum(kids)
    if op == "mul":
        out = kids[0]
        for k in kids[1:]:
            out = out * k
        return out
    if op == "sub":
        return kids[0] - kids[1]
    if op == "div":
        side.append(kids[1] != 0)
        return kids[0] / kids[1]
    if op == "neg":
        return -kids[0]
    if op == "abs":
        return z3.If(kids[0] >= 0, kids[0], -kids[0])
    if op in ("min", "max"):
        out = kids[0]
        for k in kids[1:]:
            out = z3.If(k < out, k, out) if op == "min" else z3.If(k > out, k, out)
        return out
    if op == "sqrt":
        s = z3.Real(f"sqrt_aux_{len(side)}")
        side.append(s >= 0)
        side.append(s * s == kids[0])
        return s
    if op == "pow":
        e = node["args"][1]
        if e["op"] != "const" or float(e["value"]) != int(float(e["value"])) or abs(int(float(e["value"]))) > 8:
            raise Unencodable("pow needs a small integer constant exponent")
        n = int(float(e["value"]))
        base = kids[0]
        if n == 0:
            return z3.RealVal(1)
        acc = base
        for _ in range(abs(n) - 1):
            acc = acc * base
        if n < 0:
            side.append(acc != 0)
            return z3.RealVal(1) / acc
        return acc
    raise Unencodable(op)


def _assertion(z3: Any, a: dict[str, Any], vs: dict[str, Any], side: list[Any]) -> Any:
    kind = a["kind"]
    if kind == "range":
        v = vs[a["var"]]
        return z3.And(v >= _rv(z3, a["lo"]), v <= _rv(z3, a["hi"]))
    if kind == "eq":
        return vs[a["lhs_var"]] == _enc(z3, a["rhs"], vs, side)
    if kind == "zero":
        return _enc(z3, a["ast"], vs, side) == 0
    if kind == "cmp":
        m = _enc(z3, a["ast"], vs, side)
        thr = _rv(z3, a["threshold"])
        return m <= thr if a["comparator"] == "<=" else m >= thr
    raise Unencodable(f"assertion kind {kind}")


def _check(z3: Any, items: list[tuple[str, Any]], side: list[Any], timeout_ms: int) -> tuple[Any, Any]:
    s = z3.Solver()
    s.set("timeout", timeout_ms)
    for c in side:
        s.add(c)
    for _label, expr in items:
        s.add(expr)
    return s.check(), s


def _handle_request(req: dict[str, Any]) -> dict[str, Any]:
    import z3

    z3.set_param("parallel.enable", False)
    z3.set_param("smt.random_seed", 0)
    z3.set_param("sat.random_seed", 0)
    if req.get("mode") != "hybrid_mus":
        return {"status": "ERROR", "error": f"unknown mode {req.get('mode')!r}"}
    timeout_ms = int(req.get("timeout_ms", 20000))
    vs = {n: z3.Real(f"v_{i}") for i, n in enumerate(req["vars"])}
    side: list[Any] = []
    try:
        items = [(a["label"], _assertion(z3, a, vs, side)) for a in req["assertions"]]
    except Unencodable as exc:
        return {"status": "UNENCODABLE", "detail": f"not expressible in QF_NRA: {exc}"}
    res, solver = _check(z3, items, side, timeout_ms)
    if res == z3.sat:
        m = solver.model()
        wit: dict[str, float] = {}
        for n, v in vs.items():
            val = m.evaluate(v, model_completion=True)
            try:
                wit[n] = float(Fraction(val.numerator_as_long(), val.denominator_as_long()))
            except Exception:  # noqa: BLE001 - irrational algebraic witness: report as decimal approximation
                wit[n] = float(val.as_decimal(15).rstrip("?"))
        return {"status": "SAT", "witness": wit}
    if res != z3.unsat:
        return {"status": "UNKNOWN", "detail": "Z3 returned unknown / timed out"}
    core = list(items)  # deletion-based MUS: drop every assertion whose removal keeps the rest UNSAT
    i = 0
    while i < len(core):
        trial = core[:i] + core[i + 1:]
        r, _ = _check(z3, trial, side, timeout_ms)
        if r == z3.unsat:
            core = trial
        else:
            i += 1
    return {"status": "UNSAT", "mus_labels": [lbl for lbl, _ in core], "logic": "QF_NRA"}


def run_hybrid_mus(vars_: list[str], assertions: list[dict[str, Any]], limits: ResourceLimits | None = None, timeout_ms: int = 20000) -> dict[str, Any]:
    return run_isolated_worker(
        "biofax_agent.sandbox.hybrid_z3_worker",
        {"mode": "hybrid_mus", "vars": vars_, "assertions": assertions, "timeout_ms": timeout_ms},
        limits=limits or ResourceLimits(cpu_seconds=240, wall_seconds=300),
    )


if __name__ == "__main__":
    sys.stdout.write(json.dumps(_handle_request(json.loads(sys.stdin.read()))))
