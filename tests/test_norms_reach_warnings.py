"""Warnings N-17 to N-19 of `cadl check`: norms that a run may leave
without the verdict their author expects (a deadline that stops while the
contract is out of force, an obligation that the end of the instance
settles, a power that its holder never exercises)."""

from __future__ import annotations

import textwrap
from pathlib import Path

from cadl.parser import parse, parse_file
from cadl.type_checker import type_check

EXAMPLES = Path(__file__).parent.parent / "examples"


def _warnings(text: str, rule: str) -> list[str]:
    res = type_check(parse(textwrap.dedent(text)))
    assert res.ok, res.errors
    return [str(w) for w in res.warnings if f"({rule})" in str(w)]


ACTORS = """\
sos:
  name: Demo
  type: Collaborative
  extensions:
    - norms: 0.1
  actors:
    - id: EDGE
      role: edge
    - id: LEDGER
      role: ledger
    - id: SUBJECT
      role: subject
    - id: PLATFORM
      role: platform
"""

# --- N-17 --------------------------------------------------------------------------

REGIMES = ACTORS + """\
  contracts:
    - id: ACCESS
      parties: [EDGE, SUBJECT]
      norms:
        - id: review
          kind: obligation
          bearer: EDGE
          trigger: "EDGE -> SUBJECT : raw_video"
          content: "EDGE -> SUBJECT : review"
          deadline: 24h
    - id: ALWAYS
      parties: [EDGE, SUBJECT]
      norms:
        - id: review
          kind: obligation
          bearer: EDGE
          trigger: "EDGE -> SUBJECT : raw_video"
          content: "EDGE -> SUBJECT : review"
          deadline: 24h
  transitions:
    - from: NORMAL
      to: EMERGENCY
      condition: "alarm == true"
    - from: EMERGENCY
      to: NORMAL
      condition: "alarm == false"
  regimes:
    NORMAL:
      contracts: { suspended: [ACCESS] }
"""


def test_n17_deadline_in_a_contract_that_a_regime_suspends():
    got = _warnings(REGIMES, "N-17")
    assert len(got) == 1, got
    assert "'review' of contract 'ACCESS'" in got[0] and "NORMAL" in got[0]


def test_n17_not_for_a_contract_in_force_in_every_regime():
    text = REGIMES.replace("contracts: { suspended: [ACCESS] }", "contracts: { suspended: [] }")
    assert _warnings(text, "N-17") == []


def _postpone(resume: bool) -> str:
    text = ACTORS + """\
  contracts:
    - id: CASE
      parties: [EDGE, LEDGER]
      norms:
        - id: review
          kind: obligation
          bearer: EDGE
          trigger: "LEDGER -> EDGE : request"
          content: "EDGE -> LEDGER : review"
          deadline: 24h
        - id: postpone
          kind: power
          bearer: LEDGER
          content: "LEDGER -> EDGE : postpone"
          effects:
            suspend: [review]
"""
    if resume:
        text += """\
        - id: go_on
          kind: power
          bearer: LEDGER
          content: "LEDGER -> EDGE : go_on"
          effects:
            resume: [review]
"""
    return text


def test_n17_a_duty_suspended_and_never_resumed():
    got = _warnings(_postpone(False), "N-17")
    assert len(got) == 1, got
    assert "'review'" in got[0] and "'postpone'" in got[0] and "no power resumes it" in got[0]


def test_n17_not_when_a_power_resumes_it():
    assert _warnings(_postpone(True), "N-17") == []


def test_n17_not_when_until_or_a_power_can_end_it():
    text = _postpone(False).replace(
        'trigger: "LEDGER -> EDGE : request"',
        'trigger: "LEDGER -> EDGE : request"\n          until: "LEDGER -> EDGE : drop"')
    assert _warnings(text, "N-17") == []
    text = _postpone(False) + """\
        - id: close
          kind: power
          bearer: LEDGER
          content: "LEDGER -> EDGE : close"
          effects:
            discharge: [review]
"""
    assert _warnings(text, "N-17") == []


# --- N-18 --------------------------------------------------------------------------

def _lifecycle(notice_deadline: str, notice_content: str = '"EDGE -> SUBJECT : notice"') -> str:
    return ACTORS + f"""\
  contracts:
    - id: DISCLOSURE
      parties: [EDGE, LEDGER, SUBJECT]
      lifecycle:
        states: [Requested, Decided, Anchored]
        initial: Requested
        terminal: [Anchored]
        transitions:
          - {{ id: decide, from: Requested, to: Decided, on: "EDGE -> SUBJECT : decision" }}
          - {{ id: anchor, from: Decided, to: Anchored, on: "EDGE -> LEDGER : anchor" }}
      norms:
        - id: anchor_in_time
          kind: obligation
          bearer: EDGE
          trigger: "EDGE -> SUBJECT : decision"
          content: "EDGE -> LEDGER : anchor"
          deadline: 3600s
        - id: notify
          kind: obligation
          bearer: EDGE
          trigger: "EDGE -> SUBJECT : decision"
          content: {notice_content}
          deadline: {notice_deadline}
"""


def test_n18_obligation_that_outlives_the_instance():
    got = _warnings(_lifecycle("72h"), "N-18")
    assert len(got) == 1, got
    assert "'notify'" in got[0] and "'anchor_in_time'" in got[0] and "Anchored" in got[0]


