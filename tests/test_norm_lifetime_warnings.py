"""Warnings of `cadl check` that the IW3IP studies asked for (cadl 0.3.55).
Each case passed `check` and `verify` silently and showed only in a run or
in norms-check:

- the deadline of an obligation stops while a regime suspends its contract;
- an obligation is discharged when the instance reaches a terminal state
  before its deadline (or at the observation that activates it);
- a power is exercised by an institutional event that counts_as creates
  only from messages of actors other than its bearer, so every act is
  unauthorised.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from cadl.parser import parse, parse_file
from cadl.type_checker import type_check

EXAMPLES = Path(__file__).parent.parent / "examples"

HEAD = """\
sos:
  name: T
  type: Collaborative
  extensions:
    - norms: 0.1
  actors:
    - {id: D, role: d, autonomy: low, capabilities: [x]}
    - {id: R, role: r, autonomy: low, capabilities: [x]}
    - {id: A, role: a, autonomy: low, capabilities: [x]}
  contracts:
    - id: C
      parties: [D, R, A]
"""


def _warnings(body: str, tail: str = "") -> list[str]:
    sos = parse(HEAD + textwrap.indent(body, "      ") + tail)
    result = type_check(sos)
    assert result.ok, result.errors
    return [str(w) for w in result.warnings]


REGIMES = """\
  transitions:
    - { from: NORMAL, to: STORM, condition: "wind >= 20" }
    - { from: STORM, to: NORMAL, condition: "wind < 20" }
  regimes:
    STORM:
      contracts: { suspended: [C] }
"""

DUTY = """\
norms:
  - {id: review, kind: obligation, bearer: R, trigger: "D -> R : open",
     content: "R -> D : report", deadline: 3d}
"""


def test_deadline_stops_in_a_regime():
    got = [w for w in _warnings(DUTY, REGIMES) if "stop while the regime" in w]
    assert len(got) == 1
    assert "'review' of contract 'C' stop while the regime is STORM" in got[0]


def test_no_warning_without_a_suspending_regime():
    assert not any("stop while the regime" in w for w in _warnings(DUTY))
    tail = REGIMES.replace("suspended: [C]", "suspended: []")
    assert not any("stop while the regime" in w for w in _warnings(DUTY, tail))


LIFECYCLE = """\
lifecycle:
  states: [Open, Closed]
  initial: Open
  terminal: [Closed]
  transitions:
    - { id: close, from: Open, to: Closed, on: "D -> R : close" }
"""


def test_obligation_outlasts_the_instance():
    body = LIFECYCLE + """\
norms:
  - {id: close_in_time, kind: obligation, bearer: D, trigger: "D -> R : open",
     content: "D -> R : close", deadline: 30min}
  - {id: notify, kind: obligation, bearer: D, trigger: "D -> R : open",
     content: "D -> A : notice", deadline: 3d}
  - {id: quick, kind: obligation, bearer: D, trigger: "D -> R : open",
     content: "D -> A : ping", deadline: 10min}
"""
    got = [w for w in _warnings(body) if "terminal state" in w]
    assert len(got) == 1
    assert ("'notify' of contract 'C' has a deadline of 3d, longer than the 30min of "
            "'close_in_time', whose content moves the instance to the terminal state "
            "Closed") in got[0]


def test_obligation_triggered_by_the_end():
    body = LIFECYCLE + """\
norms:
  - {id: after_close, kind: obligation, bearer: D, trigger: "D ->  R : close",
     content: "D -> A : summary", deadline: 1d}
"""
    got = [w for w in _warnings(body) if "terminal state" in w]
    assert len(got) == 1 and "discharged there and never judged" in got[0]


POWER = """\
counts_as:
  - { when: "R -> A : certificate", creates: registered }
norms:
  - {id: register, kind: power, bearer: D, content: registered,
     effects: {activate: [may_use]}}
  - {id: may_use, kind: permission, bearer: A, content: "A -> D : use"}
"""


def test_power_performed_only_by_others():
    got = [w for w in _warnings(POWER) if "never takes effect" in w]
    assert len(got) == 1
    assert "counts_as creates only from messages sent by R, not by its bearer 'D'" in got[0]


def test_power_performed_by_its_bearer():
    assert not any("never takes effect" in w
                   for w in _warnings(POWER.replace('"R -> A', '"D -> A')))
    # a second route through the bearer: no warning
    two = POWER.replace("counts_as:\n", "counts_as:\n  - { when: \"D -> A : cert\", "
                                        "creates: registered }\n")
    assert not any("never takes effect" in w for w in _warnings(two))


def test_example_designed_with_the_flaw_is_warned():
    result = type_check(parse_file(EXAMPLES / "norms_check_conflict.cadl"))
    assert any("The power 'audit'" in str(w) and "never takes effect" in str(w)
               for w in result.warnings)
