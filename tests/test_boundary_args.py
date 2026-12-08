"""Arguments of a message event: named arguments (F.3) and their
comparison at the boundary (G.4), in cadl check, norms-eval, agents-decide,
agents-run, the MCP gateway message, and the agent-rego, agent-cedar and
python targets."""

from __future__ import annotations

import itertools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from cadl.agents import build_policy, decide
from cadl.agents_runtime import parse_run_trace, run
from cadl.codegen import generate
from cadl.norms_check import build_model
from cadl.norms_eval import evaluate, parse_trace
from cadl.parser import parse, parse_expr
from cadl.type_checker import type_check
from cadl.unparse import expr_to_source

SRC = """\
sos:
  name: ArgsDemo
  extensions:
    - norms: 0.1
    - agents: 0.1
  actors:
    - id: "HOLDER[1..2]"
      role: holder
      agent: { kind: llm_agent }
    - id: API
      role: dataset api
      agent: { kind: tool_server, tools: [ingest, read_data, list] }
  contracts:
    - id: TOKEN
      parties: ["HOLDER[i]", API]
      enforcement: { default: deny }
      norms:
        - id: may_ingest
          kind: permission
          bearer: "HOLDER[i]"
          content: "HOLDER[i] -> API : ingest(dataset = d)"
        - id: may_read
          kind: permission
          bearer: "HOLDER[i]"
          content: "HOLDER[i] -> API : read_data"
        - id: no_raw
          kind: prohibition
          bearer: "HOLDER[i]"
          content: "HOLDER[i] -> API : read_data(raw = true)"
        - id: may_list
          kind: permission
          bearer: "HOLDER[i]"
          content: "HOLDER[i] -> API : list(i, 2)"
"""

FLAGS = {"may_ingest": True, "may_read": True, "no_raw": True, "may_list": True}


def _sos(src: str = SRC):
    sos = parse(src)
    res = type_check(sos)
    assert res.ok, [str(e) for e in res.errors]
    return sos, res


def _input(name, args=None, bindings=None, in_force=FLAGS, sender="HOLDER[1]"):
    m = {"from": sender, "to": "API", "name": name}
    if args is not None:
        m["args"] = args
    return {"message": m, "instances": [{"contract": "TOKEN",
                                         "bindings": {"i": 1, "d": 2} if bindings is None
                                         else bindings, "in_force": in_force}]}


# --- syntax ----------------------------------------------------------------------

def test_named_arguments_parse_and_print():
    call = parse_expr("ingest(dataset = d, kind = \"x\")")
    assert call.args == [] and set(call.kwargs) == {"dataset", "kind"}
    assert expr_to_source(call) == 'ingest(dataset = d, kind = "x")'
    assert parse_expr("f(a == b)").kwargs is None
    for bad in ("f(a = 1, 2)", "f(1, a = 2)", "f(a = 1, a = 2)"):
        with pytest.raises(Exception):
            parse_expr(bad)


def test_named_arguments_only_in_a_message_event():
    src = SRC.replace('content: "HOLDER[i] -> API : read_data"',
                      'content: "HOLDER[i] -> API : read_data"\n'
                      '          trigger: "count(x = 1) > 0"')
    res = type_check(parse(src))
    assert any("named arguments" in str(e) and "N-16" in str(e) for e in res.errors)


def test_g14_warnings():
    _sos_, res = _sos()
    g14 = [str(w) for w in res.warnings if "G-14" in str(w)]
    # d is compared with a binding that no party binds; i is the index of a
    # party; literals need nothing
    assert len(g14) == 1 and "compares the argument d" in g14[0]
    src = SRC.replace("ingest(dataset = d)", "ingest(dataset = HOLDER[i].ds)")
    g14 = [str(w) for w in type_check(parse(src)).warnings if "G-14" in str(w)]
    assert len(g14) == 1 and "HOLDER[i].ds, which is not considered" in g14[0]


