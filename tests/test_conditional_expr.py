"""The conditional expression `if C then A else B` (A.10, F.5)."""

from __future__ import annotations

import json
import random
import subprocess
import textwrap

import pytest
import z3

from cadl.codegen import generate, norms_monitors
from cadl.codegen.expr_compiler import CompilerContext, expr_to_python
from cadl.codegen.opa.norms_monitor_rego import generate_norms_monitor_rego, monitor_package
from cadl.norms_check import build_model
from cadl.norms_eval import evaluate, parse_trace
from cadl.parser import CADLParseError, parse, parse_expr
from cadl.type_checker import type_check
from cadl.unparse import expr_to_source
from cadl.verifier import Z3Context, expr_to_z3

from tests import norms_targets_support as S

needs_opa = pytest.mark.skipif(S.opa_binary() is None, reason="the opa binary is not on PATH")


# --- syntax -------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "if a > 1 then 2 else 3",
    "x * (if c then 1 else 0) + 2",
    "if a then if b then 1 else 2 else 3",
    "if a then 1 else if b then 2 else 3",
    "sum((if R[i].ok then 1 else 0) for i in 1..3) >= 2",
    "y == (if a AND b then 1 else 0)",
    "if (for all j in R[*]: R[j].ok) then 1 else 0",
])
def test_parse_and_print(text):
    e = parse_expr(text)
    assert parse_expr(expr_to_source(e)) == e


def test_the_keywords_are_reserved_but_not_inside_names():
    with pytest.raises(Exception):
        parse_expr("then + 1")
    assert expr_to_source(parse_expr("thenx + elsey + iffy")) == "thenx + elsey + iffy"


def test_an_operand_needs_parentheses():
    # the else branch extends as far as possible
    e = parse_expr("if c then 1 else 0 + 2")
    assert expr_to_source(e.else_) == "0 + 2"


# --- norms-eval ---------------------------------------------------------------------

def make_sos(content: str):
    src = textwrap.dedent(f"""\
    sos:
      name: T
      extensions:
        - norms: 0.1
      actors:
        - {{id: GOV, role: g}}
        - {{id: "CLAIM[1..2]", role: c}}
      contracts:
        - id: TIER
          parties: [GOV, "CLAIM[i]"]
          norms:
            - id: full
              kind: prohibition
              bearer: GOV
              content: {json.dumps(content)}
    """)
    return parse(src)


SCORE = ("GOV.tier == 2 AND (if CLAIM[i].signed then 40 else 0) "
         "+ (if CLAIM[i].c2pa then 40 else 0) + CLAIM[i].vlm < 80")


def _run(content, values):
    obs = [{"t": 0, "bindings": {"i": 1}, "values": values}, {"t": 1, "end": True}]
    return evaluate(make_sos(content), parse_trace(json.dumps(o) for o in obs))


@pytest.mark.parametrize("signed,c2pa,vlm,state", [
    (True, False, 30, "violated"),       # 40 + 0 + 30 < 80
    (True, True, 0, "fulfilled"),        # 80
    (False, True, 39, "violated"),
    (False, False, 80, "fulfilled"),
])
def test_norms_eval(signed, c2pa, vlm, state):
    r = _run(SCORE, {"GOV.tier": 2, "CLAIM[1].signed": signed, "CLAIM[1].c2pa": c2pa,
                     "CLAIM[1].vlm": vlm})
    assert r["norms"][0]["state"] == state


def test_a_condition_without_value_gives_no_value():
    # CLAIM[1].signed has no value: the sum has none, so the content does
    # not hold
    r = _run(SCORE, {"GOV.tier": 2, "CLAIM[1].c2pa": True, "CLAIM[1].vlm": 0})
    assert r["norms"][0]["state"] == "fulfilled"
    # only the branch taken is evaluated
    r = _run("GOV.tier == (if CLAIM[i].signed then 2 else CLAIM[i].missing)",
             {"GOV.tier": 2, "CLAIM[1].signed": True})
    assert r["norms"][0]["state"] == "violated"


def test_check_refuses_branches_of_different_types_and_temporal_operators():
    errs = [e.message for e in type_check(make_sos("GOV.x == (if GOV.a then 1 else true)")).errors]
    assert any("same type" in e and "N-16" in e for e in errs), errs
    errs = [e.message for e in type_check(make_sos(
        "if within(5s, GOV.a) then GOV.b else GOV.c")).errors]
    assert any("not allowed here" in e for e in errs), errs


def test_a_wildcard_in_the_condition_is_bound_inside_it():
    r = _run("GOV.tier == (if CLAIM[*].ok then 1 else 0)",
             {"GOV.tier": 0, "CLAIM[1].ok": True, "CLAIM[2].ok": False})
    assert r["norms"][0]["state"] == "violated"         # not all are ok: 0


# --- verify (z3), Python codegen ----------------------------------------------------

