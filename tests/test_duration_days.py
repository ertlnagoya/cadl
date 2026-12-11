"""The duration unit `d` (one day, 86400 s): `7d` is read wherever a
duration literal is, and every evaluator and target gives it 86400 s."""

from __future__ import annotations

import json
import textwrap
from fractions import Fraction

import pytest

from cadl.ast_nodes import DurationLiteral
from cadl.norms_eval import duration_hint, evaluate, parse_trace
from cadl.parser import _duration_to_ms, parse, parse_expr
from cadl.type_checker import type_check

DAY = 86400


def test_literal_and_normalised_value():
    expr = parse_expr("age <= 7d")
    assert expr.right == DurationLiteral(value=7, unit="d")
    assert _duration_to_ms("30d") == 30 * DAY * 1000
    assert _duration_to_ms("1 d") == DAY * 1000


def test_fractional_hint_proposes_days():
    assert "write 1.5d as 36h" in duration_hint("x < 1.5d")
    assert "write 48.0h as 2d" in duration_hint("x < 48.0h")


SOS = textwrap.dedent("""\
    sos:
      name: Retention
      type: Collaborative
      extensions:
        - norms: 0.1
      actors:
        - id: HOLDER
          role: holder
        - id: SUBJECT
          role: subject
      contracts:
        - id: RETENTION
          parties: [HOLDER, SUBJECT]
          norms:
            - id: erase
              kind: obligation
              bearer: HOLDER
              trigger: "SUBJECT -> HOLDER : upload"
              content: "HOLDER -> SUBJECT : erased"
              deadline: 7d
            - id: young
              kind: prohibition
              bearer: HOLDER
              content: "HOLDER.age > 2d"
    """)


def _trace(erased_after_days: float, age_days: float) -> str:
    rows = [
        {"t": 0, "messages": [{"from": "SUBJECT", "to": "HOLDER", "name": "upload"}],
         "values": {"HOLDER.age": 0}},
        {"t": erased_after_days * DAY,
         "messages": [{"from": "HOLDER", "to": "SUBJECT", "name": "erased"}],
         "values": {"HOLDER.age": age_days * DAY}},
        {"t": 10 * DAY, "end": True},
    ]
    return "\n".join(json.dumps(r) for r in rows) + "\n"


@pytest.mark.parametrize("days,age,erase,young", [
    (6, 1, "fulfilled", "fulfilled"),
    (8, 3, "violated", "violated"),
])
def test_norms_eval(days, age, erase, young):
    sos = parse(SOS)
    assert type_check(sos).ok
    res = evaluate(sos, parse_trace(_trace(days, age).splitlines()))
    verdicts = {n["id"]: n["verdict"] for n in res["norms"]}
    assert verdicts["erase"] == erase and verdicts["young"] == young, res


@pytest.mark.parametrize("days,age", [(6, 1), (8, 3)])
def test_python_monitor(days, age, tmp_path):
    import importlib.util
    import sys
    from cadl.codegen.norms_monitor_gen import generate_norms_monitor_module
    sos = parse(SOS)
    path = tmp_path / "dmon.py"
    path.write_text(generate_norms_monitor_module(sos), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("dmon", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dmon"] = mod
    try:
        spec.loader.exec_module(mod)
        m = mod.NormsMonitor("RETENTION")
        for line in _trace(days, age).splitlines():
            m.observe(json.loads(line))
        got = {n["id"]: n["verdict"] for n in m.result()["norms"]}
    finally:
        del sys.modules["dmon"]
    res = evaluate(sos, parse_trace(_trace(days, age).splitlines()))
    want = {n["id"]: n["verdict"] for n in res["norms"]}
    assert got == want


def test_ir_and_targets_read_seconds():
    from cadl.codegen.norms_ir import duration_seconds
    assert duration_seconds(DurationLiteral(value=7, unit="d")) == Fraction(7 * DAY)
    from cadl.codegen.solidity.solidity_expr import expr_to_solidity
    assert expr_to_solidity(DurationLiteral(value=2, unit="d")) == str(2 * DAY * 1000)
