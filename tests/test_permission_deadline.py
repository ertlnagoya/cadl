"""A permission with a deadline (N-4, F.5): it lapses at the first
observation after the deadline, which is measured on its active time."""

from __future__ import annotations

import json
import random
import subprocess
import textwrap

import pytest

from cadl.agents_runtime import parse_run_trace, run as run_boundary
from cadl.codegen import generate
from cadl.codegen.opa.norms_monitor_rego import generate_norms_monitor_rego, monitor_package
from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol, monitor_name
from cadl.norms_check import build_model
from cadl.norms_eval import evaluate, parse_trace
from cadl.parser import parse
from cadl.type_checker import type_check

from tests import norms_targets_support as S

needs_opa = pytest.mark.skipif(S.opa_binary() is None, reason="the opa binary is not on PATH")
needs_evm = pytest.mark.skipif(S.solc_binary() is None or S.evm_python() is None,
                               reason="no solc or no EVM (CADL_EVM_PYTHON)")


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


def _traces(seed, count):
    rng = random.Random(seed)
    names = [("D", "R[1]", "issue"), ("D", "R[1]", "pause"), ("D", "R[1]", "go"),
             ("R[1]", "D", "use")]
    out = []
    for _ in range(count):
        lines, t = [{"t": 0, "bindings": {"i": 1}}], 0
        for _ in range(rng.randint(3, 9)):
            t += rng.choice([1, 2, 3.5, 5, 8])
            obs = {"t": t}
            if rng.random() < 0.7:
                obs["messages"] = [msg(*rng.choice(names))]
            lines.append(obs)
        if rng.random() < 0.5:
            lines.append({"t": t + 1, "end": True})
        out.append([json.dumps(x) for x in lines])
    return out


@needs_opa
def test_opa_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(MAY + PAUSE)
    traces = _traces(3, 40)
    refs = [S.reference(sos, lines) for lines in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]),
                    monitor_package("C"), traces, refs, tmp_path)
    assert S.compare(refs, got) == []
    # the lapse happens in some of them
    assert any(h["state"] == "discharged" and h["t"] not in (0,)
               for r in (evaluate(sos, parse_trace(x)) for x in traces)
               for n in r["norms"] if n["id"] == "may_use" for h in n["history"])


@needs_evm
def test_solidity_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(MAY + PAUSE)
    c = sos.contracts[0]
    traces = _traces(5, 12)
    refs = [S.reference(sos, lines) for lines in traces]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, c), monitor_name(c.id),
                                  tmp_path)
    runs = [S.sol_run(lines, r.get("quantities", [])) for lines, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path)
    got = S.sol_results(raw, runs, [n.id for n in c.norms])
    assert S.compare(refs, got) == []


@needs_evm
def test_solidity_shared_model_agrees_with_norms_eval(tmp_path):
    from tests.test_norms_monitor_shared import _evm_shared
    sos = make_sos(MAY + PAUSE)
    refs, got = _evm_shared(sos, _traces(5, 12), tmp_path)
    assert S.compare(refs, got) == []


REPORT = """
- id: report
  kind: obligation
  bearer: "R[i]"
  trigger: "D -> R[i] : issue"
  deadline: 6s
  content: "R[i] -> D : done"
"""


def _differential(m, seed, **kw):
    from cadl.norms_check import PrismModel, compare_path, evaluate_path, random_paths
    pm = PrismModel(m.prism_text(), {"early_end": True})
    paths = (random_paths(m.tr, 80, seed=seed, p_message=0.5, p_end=0.0, full_length=True,
                          **kw)
             + random_paths(m.tr, 80, seed=seed + 1, p_message=0.5, p_end=0.02, **kw))
    lapses = 0
    for p in paths:
        assert not compare_path(m, pm, p), p
        r = evaluate_path(m.tr, p)
        lapses += sum(1 for n in r["norms"] for h in n["history"]
                      if "passed" in h["reason"] and n["id"].startswith("may_use"))
    return lapses


def test_norms_check_models_the_lapse():
    # an obligation with a longer deadline makes the paths long enough
    sos = make_sos((MAY + PAUSE).replace("deadline: 10s", "deadline: 2s") + REPORT)
    model = build_model(sos, "C", bindings=["i=1"])
    assert "el_" in model.prism_text()
    assert _differential(model, 21) > 0

# --- the versions of a run (K.11, F.6) ---------------------------------------------