# --- F.3: norms-eval ---------------------------------------------------------------

def _eval(lines, bindings=None):
    sos, _ = _sos()
    lines = list(lines)
    if bindings:
        first = json.loads(lines[0])
        first["bindings"] = bindings
        lines[0] = json.dumps(first)
    return evaluate(sos, parse_trace(lines), "TOKEN")


def _msg(t, name, args, sender="HOLDER[1]"):
    return json.dumps({"t": t, "messages": [
        {"from": sender, "to": "API", "name": name, "args": args}]})


def test_norms_eval_matches_named_arguments():
    end = json.dumps({"t": 9, "end": True})
    # the message may carry more arguments than the event names
    r = _eval([_msg(0, "read_data", {"raw": True, "rows": 3}), end], {"i": 1})
    assert [v["norm"] for v in r["violations"]] == ["no_raw"]
    # another value, a missing name, or positional arguments do not match
    for args in ({"raw": False}, {"rows": 3}, [True], {"raw": 1}):
        r = _eval([_msg(0, "read_data", args), end], {"i": 1})
        assert r["violations"] == [], args


def test_trace_args_are_a_list_or_an_object():
    with pytest.raises(Exception, match="list .*or an object"):
        parse_trace([_msg(0, "read_data", "raw")])
    assert parse_trace([_msg(0, "read_data", {"raw": True})])


# --- G.4: agents-decide ------------------------------------------------------------

CASES = [
    # (name, args, bindings, decision, reason)
    ("ingest", {"dataset": 2, "rows": 5}, None, "allow", "permission"),
    ("ingest", {"dataset": 3}, None, "deny", "default"),
    ("ingest", {"dataset": "2"}, None, "deny", "default"),     # a text is not a number
    ("ingest", {"dataset": True}, None, "deny", "default"),
    ("ingest", [2], None, "deny", "default"),                 # positional against named
    ("ingest", None, None, "deny", "default"),                # no args: unknown
    ("ingest", {"dataset": 2}, {"i": 1}, "deny", "default"),  # d not bound: unknown
    ("read_data", {"raw": True}, None, "deny", "prohibition"),
    ("read_data", {"raw": False}, None, "allow", "permission"),
    ("read_data", {}, None, "allow", "permission"),
    ("read_data", None, None, "deny", "prohibition"),         # unknown: fail-closed
    ("list", [1, 2], None, "allow", "permission"),
    ("list", [2, 2], None, "deny", "default"),                # i is 1
    ("list", [1, 2, 3], None, "deny", "default"),             # another number
    ("list", {"0": 1, "1": 2}, None, "deny", "default"),
]


@pytest.mark.parametrize("name,args,bindings,decision,reason", CASES)
def test_decide_compares_arguments(name, args, bindings, decision, reason):
    sos, _ = _sos()
    got = decide(build_policy(sos), _input(name, args, bindings))
    assert (got["decision"], got["reason"]) == (decision, reason)


def test_policy_entries():
    sos, _ = _sos()
    norms = {n["id"]: n for n in build_policy(sos)["contracts"][0]["norms"]}
    assert norms["may_ingest"]["args"] == {"kind": "named",
                                           "items": [["dataset", {"var": "d"}]]}
    assert norms["no_raw"]["args"] == {"kind": "named", "items": [["raw", {"lit": True}]]}
    assert norms["may_list"]["args"] == {"kind": "list", "count": 2,
                                         "items": [[0, {"var": "i"}], [1, {"lit": 2}]]}
    assert norms["may_read"]["args"] is None


def test_input_args_must_be_a_list_or_an_object():
    from cadl.agents import AgentsInputError
    sos, _ = _sos()
    with pytest.raises(AgentsInputError, match="message.args"):
        decide(build_policy(sos), _input("ingest", "2"))


# --- agents-run ---------------------------------------------------------------------

