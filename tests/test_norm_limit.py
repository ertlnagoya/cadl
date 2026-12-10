"""`limit: n` on a permission or a prohibition (N-20, F.5): each occurrence
of the content counts; a permission is discharged at the n-th, a
prohibition is violated at the (n+1)-th."""

from __future__ import annotations

import json
import random
import subprocess
import textwrap

import pytest

from cadl.agents import build_policy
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


MIXED = MAY + QUOTA.replace("limit: 2", "limit: 2\n  deadline: 9s") + """
- id: pause
  kind: power
  bearer: D
  content: "D -> R[i] : pause"
  effects: { suspend: [quota, may_use] }
- id: go
  kind: power
  bearer: D
  content: "D -> R[i] : go"
  effects: { resume: [quota, may_use] }
"""


def _traces(seed, count):
    rng = random.Random(seed)
    names = [("D", "R[1]", "issue"), ("D", "R[1]", "pause"), ("D", "R[1]", "go"),
             ("R[1]", "D", "use"), ("R[1]", "D", "use"), ("R[2]", "D", "use")]
    out = []
    for _ in range(count):
        lines, t = [{"t": 0, "bindings": {"i": 1}}], 0
        for _ in range(rng.randint(3, 9)):
            t += rng.choice([1, 2, 3.5, 5])
            obs = {"t": t}
            if rng.random() < 0.8:
                obs["messages"] = [msg(*rng.choice(names)) for _ in range(rng.choice([1, 1, 2]))]
            lines.append(obs)
        if rng.random() < 0.5:
            lines.append({"t": t + 1, "end": True})
        out.append([json.dumps(x) for x in lines])
    return out


def _seen(sos, traces):
    out = set()
    for lines in traces:
        for n in evaluate(sos, parse_trace(lines))["norms"]:
            out.add((n["id"], n["state"]))
    return out


@needs_opa
def test_opa_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(MIXED)
    traces = _traces(3, 50)
    refs = [S.reference(sos, lines) for lines in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]),
                    monitor_package("C"), traces, refs, tmp_path)
    assert S.compare(refs, got) == []
    assert {("quota", "violated"), ("quota", "fulfilled"),
            ("may_use", "discharged")} <= _seen(sos, traces)


@needs_evm
def test_solidity_monitor_agrees_with_norms_eval(tmp_path):
    sos = make_sos(MIXED)
    c = sos.contracts[0]
    traces = _traces(5, 12)
    refs = [S.reference(sos, lines) for lines in traces]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, c), monitor_name(c.id),
                                  tmp_path)
    runs = [S.sol_run(lines, r.get("quantities", [])) for lines, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path)
    got = S.sol_results(raw, runs, [n.id for n in c.norms])
    assert S.compare(refs, got) == []


def _differential(m, seed, **kw):
    from cadl.norms_check import PrismModel, compare_path, evaluate_path, random_paths
    pm = PrismModel(m.prism_text(), {"early_end": True})
    paths = (random_paths(m.tr, 60, seed=seed, p_message=0.6, **kw)
             + random_paths(m.tr, 30, seed=seed + 1, p_message=0.4, full_length=True, **kw))
    seen = set()
    for p in paths:
        assert not compare_path(m, pm, p), p
        for n in evaluate_path(m.tr, p)["norms"]:
            seen.add((n["id"], n["state"]))
    return seen


def test_norms_check_translates_a_quota():
    model = build_model(make_sos(MIXED), "C", bindings=["i=1"])
    status = {n.id: (n.status, n.reason) for n in model.tr.norms}
    assert status["quota"][0] == "model" and status["may_use"][0] == "model"
    assert "ct_" in model.prism_text()
    assert ("quota", "fulfilled") in _differential(model, 41)
    # without the window the occurrence beyond the limit is reached
    model = build_model(make_sos(MIXED.replace("limit: 2\n  deadline: 9s", "limit: 2")),
                        "C", bindings=["i=1"])
    assert {("quota", "violated"), ("may_use", "discharged")} <= _differential(model, 42)


def test_norms_check_counts_institutional_events():
    sos = make_sos(MIXED.replace('content: "R[i] -> D : use"', "content: used")
                   .replace("limit: 2\n  deadline: 9s", "limit: 1"), rules=EVENT_RULES)
    model = build_model(sos, "C", bindings=["i=1"])
    assert ("quota", "violated") in _differential(model, 43)


def test_norms_check_versions_keep_the_count():
    v1, v2 = _version(MIXED, 1), _version(TIGHTER, 2)
    model = build_model(v1, "C", bindings={"i": 1}, versions=[("v2.cadl", v2)])
    seen = _differential(model, 45, p_amend=0.3)
    assert ("quota", "violated") in seen


EVENT_RULES = """
counts_as:
  - when: "R[i] -> D : use"
    creates: used
"""


