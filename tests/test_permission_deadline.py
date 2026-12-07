"""A permission with a deadline (N-4, F.5): it lapses at the first
observation after the deadline, which is measured on its active time."""

from __future__ import annotations

import json
import subprocess
import textwrap

import pytest

from cadl.agents_runtime import parse_run_trace, run as run_boundary
from cadl.codegen import generate, norms_monitors
from cadl.norms_check import build_model
from cadl.norms_eval import evaluate, parse_trace
from cadl.parser import parse
from cadl.type_checker import type_check


def make_sos(norms: str, agents: bool = False):
    ext = "    - norms: 0.1\n" + ("    - agents: 0.1\n" if agents else "")
    agent_d = ", agent: { kind: tool_server, tools: [issue, use, pause, go] }" if agents else ""
    agent_r = ", agent: { kind: llm_agent }" if agents else ""
    enforce = "      enforcement: { default: deny }\n" if agents else ""
    src = (
        "sos:\n  name: T\n  extensions:\n" + ext +
        "  actors:\n"
        f"    - {{id: D, role: d{agent_d}}}\n"
        f"    - {{id: \"R[1..2]\", role: r{agent_r}}}\n"
        "  contracts:\n"
        "    - id: C\n"
        "      parties: [D, \"R[i]\"]\n" + enforce +
        "      norms:\n" + textwrap.indent(textwrap.dedent(norms), "        "))
    return parse(src)


MAY = """
- id: may_use
  kind: permission
  bearer: "R[i]"
  trigger: "D -> R[i] : issue"
  deadline: 10s
  content: "R[i] -> D : use"
"""

PAUSE = """
- id: pause
  kind: power
  bearer: D
  content: "D -> R[i] : pause"
  effects: { suspend: [may_use] }
- id: go
  kind: power
  bearer: D
  content: "D -> R[i] : go"
  effects: { resume: [may_use] }
"""


def msg(sender, receiver, name):
    return {"from": sender, "to": receiver, "name": name}


def run(norms, observations, versions=None):
    obs = [dict(o) for o in observations]
    obs[0].setdefault("bindings", {"i": 1})
    new = {k: make_sos(v) for k, v in (versions or {}).items()}
    return evaluate(make_sos(norms), parse_trace(json.dumps(o) for o in obs), versions=new)


def states(result, nid):
    n = next(n for n in result["norms"] if n["id"] == nid)
    return [(h["t"], h["state"]) for h in n["history"]], n["reason"]


ISSUE = {"t": 1, "messages": [msg("D", "R[1]", "issue")]}


def test_check_accepts_a_deadline_on_a_permission_and_not_on_a_power():
    assert type_check(make_sos(MAY)).ok
    bad = type_check(make_sos(PAUSE.replace("  effects: { suspend", "  deadline: 5s\n  effects: { suspend")))
    assert any("power and cannot have a deadline (N-4)" in e.message for e in bad.errors)


def test_the_permission_lapses_after_the_deadline():
    r = run(MAY, [{"t": 0}, ISSUE, {"t": 11}, {"t": 11.5}])
    hist, reason = states(r, "may_use")
    # at exactly the deadline it is still in force
    assert hist == [(1, "active"), (11.5, "discharged")]
    assert reason == "deadline of 10s passed at t=11"
    assert r["violations"] == []


def test_the_permission_ends_normally_before_the_deadline():
    r = run(MAY, [{"t": 0}, ISSUE, {"t": 5}, {"t": 6, "end": True}])
    assert states(r, "may_use")[0] == [(1, "active"), (6, "discharged")]


def test_suspended_time_does_not_count():
    r = run(MAY + PAUSE, [{"t": 0}, ISSUE,
                          {"t": 3, "messages": [msg("D", "R[1]", "pause")]},
                          {"t": 20, "messages": [msg("D", "R[1]", "go")]},
                          {"t": 26}, {"t": 28.5}])
    hist, reason = states(r, "may_use")
    # 2s before the suspension, 8s after: the deadline passes at t=28
    assert hist == [(1, "active"), (3, "suspended"), (20, "active"), (28.5, "discharged")]
    assert reason == "deadline of 10s passed at t=28"


def test_an_amendment_with_a_shorter_deadline_ends_it():
    r = run(MAY, [{"t": 0}, ISSUE, {"t": 8, "amend": "v2"}, {"t": 9}],
            versions={"v2": MAY.replace("10s", "5s")})
    effect = next(e for e in r["amendments"][0]["effects"] if e["norm"] == "may_use")
    assert (effect["effect"], effect["to_state"]) == ("carry_over", "discharged")
    assert "the permission has lapsed" in effect["reason"]


# --- the boundary -------------------------------------------------------------------

BOUNDARY = MAY + """
- id: may_issue
  kind: permission
  bearer: D
  content: "D -> R[i] : issue"
"""


def test_the_boundary_denies_after_the_deadline_without_another_observation():
    sos = make_sos(BOUNDARY, agents=True)
    assert type_check(sos).ok
    lines = [{"t": 0, "instances": [{"contract": "C", "instance": "a", "bindings": {"i": 1}}]},
             {"t": 1, "messages": [msg("D", "R[1]", "issue")]},
             {"t": 5, "messages": [msg("R[1]", "D", "use")]},
             {"t": 11, "messages": [msg("R[1]", "D", "use")]},
             {"t": 11.5, "messages": [msg("R[1]", "D", "use")]}]
    r = run_boundary(sos, parse_run_trace(json.dumps(x) for x in lines))
    got = [(s["time"], s["result"]["decision"]) for s in r["steps"]]
    assert got == [(1, "allow"), (5, "allow"), (11, "allow"), (11.5, "deny")]
    # the in-force flag of the policy input is taken at the time of the message
    assert r["steps"][3]["input"]["instances"][0]["in_force"]["may_use"] is False


# --- monitors and norms-check -------------------------------------------------------

def test_python_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(MAY)
    generate(sos, tmp_path, target="python")
    obs = [{"t": 0, "bindings": {"i": 1}}, ISSUE, {"t": 11.5}]
    trace = tmp_path / "t.jsonl"
    trace.write_text("\n".join(json.dumps(o) for o in obs) + "\n")
    monitor = next(tmp_path.rglob("norms_monitor.py"))
    out = subprocess.run(["python3", str(monitor), str(trace), "--format", "json"],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode != 2, out.stderr
    got = json.loads(out.stdout)
    want = evaluate(sos, parse_trace(trace.read_text().splitlines()), "C")
    assert [(n["id"], n["state"], n["reason"]) for n in got["norms"]] == \
        [(n["id"], n["state"], n["reason"]) for n in want["norms"]]


@pytest.mark.parametrize("target", ["opa", "solidity"])
def test_ir_monitors_leave_out_the_contract(target):
    (entry,) = norms_monitors(make_sos(MAY), target)
    assert entry["text"] is None
    assert any("a permission with a deadline" in r for r in entry["reasons"])


def test_norms_check_translates_the_contract():
    # a permission has no clock in the model: whether it can be activated
    # does not depend on its deadline
    model = build_model(make_sos(MAY), "C", bindings=["i=1"])
    assert model is not None