def test_n18_not_when_the_deadline_is_shorter():
    assert _warnings(_lifecycle("600s"), "N-18") == []


def test_n18_not_when_its_content_is_needed_to_reach_the_end():
    # the decision must come before the anchor ends the instance
    assert _warnings(_lifecycle("72h", '"EDGE -> SUBJECT : decision"'), "N-18") == []


def test_n18_not_for_the_robot_delivery_examples():
    # the instance ends by a predicate that no obligation drives
    for name in ("norms_robot_delivery.cadl", "norms_amendment_v2.cadl"):
        res = type_check(parse_file(str(EXAMPLES / name)))
        assert not [w for w in res.warnings if "(N-18)" in str(w)], name


def _by_violation(reparation: bool) -> str:
    rep = "reparation: flag, " if reparation else ""
    return ACTORS + f"""\
  contracts:
    - id: DUTIES
      parties: [EDGE, LEDGER, SUBJECT]
      lifecycle:
        states: [Open, Violated]
        initial: Open
        terminal: [Violated]
        transitions:
          - {{ id: close, from: Open, to: Violated, on: "EDGE -> LEDGER : close" }}
      norms:
        - id: anchor_in_time
          kind: obligation
          bearer: EDGE
          trigger: "EDGE -> SUBJECT : decision"
          content: "EDGE -> LEDGER : anchor"
          deadline: 3600s
          on_violation: {{ {rep}severity: Major }}
        - id: flag
          kind: obligation
          bearer: EDGE
          content: "EDGE -> LEDGER : stall"
          deadline: 60s
        - id: no_pixels
          kind: prohibition
          bearer: EDGE
          content: "EDGE -> SUBJECT : pixels"
          on_violation: {{ severity: Critical, transition: Violated }}
"""


def test_n18_a_violation_that_ends_the_instance():
    # the case of the combo constraints study: a violation of no_pixels
    # moves the instance to Violated and discharges anchor_in_time
    got = [w for w in _warnings(_by_violation(False), "N-18") if "on_violation" in w]
    assert len(got) == 2, got
    assert any("'anchor_in_time'" in w and "'no_pixels'" in w for w in got)
    assert any("'flag'" in w and "'no_pixels'" in w for w in got)


def test_n18_not_for_a_reparation():
    # a reparation is active only once the obligation is settled
    rows = _by_violation(True).replace(
        "          deadline: 60s\n",
        "          deadline: 60s\n          on_violation: { severity: Major, transition: Violated }\n")
    got = [w for w in _warnings(rows, "N-18") if "on_violation" in w]
    assert not any("'anchor_in_time'" in w and "'flag'" in w for w in got), got
    assert any("'flag'" in w and "'no_pixels'" in w for w in got)


# --- N-19 --------------------------------------------------------------------------

def _power(sender: str) -> str:
    return ACTORS + f"""\
  contracts:
    - id: CONSENT
      parties: [SUBJECT, PLATFORM, EDGE]
      counts_as:
        - when: "{sender} -> EDGE : consent_revocation"
          creates: consent_revoked
      norms:
        - id: may_disclose
          kind: permission
          bearer: EDGE
          content: "EDGE -> PLATFORM : pixels"
        - id: revoke
          kind: power
          bearer: SUBJECT
          content: consent_revoked
          effects:
            suspend: [may_disclose]
"""


def test_n19_power_whose_act_another_actor_performs():
    got = _warnings(_power("PLATFORM"), "N-19")
    assert len(got) == 1, got
    assert "'revoke'" in got[0] and "PLATFORM" in got[0]


def test_n19_not_when_the_holder_sends_the_message():
    assert _warnings(_power("SUBJECT"), "N-19") == []


def test_n19_finds_the_planted_error_of_the_example():
    res = type_check(parse_file(str(EXAMPLES / "norms_check_conflict.cadl")))
    got = [str(w) for w in res.warnings if "(N-19)" in str(w)]
    assert len(got) == 1 and "'audit'" in got[0], res.warnings


# --- N-12 across contracts --------------------------------------------------------

def _cross(regimes: str = "") -> str:
    return ACTORS + """\
  contracts:
    - id: QUOTA
      parties: [EDGE, SUBJECT]
      norms:
        - id: pixel_quota
          kind: prohibition
          bearer: EDGE
          content: "EDGE -> SUBJECT : pixels"
    - id: QUOTA_PERMIT
      parties: [EDGE, SUBJECT]
      norms:
        - id: may_exceed
          kind: permission
          bearer: EDGE
          content: "EDGE -> SUBJECT : pixels"
""" + regimes


def test_n12_across_contracts():
    got = [w for w in _warnings(_cross(), "N-12") if "may conflict" in w]
    assert len(got) == 1, got
    assert "'may_exceed' of contract 'QUOTA_PERMIT'" in got[0] and "'pixel_quota'" in got[0]


def test_n12_not_for_contracts_never_in_force_together():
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
          contracts: { suspended: [QUOTA_PERMIT] }
        EMERGENCY:
          contracts: { suspended: [QUOTA] }
    """), "  ")
    assert _warnings(_cross(regimes), "N-12") == []
