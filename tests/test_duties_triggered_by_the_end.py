"""`cadl check` warns about an obligation with a deadline whose trigger is
the event that moves the instance to a terminal state (cadl 0.3.55): the
instance ends at the observation that activates it, so it is discharged
there and never judged (found by the IW3IP studies)."""

from __future__ import annotations

import textwrap

from cadl.parser import parse
from cadl.type_checker import type_check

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
      lifecycle:
        states: [Open, Closed]
        initial: Open
        terminal: [Closed]
        transitions:
          - { id: close, from: Open, to: Closed, on: "D -> R : close" }
"""


def _warnings(norms: str) -> list[str]:
    result = type_check(parse(HEAD + textwrap.indent("norms:\n" + norms, "      ")))
    assert result.ok, result.errors
    return [str(w) for w in result.warnings if "never judged" in str(w)]


def test_triggered_by_the_closing_event():
    got = _warnings("""\
  - {id: after_close, kind: obligation, bearer: D, trigger: "D ->  R : close",
     content: "D -> A : summary", deadline: 24h}
""")
    assert len(got) == 1
    assert ("'after_close' of contract 'C' is triggered by 'D -> R : close', which also "
            "moves the instance to the terminal state Closed") in got[0]


def test_another_trigger_or_no_deadline():
    assert _warnings("""\
  - {id: on_open, kind: obligation, bearer: D, trigger: "D -> R : open",
     content: "D -> A : summary", deadline: 24h}
""") == []
    assert _warnings("""\
  - {id: no_deadline, kind: obligation, bearer: D, trigger: "D -> R : close",
     content: "D -> A : summary"}
""") == []
