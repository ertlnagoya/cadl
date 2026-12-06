"""The duration unit `d` (a day, 86400 s), cadl 0.3.55: deadlines and
periods of rules in law are given in days, which had to be written in
hours (`72h` for 3 days)."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

from cadl.codegen.expr_compiler import expr_to_python
from cadl.codegen.opa.rego_expr import expr_to_rego
from cadl.codegen.solidity.solidity_expr import expr_to_solidity
from cadl.norms_check import _parse_duration_ms
from cadl.norms_eval import duration_hint, evaluate, parse_trace
from cadl.parser import _duration_to_ms, parse_expr, parse_file
from cadl.type_checker import type_check
from cadl.unparse import expr_to_source

DATA = Path(__file__).parent / "data"


def test_literal():
    e = parse_expr("t <= 3d")
    assert (e.right.value, e.right.unit) == (3, "d")
    assert expr_to_source(e) == "t <= 3d"
    assert _duration_to_ms("2d") == 2 * 86_400_000
    assert _parse_duration_ms("1d") == 86_400_000


def test_generators():
    d = parse_expr("2d")
    assert expr_to_python(d) == "timedelta(days=2)"
    assert expr_to_solidity(d) == str(2 * 86_400_000)
    assert str(2 * 86_400_000) in expr_to_rego(d)


def test_fraction_hint_names_days():
    assert "write 1.5d as 36h" in duration_hint("within(1.5d, x)")


def test_deadline_in_days():
    sos = parse_file(DATA / "norms_day_unit.cadl")
    assert type_check(sos).ok
    norm = sos.contracts[0].norms[0]
    assert norm.deadline_ms == 3 * 86_400_000
    found = {"from": "AUTHORITY", "to": "OPERATOR", "name": "breach_found"}
    lines = [json.dumps(x) for x in (
        {"t": 0}, {"t": 10, "messages": [found]}, {"t": 259210}, {"t": 259211, "end": True})]
    r = evaluate(sos, parse_trace(lines))
    n = next(x for x in r["norms"] if x["id"] == "report_breach")
    assert (n["state"], n["time"]) == ("violated", 259211)
    lines[2] = json.dumps({"t": 259209})
    r = evaluate(sos, parse_trace(lines))
    assert next(x for x in r["norms"] if x["id"] == "report_breach")["state"] == "violated"
    lines = lines[:2] + [json.dumps({"t": 259210, "end": True})]
    r = evaluate(sos, parse_trace(lines))
    assert next(x for x in r["norms"] if x["id"] == "report_breach")["state"] == "discharged"


def test_amendment_quantity():
    from cadl.amendment import _UNIT_MS
    assert _UNIT_MS["d"] == 86_400_000
    from cadl.metrics_eval import _UNIT
    assert _UNIT["d"] == Fraction(86400)