def test_runtime_passes_the_arguments():
    sos, _ = _sos()
    lines = [json.dumps({"t": 0, "epoch": "2026-12-01T00:00:00Z", "instances": [
                {"contract": "TOKEN", "instance": "h1", "bindings": {"i": 1, "d": 2}}],
                         "messages": [{"from": "HOLDER[1]", "to": "API", "name": "ingest",
                                       "args": {"dataset": 2}}]}),
             _msg(1, "ingest", {"dataset": 3}),
             _msg(2, "read_data", {"raw": True}),
             json.dumps({"t": 3, "end": True})]
    r = run(sos, parse_run_trace(lines))
    decisions = [(s["input"]["message"]["args"], s["result"]["decision"]) for s in r["steps"]
                 if s.get("result")]
    assert decisions == [({"dataset": 2}, "allow"), ({"dataset": 3}, "deny"),
                         ({"raw": True}, "deny")]


# --- targets -----------------------------------------------------------------------

def _inputs():
    argsets = [None, [], [1, 2], [2, 2], {}, {"dataset": 2}, {"dataset": 3}, {"dataset": "2"},
               {"raw": True}, {"raw": 1}, {"raw": False, "dataset": 2}, {"dataset": 2.0}]
    binds = [{"i": 1, "d": 2}, {"i": 1}, {"i": 2, "d": 3}]
    flags = [FLAGS, {}, {**FLAGS, "may_ingest": False}]
    for name, a, b, f in itertools.product(["ingest", "read_data", "list"], argsets, binds,
                                           flags):
        yield _input(name, a, b, f)


@pytest.mark.skipif(shutil.which("opa") is None, reason="opa is not installed")
def test_agent_rego_agrees(tmp_path):
    sos, _ = _sos()
    generate(sos, tmp_path, target="agent-rego")
    rego = tmp_path / "agent_policy.rego"
    policy = build_policy(sos, regimes=True)
    inputs = list(_inputs())
    # one opa run for all inputs
    data = tmp_path / "inputs.json"
    data.write_text(json.dumps({"inputs": inputs}))
    query = ("[r | some inp in data.inputs; r := data.cadl.agent_policy.result "
             "with input as inp]")
    out = subprocess.run(["opa", "eval", "-f", "json", "-d", str(rego), "-d", str(data), query],
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)["result"][0]["expressions"][0]["value"]
    assert len(got) == len(inputs)
    for inp, g in zip(inputs, got):
        assert g == decide(policy, inp), inp


CEDAR = Path.home() / ".local" / "cedar" / "cedar"
STATIC = """\
sos:
  name: ArgsStatic
  extensions:
    - norms: 0.1
    - agents: 0.1
  actors:
    - id: HOLDER
      role: holder
      agent: { kind: llm_agent }
    - id: API
      role: dataset api
      agent: { kind: tool_server, tools: [ingest, read_data, list] }
  contracts:
    - id: TOKEN
      parties: [HOLDER, API]
      enforcement: { default: deny }
      norms:
        - { id: may_ingest, kind: permission, bearer: HOLDER,
            content: "HOLDER -> API : ingest(dataset = 2)" }
        - { id: may_read, kind: permission, bearer: HOLDER, content: "HOLDER -> API : read_data" }
        - { id: no_raw, kind: prohibition, bearer: HOLDER,
            content: "HOLDER -> API : read_data(raw = true)" }
        - { id: may_list, kind: permission, bearer: HOLDER, content: "HOLDER -> API : list(1, 2)" }
"""


def _cedar() -> str | None:
    found = shutil.which("cedar")
    return found or (str(CEDAR) if CEDAR.exists() else None)