def test_z3():
    ctx = Z3Context()
    e = expr_to_z3(parse_expr("x == (if a > 1 then 2 else 3)"), ctx)
    s = z3.Solver()
    s.add(e, ctx.get_real("a") == 0, ctx.get_real("x") == 2)
    assert s.check() == z3.unsat
    s = z3.Solver()
    s.add(expr_to_z3(parse_expr("if p then q else r"), ctx), ctx.get_bool("p"),
          z3.Not(ctx.get_bool("q")))
    assert s.check() == z3.unsat


def test_python_expression():
    ctx = CompilerContext()
    code = expr_to_python(parse_expr("if a > 1 then 2 else 3"), ctx)
    assert code == "(2 if (ctx.actors['a'] > 1) else 3)"


# --- monitors and norms-check -------------------------------------------------------

def _traces(rng, n):
    out = []
    for _ in range(n):
        lines = [{"t": 0, "bindings": {"i": 1}, "values": {"GOV.tier": rng.choice([0, 2])}}]
        for t in range(1, 4):
            v = {}
            for name in ("CLAIM[1].signed", "CLAIM[1].c2pa"):
                if rng.random() < 0.7:
                    v[name] = rng.choice([True, False])
            if rng.random() < 0.7:
                v["CLAIM[1].vlm"] = rng.choice([0, 30, 39, 40, 80])
            if rng.random() < 0.3:
                v["GOV.tier"] = rng.choice([0, 2])
            lines.append({"t": t, "values": v})
        if rng.random() < 0.5:
            lines.append({"t": 4, "end": True})
        out.append([json.dumps(x) for x in lines])
    return out


@needs_opa
def test_opa_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(SCORE)
    traces = _traces(random.Random(7), 40)
    refs = [S.reference(sos, lines) for lines in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]),
                    monitor_package("TIER"), traces, refs, tmp_path)
    assert S.compare(refs, got) == []


def test_python_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(SCORE)
    generate(sos, tmp_path, target="python")
    monitor = next(tmp_path.rglob("norms_monitor.py"))
    for k, lines in enumerate(_traces(random.Random(11), 10)):
        trace = tmp_path / f"t{k}.jsonl"
        trace.write_text("\n".join(lines) + "\n")
        out = subprocess.run(["python3", str(monitor), str(trace), "--format", "json"],
                             capture_output=True, text=True, timeout=120)
        assert out.returncode != 2, out.stderr
        got = json.loads(out.stdout)
        want = evaluate(sos, parse_trace(lines), "TIER")
        assert [(n["state"], n["reason"]) for n in got["norms"]] == \
            [(n["state"], n["reason"]) for n in want["norms"]]


def test_solidity_monitor_agrees_with_norms_eval(tmp_path):
    if S.solc_binary() is None or S.evm_python() is None:
        pytest.skip("no solc or no EVM (CADL_EVM_PYTHON)")
    from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol, monitor_name
    sos = make_sos(SCORE)
    c = sos.contracts[0]
    traces = [t for t in _traces(random.Random(13), 16) if S.scalar_values(t)]
    refs = [S.reference(sos, lines) for lines in traces]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, c), monitor_name(c.id),
                                  tmp_path)
    runs = [S.sol_run(lines, r.get("quantities", [])) for lines, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path)
    got = S.sol_results(raw, runs, [n.id for n in c.norms])
    assert S.compare(refs, got) == []
    assert any(evaluate(sos, parse_trace(t), "TIER")["violations"] for t in traces)


def test_solidity_shared_model_agrees_with_norms_eval(tmp_path):
    if S.solc_binary() is None or S.evm_python() is None:
        pytest.skip("no solc or no EVM (CADL_EVM_PYTHON)")
    from tests.test_norms_monitor_shared import _evm_shared
    sos = make_sos(SCORE)
    traces = [t for t in _traces(random.Random(13), 16) if S.scalar_values(t)]
    refs, got = _evm_shared(sos, traces, tmp_path)
    assert S.compare(refs, got) == []


@pytest.mark.parametrize("content", [
    SCORE,
    "if GOV.tier == 2 then CLAIM[i].vlm < 40 else CLAIM[i].vlm < 80",
    "(if CLAIM[i].signed then CLAIM[i].vlm else 0) > 30",
    '(if CLAIM[i].signed then "a" else "b") == GOV.mode',
    "(if CLAIM[i].signed then CLAIM[i].vlm else GOV.tier) < CLAIM[i].c2pa",
])
def test_norms_check_translates_it(content):
    from cadl.norms_check import PrismModel, compare_path, evaluate_path, random_paths
    model = build_model(make_sos(content), "TIER", bindings=["i=1"])
    (n,) = model.tr.norms
    assert n.status == "model", n.reason
    pm = PrismModel(model.prism_text(), {"early_end": True})
    seen = set()
    for p in (random_paths(model.tr, 60, seed=3, p_message=0.5)
              + random_paths(model.tr, 30, seed=4, full_length=True)):
        assert not compare_path(model, pm, p), p
        seen.update(x["state"] for x in evaluate_path(model.tr, p)["norms"])
    assert {"violated", "fulfilled"} <= seen