@needs_opa
def test_opa_monitor_counts_institutional_events(tmp_path):
    sos = make_sos(MIXED.replace('content: "R[i] -> D : use"', "content: used")
                   .replace("limit: 2\n  deadline: 9s", "limit: 1"), rules=EVENT_RULES)
    assert type_check(sos).ok
    traces = _traces(4, 30)
    refs = [S.reference(sos, lines) for lines in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]),
                    monitor_package("C"), traces, refs, tmp_path)
    assert S.compare(refs, got) == []
    assert ("quota", "violated") in _seen(sos, traces)


# --- the versions of a run (K.11, F.6): an amendment keeps the count ---------------

def _version(norms: str, version: int) -> object:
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


TIGHTER = MIXED.replace("limit: 2\n  deadline: 9s", "limit: 1\n  deadline: 9s").replace(
    "  limit: 2\n  content: \"R[i] -> D : use\"", "  limit: 3\n  content: \"R[i] -> D : use\"")


@needs_opa
def test_opa_versions_keep_the_count(tmp_path):
    from cadl.codegen.opa.norms_monitor_rego import generate_norms_monitor_rego_versions
    soses = [_version(MIXED, 1), _version(TIGHTER, 2)]
    assert all(type_check(x).ok for x in soses)
    traces = _version_traces(6, 30)
    refs = [S.reference_versions(soses, t) for t in traces]
    text = generate_norms_monitor_rego_versions(soses[0], soses[0].contracts[0], soses[1:])
    got = S.run_opa(text, monitor_package("C"), traces, refs, tmp_path)
    assert S.compare_versions(refs, got) == []


@needs_evm
def test_solidity_versions_keep_the_count(tmp_path):
    from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol_versions
    from tests import versions_targets_support as V
    soses = [_version(MIXED, 1), _version(TIGHTER, 2)]
    traces = _version_traces(8, 10)
    refs = [S.reference_versions(soses, t) for t in traces]
    c = soses[0].contracts[0]
    compiled = S.compile_solidity(generate_norms_monitor_sol_versions(soses[0], c, soses[1:]),
                                  monitor_name(c.id), tmp_path)
    runs = [V.sol_run_versions(t, r.get("quantities", [])) for t, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path,
                    ctor_args=2, ids=True)
    assert S.compare_versions(refs, V.sol_results_versions(raw, runs)) == []


def test_norms_check_notes_a_large_limit():
    small = build_model(make_sos(MIXED), "C", bindings=["i=1"])
    assert not any("multiplies the number of states" in x for x in small.tr.notes)
    big = build_model(make_sos(MIXED.replace("limit: 2", "limit: 9")), "C", bindings=["i=1"])
    assert any(x.startswith("quota: limit: 9 keeps a count from 0 to 10")
               and "by up to 11" in x for x in big.tr.notes), big.tr.notes


def test_shared_model_leaves_out_limit():
    from cadl.codegen import norms_monitors
    [r] = norms_monitors(make_sos(MIXED), "solidity", shared=True)
    assert r["text"] is None
    assert r["reasons"] == ["may_use: the shared model does not hold limit:; the monitor "
                            "per instance (--per-instance) evaluates it"]


# --- limit: and a deadline on a permission (#124) -----------------------------------

MAY_BY = MAY.replace("limit: 2", "limit: 2\n  deadline: 6s")


def test_a_permission_with_a_limit_lapses_at_its_deadline():
    r = run(MAY_BY, [{"t": 0}, {"t": 1, "messages": [msg("D", "R[1]", "issue")]},
                     use(2), {"t": 8}, use(9)])
    hist, reason = state(r, "may_use")
    assert hist == [(1, "active"), (8, "discharged")]
    assert reason.startswith("deadline of 6s passed")


def test_a_permission_with_a_deadline_is_discharged_at_the_limit():
    r = run(MAY_BY, [{"t": 0}, {"t": 1, "messages": [msg("D", "R[1]", "issue")]},
                     use(2), use(3)])
    assert state(r, "may_use") == ([(1, "active"), (3, "discharged")],
                                   "limit of 2 reached: content occurred 2 times")


MIXED_BY = MIXED.replace(MAY, MAY_BY)


@needs_opa
def test_opa_permission_with_a_limit_and_a_deadline(tmp_path):
    sos = make_sos(MIXED_BY)
    traces = _traces(7, 50)
    refs = [S.reference(sos, lines) for lines in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]),
                    monitor_package("C"), traces, refs, tmp_path)
    assert S.compare(refs, got) == []


@needs_evm
def test_solidity_permission_with_a_limit_and_a_deadline(tmp_path):
    sos = make_sos(MIXED_BY)
    c = sos.contracts[0]
    traces = _traces(9, 12)
    refs = [S.reference(sos, lines) for lines in traces]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, c), monitor_name(c.id),
                                  tmp_path)
    runs = [S.sol_run(lines, r.get("quantities", [])) for lines, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path)
    got = S.sol_results(raw, runs, [n.id for n in c.norms])
    assert S.compare(refs, got) == []


def test_norms_check_permission_with_a_limit_and_a_deadline():
    model = build_model(make_sos(MIXED_BY), "C", bindings=["i=1"])
    assert ("may_use", "discharged") in _differential(model, 11)
