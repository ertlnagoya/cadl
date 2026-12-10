"""Assume-guarantee composition in `cadl verify`: an assumption of a
contract is discharged by the guarantees of the other contracts in force
with it, contradicted by them, or open on the environment; contracts that
rely on each other in a cycle are reported."""

from __future__ import annotations

import textwrap

from cadl.parser import parse
from cadl.verifier import verify

HEAD = """\
sos:
  name: Platform
  type: Collaborative
  actors:
    - id: GATE
      role: gate
    - id: EDGE
      role: edge
    - id: OUT
      role: output
  contracts:
"""


def _results(contracts: str, tail: str = "") -> dict:
    sos = parse(HEAD + textwrap.indent(textwrap.dedent(contracts), "    ") + tail)
    return {r.check_name: r for r in verify(sos)
            if r.check_name.startswith("Composition")}


def test_discharged_by_another_contract():
    got = _results("""\
        - id: RULES
          parties: [EDGE]
          guarantee:
            - "EDGE.level <= 7"
        - id: DELIVERY
          parties: [EDGE, OUT]
          assume:
            - "EDGE.level <= 7"
            - "EDGE.level >= 0"
        """)
    r = got["Composition 'DELIVERY' assumptions"]
    assert r.status == "info"                     # one assumption stays open
    assert "EDGE.level <= 7 (by RULES)" in r.message
    assert "open (on the environment): EDGE.level >= 0" in r.message


def test_all_discharged_passes_and_stronger_guarantee_counts():
    got = _results("""\
        - id: RULES
          parties: [EDGE]
          guarantee:
            - "EDGE.level <= 5"
            - "EDGE.level >= 1"
        - id: DELIVERY
          parties: [EDGE, OUT]
          assume:
            - "EDGE.level <= 7"
            - "EDGE.level > 0"
        """)
    assert got["Composition 'DELIVERY' assumptions"].status == "passed"


def test_discharged_only_by_two_contracts_together():
    got = _results("""\
        - id: A
          parties: [EDGE]
          guarantee:
            - "x >= 2"
        - id: B
          parties: [EDGE]
          guarantee:
            - "y >= 3"
        - id: C
          parties: [OUT]
          assume:
            - "x + y >= 5"
        """)
    r = got["Composition 'C' assumptions"]
    assert r.status == "passed" and "(by A, B)" in r.message


def test_contradicted_assumption_fails():
    got = _results("""\
        - id: RULES
          parties: [EDGE]
          guarantee:
            - "EDGE.level <= 3"
        - id: RAW
          parties: [EDGE, OUT]
          assume:
            - "EDGE.level == 7"
        """)
    r = got["Composition 'RAW' assumptions"]
    assert r.status == "failed" and "(by RULES)" in r.message


def test_contracts_never_in_force_together_are_not_composed():
    regimes = textwrap.indent(textwrap.dedent("""\
      transitions:
        - from: NORMAL
          to: EMERGENCY
          condition: "alarm == true"
        - from: EMERGENCY
          to: NORMAL
          condition: "alarm == false"
      regimes:
        NORMAL:
          contracts: { suspended: [RAW] }
        EMERGENCY:
          contracts: { suspended: [RULES] }
    """), "  ")
    got = _results("""\
        - id: RULES
          parties: [EDGE]
          guarantee:
            - "EDGE.level <= 3"
        - id: RAW
          parties: [EDGE, OUT]
          assume:
            - "EDGE.level == 7"
        """, regimes)
    r = got["Composition 'RAW' assumptions"]
    assert r.status == "info" and "no other contract in force with it" in r.message


def test_circular_reliance_is_a_warning():
    got = _results("""\
        - id: A
          parties: [EDGE]
          assume:
            - "y >= 0"
          guarantee:
            - "x >= 0"
        - id: B
          parties: [GATE]
          assume:
            - "x >= 0"
          guarantee:
            - "y >= 0"
        """)
    assert got["Composition 'A' assumptions"].status == "passed"
    r = got["Composition circularity"]
    assert r.status == "warning" and ("A -> B -> A" in r.message or "B -> A -> B" in r.message)


def test_no_assumptions_no_result():
    got = _results("""\
        - id: A
          parties: [EDGE]
          guarantee:
            - "x >= 0"
        """)
    assert got == {}