@pytest.mark.skipif(_cedar() is None, reason="cedar is not installed")
def test_agent_cedar_agrees(tmp_path):
    sos, _ = _sos(STATIC)
    generate(sos, tmp_path, target="agent-cedar")
    policy = build_policy(sos, regimes=True)
    text = (tmp_path / "agent_policy.cedar").read_text()
    assert "context.args" in text and '"args_count"' in text
    argsets = [None, [], [1, 2], [1, 3], [1], {}, {"dataset": 2}, {"dataset": 3},
               {"dataset": "2"}, {"dataset": True}, {"raw": True}, {"raw": 1}, {"raw": False},
               {"0": 1, "1": 2}]
    tests, wants = [], []
    for k, (name, a) in enumerate(itertools.product(["ingest", "read_data", "list"], argsets)):
        m = {"from": "HOLDER", "to": "API", "name": name}
        ctx: dict = {}
        if a is not None:
            m["args"] = a
            ctx = ({"args": {str(j): v for j, v in enumerate(a)}, "args_count": len(a)}
                   if isinstance(a, list) else {"args": a})
        want = decide(policy, {"message": m})["decision"]
        wants.append(want)
        tests.append({"name": str(k), "request": {
            "principal": 'CADL::Actor::"HOLDER"', "action": f'CADL::Action::"{name}"',
            "resource": 'CADL::Actor::"API"', "context": ctx},
            "entities": [], "decision": "allow" if want == "allow" else "deny",
            "reason": [], "num_errors": 0})
    (tmp_path / "tests.json").write_text(json.dumps(tests))
    out = subprocess.run([_cedar(), "run-tests", "--policies", str(tmp_path / "agent_policy.cedar"),
                          "--tests", str(tmp_path / "tests.json")],
                         capture_output=True, text=True, timeout=300)
    # run-tests also compares the determining policies ("reason"); only the
    # decision is compared here
    failed = [line for line in out.stdout.splitlines()
              if "expected Allow, got Deny" in line or "expected Deny, got Allow" in line]
    assert "results:" in out.stdout, out.stdout + out.stderr
    assert not failed, out.stdout[-2000:]


def test_python_monitor_evaluates_named_arguments(tmp_path):
    sos, _ = _sos()
    generate(sos, tmp_path, target="python")
    trace = tmp_path / "t.jsonl"
    trace.write_text("\n".join([
        json.dumps({"t": 0, "bindings": {"i": 1, "d": 2}, "messages": [
            {"from": "HOLDER[1]", "to": "API", "name": "read_data", "args": {"raw": True}}]}),
        json.dumps({"t": 1, "end": True})]) + "\n")
    monitor = next(tmp_path.rglob("norms_monitor.py"))
    out = subprocess.run(["python3", str(monitor), str(trace), "--format", "json"],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode != 2, out.stderr
    got = json.loads(out.stdout)
    want = evaluate(sos, parse_trace(trace.read_text().splitlines()), "TOKEN")
    assert [v["norm"] for v in got["violations"]] == [v["norm"] for v in want["violations"]] \
        == ["no_raw"]


def _monitor_traces(seed, count):
    import random
    rng = random.Random(seed)
    arg_sets = [{"raw": True}, {"raw": True, "rows": 3}, {"raw": False}, {"rows": 3}, [True],
                {"raw": 1}, {"dataset": 2}, {"dataset": 2, "x": "y"}, {"dataset": 3}, [2],
                [1, 2], [2, 2], {}, []]
    names = ["read_data", "ingest", "list"]
    out = []
    for _ in range(count):
        lines, t = [{"t": 0, "bindings": {"i": 1, "d": 2}}], 0
        for _ in range(rng.randint(2, 6)):
            t += rng.choice([1, 2])
            msgs = []
            for _ in range(rng.choice([0, 1, 1, 2])):
                m = {"from": "HOLDER[1]", "to": "API", "name": rng.choice(names)}
                args = rng.choice(arg_sets + [None])
                if args is not None:
                    m["args"] = args
                msgs.append(m)
            lines.append({"t": t, "messages": msgs} if msgs else {"t": t})
        if rng.random() < 0.5:
            lines.append({"t": t + 1, "end": True})
        out.append([json.dumps(x) for x in lines])
    return out


def _needs_opa():
    from tests import norms_targets_support as S
    if S.opa_binary() is None:
        pytest.skip("the opa binary is not on PATH")
    return S


def test_opa_monitor_evaluates_named_arguments(tmp_path):
    S = _needs_opa()
    from cadl.codegen.opa.norms_monitor_rego import generate_norms_monitor_rego, monitor_package
    sos, _ = _sos()
    c = next(c for c in sos.contracts if c.id == "TOKEN")
    traces = _monitor_traces(3, 60)
    refs = [S.reference(sos, lines, "TOKEN") for lines in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, c), monitor_package("TOKEN"), traces,
                    refs, tmp_path)
    assert S.compare(refs, got) == []
    assert any(evaluate(sos, parse_trace(x), "TOKEN")["violations"] for x in traces)


