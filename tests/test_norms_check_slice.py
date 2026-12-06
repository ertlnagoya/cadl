"""`cadl norms-check --norms` (cadl 0.3.55): checking a part of the norms of
a contract, with the norms and counts-as rules on which they depend. A
contract with many norms can exceed the choices, the memory or the time of
the check as a whole (the IW3IP studies: PROVENANCE with 7 norms timed out
in PRISM after 585 s, while two slices of 4 and 3 norms passed in seconds).
The answers about the norms of a slice must be those of the whole contract.
"""

from __future__ import annotations

import shutil
import textwrap
from pathlib import Path

import pytest

from cadl.cli import main
from cadl.norms_check import NormsCheckError, build_model, check, slice_contract
from cadl.norms_eval import load_version, select_contract
from cadl.parser import parse
from cadl.type_checker import type_check

ROOT = Path(__file__).parent.parent
ROBOT = ROOT / "examples" / "norms_robot_delivery.cadl"
PRISM = shutil.which("prism")
needs_prism = pytest.mark.skipif(PRISM is None, reason="PRISM (prism) is not on PATH")

HEAD = """\
sos:
  name: T
  extensions:
    - norms: 0.1
  actors:
    - {id: D, role: d}
    - {id: "R[1..3]", role: r}
  contracts:
    - id: C
      parties: [D, "R[*]"]
"""


def _sos(body: str):
    sos = parse(HEAD + textwrap.indent(body, "      "))
    assert type_check(sos).ok
    return sos


def _robot():
    return select_contract(load_version(ROBOT), "DELIVERY_SLA")


def test_closure_of_the_robot_contract():
    # acknowledge: its reparation report_failure (which also moves the
    # lifecycle), the power reassign that discharges it, and the counts-as
    # rule whose event the power reads
    c, info = slice_contract(_robot(), ["acknowledge"])
    assert info["kept"] == ["acknowledge", "report_failure", "reassign"]
    assert info["left_out"] == ["no_low_battery_driving", "may_return_to_charge"]
    assert [r.creates for r in c.counts_as] == ["reassignment"]
    assert info["rules_left_out"] == []


def test_a_norm_alone_keeps_the_lifecycle_moves():
    # report_failure moves the lifecycle to Violated (an end of the
    # instance), so every slice keeps it, and with it the norms on which it
    # depends
    c, info = slice_contract(_robot(), ["may_return_to_charge"])
    assert info["kept"] == ["acknowledge", "report_failure", "may_return_to_charge",
                            "reassign"]
    assert info["left_out"] == ["no_low_battery_driving"]


def test_rules_that_nothing_reads_are_left_out():
    sos = _sos("""\
counts_as:
  - {when: "D -> R[i] : go", creates: started}
  - {when: "D -> R[i] : halt", creates: halted}
  - {when: started, creates: running}
norms:
  - {id: a, kind: obligation, bearer: "R[i]", trigger: running, content: "R[i] -> D : ack"}
  - {id: b, kind: prohibition, bearer: "R[i]", trigger: halted, content: "R[i] -> D : move"}
""")
    c, info = slice_contract(sos.contracts[0], ["a"])
    assert [r.creates for r in c.counts_as] == ["started", "running"]
    assert info["rules_left_out"] == ["halted"] and info["left_out"] == ["b"]


def test_refusals():
    with pytest.raises(NormsCheckError, match="has no norm nope"):
        slice_contract(_robot(), ["acknowledge", "nope"])
    with pytest.raises(NormsCheckError, match="cannot be combined with --version"):
        build_model(load_version(ROBOT), bindings={"i": 1}, norms=["acknowledge"],
                    versions=[ROBOT])


def test_a_slice_is_below_the_limit_of_choices():
    sos = _sos("norms:\n" + "".join(
        f"  - id: n{k}\n    kind: prohibition\n    bearer: D\n"
        f"    content: \"D -> R[*] : m{k}\"\n" for k in range(5)))
    with pytest.raises(NormsCheckError, match="check a part of the norms with --norms"):
        build_model(sos, bindings={"i": 1})
    m = build_model(sos, bindings={"i": 1}, norms=["n0,n1"])
    assert len(m.tr.choices) < 8192
    assert [n.id for n in m.tr.norms] == ["n0", "n1"]
    assert m.slice["left_out"] == ["n2", "n3", "n4"]


def _answers(report: dict, ids) -> dict:
    keys = ("activatable", "violable", "fulfillable", "keepable", "unavoidable",
            "exercisable", "reparation")
    return {n["id"]: {k: (n[k]["answer"] if isinstance(n.get(k), dict) else n.get(k))
                      for k in keys}
            for n in report["norms"] if n["id"] in ids}


@needs_prism
@pytest.mark.parametrize("wanted", [["acknowledge"], ["no_low_battery_driving"]])
def test_answers_equal_those_of_the_whole_contract(wanted):
    sos = load_version(ROBOT)
    kw = {"bindings": {"i": 2}, "step": "1s", "horizon": 10}
    whole = check(build_model(sos, **kw), PRISM, 600)
    part = check(build_model(sos, norms=wanted, **kw), PRISM, 600)
    kept = part["slice"]["kept"]
    assert set(wanted) <= set(kept)
    assert _answers(part, kept) == _answers(whole, kept)
    pairs = {tuple(x["norms"]) for x in whole["conflicts"] if set(x["norms"]) <= set(kept)}
    assert {tuple(x["norms"]) for x in part["conflicts"]} == pairs
    assert part["unconfirmed"] == []


@needs_prism
def test_cli_reports_the_slice(capsys):
    code = main(["norms-check", str(ROBOT), "--bindings", "i=2", "--norms",
                 "no_low_battery_driving", "--require-checker"])
    out = capsys.readouterr().out
    assert code in (0, 1)
    assert "norms: no_low_battery_driving (--norms), with acknowledge" in out
    assert "left out: may_return_to_charge" in out
