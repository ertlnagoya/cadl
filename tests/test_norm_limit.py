"""`limit: n` on a permission or a prohibition (N-20, F.5): each occurrence
of the content counts; a permission is discharged at the n-th, a
prohibition is violated at the (n+1)-th."""

from __future__ import annotations

import json
import subprocess
import textwrap

import pytest

from cadl.agents import build_policy
from cadl.agents_runtime import parse_run_trace, run as run_boundary
from cadl.codegen import generate, norms_monitors
from cadl.norms_check import build_model
from cadl.norms_eval import evaluate, parse_trace
from cadl.parser import parse
from cadl.type_checker import type_check


def make_sos(norms: str, agents: bool = False, rules: str = ""):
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
        (textwrap.indent(textwrap.dedent(rules), "      ") if rules else "") +
        "      norms:\n" + textwrap.indent(textwrap.dedent(norms), "        "))
    return parse(src)


MAY = """
- id: may_use
  kind: permission
  bearer: "R[i]"
  trigger: "D -> R[i] : issue"
  limit: 2
  content: "R[i] -> D : use"
"""

QUOTA = """
- id: quota
  kind: prohibition
  bearer: "R[i]"
  limit: 2
  content: "R[i] -> D : use"
"""


def msg(sender, receiver, name):
    return {"from": sender, "to": receiver, "name": name}


def use(t, times=1):
    return {"t": t, "messages": [msg("R[1]", "D", "use")] * times}


def run(norms, observations, versions=None, rules=""):
    obs = [dict(o) for o in observations]
    obs[0].setdefault("bindings", {"i": 1})
    new = {k: make_sos(v, rules=rules) for k, v in (versions or {}).items()}
    return evaluate(make_sos(norms, rules=rules), parse_trace(json.dumps(o) for o in obs),
                    versions=new)


def state(result, nid):
    n = next(n for n in result["norms"] if n["id"] == nid)
    return [(h["t"], h["state"]) for h in n["history"]], n["reason"]


def errors(norms, rules=""):
    return [e.message for e in type_check(make_sos(norms, rules=rules)).errors]


# --- N-20 --------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["0", "-1", "2.5", "yes", '"two"'])
def test_n20_limit_is_an_integer_of_at_least_1(bad):
    assert any("is not an integer of at least 1 (N-20)" in e
               for e in errors(QUOTA.replace("limit: 2", f"limit: {bad}")))


def test_n20_only_permission_and_prohibition():
    duty = QUOTA.replace("kind: prohibition", "kind: obligation")
    assert any("obligation and cannot have a limit (N-20)" in e for e in errors(duty))


def test_n20_content_is_not_a_predicate():
    pred = QUOTA.replace('content: "R[i] -> D : use"', 'content: "R[i].speed > 3"')
    assert any("not a predicate (N-20)" in e for e in errors(pred))


def test_n20_an_institutional_event_is_counted():
    rules = """
    counts_as:
      - when: "R[i] -> D : use"
        creates: used
    """
    assert errors(QUOTA.replace('"R[i] -> D : use"', "used"), rules) == []
    r = run(QUOTA.replace('"R[i] -> D : use"', "used"), [{"t": 0}, use(1), use(2), use(3)],
            rules=rules)
    assert state(r, "quota")[0] == [(0, "active"), (3, "violated")]


def test_n12_and_n13_do_not_warn_about_a_quota():
    sos = make_sos("""
    - id: may_use
      kind: permission
      bearer: "R[i]"
      content: "R[i] -> D : use"
    - id: quota
      kind: prohibition
      bearer: "R[i]"
      trigger: "R[i] -> D : use"
      limit: 2
      content: "R[i] -> D : use"
    """)
    warnings = [w.message for w in type_check(sos).warnings]
    assert not any("N-12" in w or "N-13" in w for w in warnings), warnings


# --- norms-eval --------------------------------------------------------------------

def test_the_permission_is_discharged_at_the_nth_occurrence():
    r = run(MAY, [{"t": 0}, {"t": 1, "messages": [msg("D", "R[1]", "issue")]},
                  use(2), use(3), use(4)])
    assert state(r, "may_use") == ([(1, "active"), (3, "discharged")],
                                   "limit of 2 reached: content occurred 2 times")


def test_the_prohibition_is_violated_by_the_occurrence_beyond_the_limit():
    r = run(QUOTA, [{"t": 0}, use(1), use(2), use(3), use(4)])
    hist, reason = state(r, "quota")
    assert hist == [(0, "active"), (3, "violated")]
    assert reason.startswith("content occurred 3 times, more than the limit of 2")
    assert [v["t"] for v in r["violations"]] == [3]