def test_solidity_monitor_evaluates_named_arguments(tmp_path):
    from tests import norms_targets_support as S
    if S.solc_binary() is None or S.evm_python() is None:
        pytest.skip("no solc or no EVM (CADL_EVM_PYTHON)")
    from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol, monitor_name
    sos, _ = _sos()
    c = next(c for c in sos.contracts if c.id == "TOKEN")
    traces = [t for t in _monitor_traces(5, 16) if S.scalar_values(t)]
    refs = [S.reference(sos, lines, "TOKEN") for lines in traces]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, c), monitor_name(c.id),
                                  tmp_path)
    runs = [S.sol_run(lines, r.get("quantities", [])) for lines, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path)
    got = S.sol_results(raw, runs, [n.id for n in c.norms])
    assert S.compare(refs, got) == []


def test_shared_model_leaves_out_named_arguments():
    from cadl.codegen import norms_monitors
    sos, _ = _sos()
    [r] = norms_monitors(sos, "solidity", shared=True)
    assert r["contract"] == "TOKEN" and r["text"] is None
    assert any("does not hold named arguments" in x and "without --shared-model" in x
               for x in r["reasons"]), r["reasons"]


NC_NORMS = """\
        - id: no_csv
          kind: prohibition
          bearer: "HOLDER[i]"
          content: "HOLDER[i] -> API : read_data(fmt = \\"csv\\")"
        - id: must_ingest
          kind: obligation
          bearer: "HOLDER[i]"
          content: "HOLDER[i] -> API : ingest(dataset = d)"
          deadline: 3s
"""


def test_norms_check_translates_named_arguments():
    from cadl.norms_check import PrismModel, compare_path, evaluate_path, random_paths
    sos, _ = _sos(SRC + NC_NORMS)
    m = build_model(sos, "TOKEN", bindings=["i=1", "d=2"])
    status = {n.id: n.status for n in m.tr.norms}
    assert all(status[x] == "model" for x in ("no_raw", "no_csv", "must_ingest"))
    # a message may carry arguments a message event does not name (F.3):
    # read_data(fmt = "csv", raw = true) matches both prohibitions
    texts = {a.text() for a in m.tr.atoms}
    assert {'HOLDER[1] -> API : read_data(raw = true)',
            'HOLDER[1] -> API : read_data(fmt = "csv")',
            'HOLDER[1] -> API : read_data(fmt = "csv", raw = true)',
            'HOLDER[1] -> API : ingest(dataset = 2)'} <= texts
    pm = PrismModel(m.prism_text(), {"early_end": True})
    paths = (random_paths(m.tr, 60, seed=7, p_message=0.6)
             + random_paths(m.tr, 30, seed=8, p_message=0.4, full_length=True))
    seen = set()
    for p in paths:
        assert not compare_path(m, pm, p), p
        for n in evaluate_path(m.tr, p)["norms"]:
            seen.add((n["id"], n["state"]))
    assert {("no_raw", "violated"), ("no_csv", "violated"),
            ("must_ingest", "fulfilled"), ("must_ingest", "violated")} <= seen