def _version(norms: str, version: int) -> object:
    """make_sos with the amendment extension: version 2 takes effect at
    period 2 and switches every instance."""
    amend = ('  amendment:\n    transitional: { default: switch }\n' if version == 1 else
             '  amendment:\n    previous: "1"\n    effective: { period: 2 }\n'
             '    transitional: { default: switch }\n')
    src = (
        "sos:\n  name: T\n" f'  version: "{version}"\n'
        "  extensions:\n    - norms: 0.1\n    - amendment: 0.1\n" + amend +
        "  actors:\n    - {id: D, role: d}\n    - {id: \"R[1..2]\", role: r}\n"
        "  contracts:\n    - id: C\n      parties: [D, \"R[i]\"]\n"
        "      norms:\n" + textwrap.indent(textwrap.dedent(norms), "        "))
    return parse(src)


def _version_traces(seed, count):
    rng = random.Random(seed)
    out = []
    for lines in _traces(seed, count):
        recs = [json.loads(x) for x in lines]
        k = rng.randrange(1, len(recs))
        for j in range(k, len(recs)):
            recs[j]["version"] = "2"
        out.append([json.dumps(r) for r in recs])
    return out


SHORT = (MAY + PAUSE).replace("deadline: 10s", "deadline: 4s")
SHIFT = (MAY + PAUSE).replace(
    "  content: \"R[i] -> D : use\"",
    "  content: \"R[i] -> D : use\"\n  on_amendment: { transform: may_use2 }", 1) + """
- id: may_use2
  kind: permission
  bearer: "R[i]"
  deadline: 6s
  content: "R[i] -> D : use"
"""


@pytest.mark.parametrize("second", [SHORT, SHIFT], ids=["shorter", "transform"])
def test_versions_python_reference_discharges_on_amendment(second):
    soses = [_version(MAY + PAUSE, 1), _version(second, 2)]
    assert all(type_check(s).ok for s in soses), [e.message for s in soses
                                                   for e in type_check(s).errors]


@needs_opa
@pytest.mark.parametrize("second", [SHORT, SHIFT], ids=["shorter", "transform"])
def test_opa_versions_agree_with_norms_eval(second, tmp_path):
    from cadl.codegen.opa.norms_monitor_rego import generate_norms_monitor_rego_versions
    soses = [_version(MAY + PAUSE, 1), _version(second, 2)]
    traces = _version_traces(7, 30)
    refs = [S.reference_versions(soses, t) for t in traces]
    text = generate_norms_monitor_rego_versions(soses[0], soses[0].contracts[0], soses[1:])
    got = S.run_opa(text, monitor_package("C"), traces, refs, tmp_path)
    assert S.compare_versions(refs, got) == []
    assert any("carry_over" in r.get("effects", []) or "transform" in r.get("effects", [])
               for r in refs)


@needs_evm
@pytest.mark.parametrize("second", [SHORT, SHIFT], ids=["shorter", "transform"])
def test_solidity_versions_agree_with_norms_eval(second, tmp_path):
    from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol_versions
    from tests import versions_targets_support as V
    soses = [_version(MAY + PAUSE, 1), _version(second, 2)]
    traces = _version_traces(9, 10)
    refs = [S.reference_versions(soses, t) for t in traces]
    c = soses[0].contracts[0]
    compiled = S.compile_solidity(generate_norms_monitor_sol_versions(soses[0], c, soses[1:]),
                                  monitor_name(c.id), tmp_path)
    runs = [V.sol_run_versions(t, r.get("quantities", [])) for t, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path,
                    ctor_args=2, ids=True)
    assert S.compare_versions(refs, V.sol_results_versions(raw, runs)) == []
    # the shared form (--shared-model) gives the same
    from tests.test_norms_monitor_shared import _shared_versions_compiled
    compiled, shared = _shared_versions_compiled(soses, tmp_path / "shared")
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path / "shared",
                    ctor_args=2, ids=True, shared=shared)
    assert S.compare_versions(refs, V.sol_results_versions(raw, runs)) == []


def test_norms_check_versions_model_the_lapse():
    first = (MAY + PAUSE).replace("deadline: 10s", "deadline: 4s") + REPORT
    second = first.replace("deadline: 4s", "deadline: 2s")
    v1, v2 = _version(first, 1), _version(second, 2)
    model = build_model(v1, "C", bindings={"i": 1}, versions=[("v2.cadl", v2)])
    assert _differential(model, 23, p_amend=0.3) > 0