def test_each_message_of_an_observation_counts():
    r = run(QUOTA, [{"t": 0}, use(1, times=3)])
    assert state(r, "quota")[0] == [(0, "active"), (1, "violated")]


def test_within_the_limit_the_prohibition_is_fulfilled_at_the_end():
    r = run(QUOTA, [{"t": 0}, use(1), use(2), {"t": 3, "end": True}])
    assert state(r, "quota") == ([(0, "active"), (3, "fulfilled")],
                                 "contract instance ended with the content 2 times, "
                                 "within the limit of 2")


def test_a_window_counts_only_inside_it():
    r = run(QUOTA.replace("limit: 2", "limit: 2\n  deadline: 5s"),
            [{"t": 0}, use(1), use(2), {"t": 6}, use(7)])
    hist, reason = state(r, "quota")
    assert hist == [(0, "active"), (6, "fulfilled")]
    assert "within the limit of 2" in reason


def test_occurrences_while_suspended_do_not_count():
    pause = """
    - id: pause
      kind: power
      bearer: D
      content: "D -> R[i] : pause"
      effects: { suspend: [quota] }
    - id: go
      kind: power
      bearer: D
      content: "D -> R[i] : go"
      effects: { resume: [quota] }
    """
    r = run(QUOTA + textwrap.dedent(pause), [{"t": 0}, use(1),
                            {"t": 2, "messages": [msg("D", "R[1]", "pause")]},
                            use(3), use(4),
                            {"t": 5, "messages": [msg("D", "R[1]", "go")]},
                            use(6), use(7)])
    assert state(r, "quota")[0] == [(0, "active"), (2, "suspended"), (5, "active"),
                                    (7, "violated")]


def test_an_amendment_keeps_the_count():
    r = run(QUOTA.replace("limit: 2", "limit: 5"), [{"t": 0}, use(1), use(2),
                                                  {"t": 3, "amend": "v2"}, use(4)],
            versions={"v2": QUOTA})
    assert state(r, "quota")[0] == [(0, "active"), (4, "violated")]


# --- the boundary ------------------------------------------------------------------

BOUNDARY = MAY + """
- id: may_issue
  kind: permission
  bearer: D
  content: "D -> R[i] : issue"
"""


def _decisions(sos, messages):
    lines = [{"t": 0, "instances": [{"contract": "C", "instance": "a", "bindings": {"i": 1}}]}]
    lines += [{"t": t, "messages": [m]} for t, m in messages]
    r = run_boundary(sos, parse_run_trace(json.dumps(x) for x in lines))
    return [s["result"]["decision"] for s in r["steps"]]


def test_the_boundary_denies_after_the_permission_is_used_up():
    sos = make_sos(BOUNDARY, agents=True)
    assert type_check(sos).ok
    got = _decisions(sos, [(1, msg("D", "R[1]", "issue"))]
                     + [(t, msg("R[1]", "D", "use")) for t in (2, 3, 4)])
    assert got == ["allow", "allow", "allow", "deny"]


def test_the_boundary_applies_a_quota_after_the_limit():
    sos = make_sos(textwrap.dedent("""
    - id: may_use
      kind: permission
      bearer: "R[i]"
      content: "R[i] -> D : use"
    """) + QUOTA, agents=True)
    assert type_check(sos).ok
    norms = {n["id"]: n for n in build_policy(sos)["contracts"][0]["norms"]}
    assert norms["quota"]["static"] is False
    got = _decisions(sos, [(t, msg("R[1]", "D", "use")) for t in (1, 2, 3, 4)])
    assert got == ["allow", "allow", "deny", "deny"]


# --- monitors and norms-check -------------------------------------------------------

def test_python_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(QUOTA)
    generate(sos, tmp_path, target="python")
    obs = [{"t": 0, "bindings": {"i": 1}}, use(1), use(2, times=2)]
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
    assert got["norms"][0]["state"] == "violated"


@pytest.mark.parametrize("target", ["opa", "solidity"])
def test_ir_monitors_leave_out_the_contract(target):
    (entry,) = norms_monitors(make_sos(QUOTA), target)
    assert entry["text"] is None
    assert any("limit:" in r for r in entry["reasons"])


def test_norms_check_does_not_translate_a_quota():
    model = build_model(make_sos(MAY + QUOTA), "C", bindings=["i=1"])
    status = {n.id: (n.status, n.reason) for n in model.tr.norms}
    assert status["quota"][0] == "untranslated" and "limit:" in status["quota"][1]
    assert status["may_use"][0] != "untranslated"
