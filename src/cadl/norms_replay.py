"""Replay of recorded traces through the generated norms monitors
(`cadl norms-replay`, Appendix F, F.5; Appendix D).

`cadl codegen` writes a norms monitor per contract for the targets python,
opa and solidity. This module runs those monitors on a trace and compares
what they report with the engine of `cadl norms-eval`:

- python: the generated norms_monitor.py, run from its own command line;
  its verdicts at the end of the trace.
- opa: the generated Rego, with one `opa eval` (a driver policy chains the
  steps with `with input as`); the state and verdict of every norm, the
  items, the violations, the institutional events, the unauthorised acts,
  the changes and the next deadline after every observation.
- solidity: the generated contract, compiled with solc and run on an EVM
  (py-evm through eth-tester) in a separate Python that has them
  (cadl/norms_evm_driver.py, which does not import cadl); the same
  comparison after every observation, from the calls and their logs.

`reference`, `reference_regimes` and `reference_versions` give the
expected reports: the engine of norms-eval run one observation at a time,
as the Python monitor does. For the versions of a run with regimes
(Appendix K, K.11) `reference_monitor` gives them from the norms monitor of
the Python target with run_versions. The tests of the targets
(tests/test_norms_monitor_targets.py, tests/test_regime_targets.py,
tests/test_version_targets.py) use the same functions.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

from .norms_eval import (
    NormsEvalError, TraceError, _Engine, declared_actors, parse_trace, select_contract,
)


class ReplayError(Exception):
    """A tool that norms-replay runs failed, or a trace cannot be passed to
    a monitor."""


HERE = Path(__file__).parent
MAX_STEPS = 16
STATES = ["inactive", "active", "suspended", "fulfilled", "violated", "discharged"]
VERDICTS = ["pending", "fulfilled", "violated", "excused"]
STATUS = ["pending", "holds", "failed"]


# --- the reference ------------------------------------------------------------------

def _item_mark(key: str, item: dict) -> str:
    if key == "guarantee":
        return item["verdict"]
    v = item["value"]
    return "pending" if v in (None, "undefined") else "holds" if v else "failed"


_POWER_RE = re.compile(r"^(.*) exercises the power (\S+) \((.*)\)$")


def _next_deadline(eng, t: float):
    """next_deadline() of the Python monitor, from the engine."""
    if eng.ended_at is not None:
        return None
    due = [t + max(x.deadline - x.elapsed(t), 0.0) for x in eng.norms
           if x.state == "active" and not x.frozen and x.deadline is not None
           and x.d.kind in ("obligation", "prohibition", "permission") and x.elapsed(t) <= x.deadline + 1e-9]
    due += _after_periods(eng, t)
    return _round(min(due)) if due else None


def _after_periods(eng, t) -> list:
    """The deadlines of the suspended obligations and prohibitions whose
    suspension has a period (effects.for): that long after the period."""
    return [x.resume_at + max(x.deadline - x.elapsed(t), 0) for x in eng.norms
            if x.state == "suspended" and x.resume_at is not None and not x.frozen
            and x.deadline is not None and x.d.kind in ("obligation", "prohibition")]


def _round(x):
    return None if x is None else round(float(x), 6)


def _changes(before: dict, after: dict) -> list:
    """The changes from one snapshot to the next, as sorted tuples."""
    out = []
    for nid, now in after["norms"].items():
        old = before["norms"].get(nid, ["inactive", "pending"])
        if old != now:
            out.append(["norm", nid, old[0], old[1], now[0], now[1]])
    for key, kind in (("assume", "assumption"), ("guarantee", "guarantee")):
        for pos, (old, now) in enumerate(zip(before[key], after[key]), start=1):
            if old != now and now != "-":
                out.append([kind, pos, old, now])
    return sorted(out, key=json.dumps)


def _marks(eng, skip: set) -> dict:
    return {
        "norms": {x.d.id: [x.state, x.verdict] for x in eng.norms},
        "assume": [_item_mark("assume", i) for i in eng.items["assume"]],
        "guarantee": [_item_mark("guarantee", i) if pos not in skip else "-"
                      for pos, i in enumerate(eng.items["guarantee"])],
    }


def _snapshot(eng, nv: int, ne: int, nu: int, nt: int, skip: set, before: dict, t: float) -> dict:
    marks = _marks(eng, skip)
    powers = []
    for entry in eng.timeline[nt:]:
        if entry["kind"] == "power":
            m = _POWER_RE.match(entry["text"])
            powers.append([m.group(2), m.group(1), m.group(3)])
    return dict(marks, **{
        "violations": [[v["norm"], v["verdict"], v["reparation_activated"], v["transition"],
                        v["severity"], v["sanction"]] for v in eng.violations[nv:]],
        "events": [[e["name"], e["performer"]] for e in eng.inst_events[ne:]],
        "unauthorised": [[u["act"], u["performer"]] for u in eng.unauthorised[nu:]],
        "powers": powers,
        "changes": _changes(before, marks),
        "next_deadline": _next_deadline(eng, t),
        "ended": eng.ended_at is not None,
    })


def reference(sos, lines: list, contract: str | None = None, skip: set = frozenset()) -> dict:
    """{"steps": [snapshot after each observation of the instance],
    "quantities": [...]} or {"error": text}. `skip` lists guarantee
    positions (from 0) that a monitor leaves out."""
    c = select_contract(sos, contract)
    actors = declared_actors(sos)
    try:
        trace = parse_trace(lines)
        probe = _Engine(c, trace, None, actors)
        probe.run()
    except (TraceError, NormsEvalError) as e:
        return {"error": str(e)}
    end = probe.ended_at
    inside = trace.observations if end is None else trace.observations[:end + 1]
    names: set = set()
    for o in inside:
        names.update(o.values)
    trace = parse_trace(lines)
    eng = _Engine(c, trace, None, actors)
    eng.ev.known = set(names)
    steps = []
    nv = ne = nu = nt = 0
    last = len(trace.observations) - 1
    before = _marks(eng, skip)
    for n in range(len(trace.observations)):
        ended = eng._step(n, n == last)
        eng._finish_items()
        steps.append(_snapshot(eng, nv, ne, nu, nt, skip, before, trace.observations[n].t))
        before = {k: steps[-1][k] for k in ("norms", "assume", "guarantee")}
        nv, ne, nu = len(eng.violations), len(eng.inst_events), len(eng.unauthorised)
        nt = len(eng.timeline)
        if ended:
            break
    return {"steps": steps, "quantities": sorted(names)}


def reference_regimes(sos, lines: list, contract: str | None = None,
                      skip: set = frozenset()) -> dict:
    """`reference` for a file with `regimes:` and a trace that may name
    regimes (Appendix A, A.7.1; F.5, "Contracts not in force"): the steps of
    the norms monitor of the Python target, from the engine on the
    projection of the trace. At an observation left out (the contract is
    not in force and the instance does not end there) the snapshot has no
    change and no deadline. {"error": text, "never": bool} when `cadl
    norms-eval` refuses the trace; "never" when the contract is never in
    force and the instance does not end (a monitor then reports nothing)."""
    from cadl.norms_eval import (
        _ContractClock, _regime_ends_at, _RegimeEngine, evaluate, parse_trace_regimes,
        regime_bindings, Trace,
    )
    c = select_contract(sos, contract)
    actors = declared_actors(sos)
    b = regime_bindings(sos)
    try:
        trace = parse_trace_regimes(lines, bindings=b)
        evaluate(sos, trace, c.id)
    except (TraceError, NormsEvalError) as e:
        return {"error": str(e), "never": "is not in force at any observation" in str(e)}

    def run(names):
        trace = parse_trace_regimes(lines, bindings=b)
        obs = trace.observations
        last = len(obs) - 1
        clock = _ContractClock(b, c.id)
        kept = Trace(observations=[], bindings=trace.bindings, request=trace.request)
        dummy = _Engine(c, Trace(observations=[]), None, actors)
        eng = None
        steps, end_at = [], None
        nv = ne = nu = nt = 0
        before = _marks(dummy, skip)
        for i, o in enumerate(obs):
            inside, o.c = clock.step(o.t, getattr(o, "regime", None))
            o.out = not inside
            if not inside and not _regime_ends_at(o, c.lifecycle, i == last):
                marks = _marks(eng or dummy, skip)
                steps.append(dict(marks, violations=[], events=[], unauthorised=[], powers=[],
                                  changes=[], next_deadline=None, ended=False))
                continue
            kept.observations.append(o)
            n = len(kept.observations) - 1
            if eng is None:
                eng = _RegimeEngine(c, kept, None, actors)
                eng.ev.known = set(names)
            elif eng.lifecycle is not None:
                eng._fill_states(n)
            ended = eng._step(n, i == last)
            eng._finish_items()
            snap = _snapshot(eng, nv, ne, nu, nt, skip, before, o.t)
            snap["next_deadline"] = None if ended or o.out else _regime_deadline(eng, o)
            steps.append(snap)
            before = {k: snap[k] for k in ("norms", "assume", "guarantee")}
            nv, ne, nu = len(eng.violations), len(eng.inst_events), len(eng.unauthorised)
            nt = len(eng.timeline)
            if ended:
                end_at = i
                break
        return steps, end_at

    all_names: set = set()
    for o in parse_trace_regimes(lines, bindings=b).observations:
        all_names.update(o.values)
    _, end_at = run(all_names)
    names: set = set()
    for o in parse_trace_regimes(lines, bindings=b).observations[:None if end_at is None
                                                                 else end_at + 1]:
        names.update(o.values)
    steps, _ = run(names)
    return {"steps": steps, "quantities": sorted(names)}


def _regime_deadline(eng, o):
    """next_deadline() of the Python monitor with regimes: on the clock of
    the contract, as a time of the trace."""
    c = o.c
    due = [c + max(x.deadline - x.elapsed(c), 0) for x in eng.norms
           if x.state == "active" and not x.frozen and x.deadline is not None
           and x.d.kind in ("obligation", "prohibition", "permission") and x.elapsed(c) <= x.deadline]
    due += _after_periods(eng, c)
    return _round(min(due) - c + o.t) if due else None



def compare(refs: list, got: list, count_steps: list | None = None) -> list:
    """Mismatches between the reference and the snapshots of a monitor
    (lists of {"steps": [...], "finish": snapshot or None})."""
    bad = []
    for i, (ref, g) in enumerate(zip(refs, got)):
        if "error" in ref:
            if not any(st.get("error") for st in g["steps"]):
                bad.append((i, "the monitor accepted the trace", ref["error"]))
            continue
        errors = [st for st in g["steps"] if st.get("error")]
        if errors:
            bad.append((i, "the monitor refused an observation", errors[0]))
            continue
        for k, want in enumerate(ref["steps"]):
            have = dict(g["steps"][k])
            if (k == len(ref["steps"]) - 1 and g.get("finish") is not None
                    and not have["ended"]):
                f = dict(g["finish"])
                f["violations"] = have["violations"] + f["violations"]
                for key in ("events", "unauthorised", "powers"):
                    f[key] = have[key]
                f["changes"] = _merge(have["changes"], f["changes"])
                have = f
            if count_steps is not None:
                count_steps.append(1)
            if have != want:
                bad.append((i, k, want, have))
                break
    return bad


def _merge(first: list, second: list) -> list:
    """The changes of two consecutive steps as the changes of one."""
    def key(c):
        return (c[0], c[1])
    state = {}
    for c in first + second:
        k = key(c)
        old = state[k][0] if k in state else (c[2:4] if c[0] == "norm" else [c[2]])
        new = c[4:6] if c[0] == "norm" else [c[3]]
        state[k] = (old, new)
    out = [[k[0], k[1], *old, *new] for k, (old, new) in state.items() if old != new]
    return sorted(out, key=json.dumps)


def records(lines: list) -> list:
    return [json.loads(line) for line in lines if line.strip()]


def finishes(lines: list) -> bool:
    """Whether the instance ends at the last line unless an earlier one ends it."""
    recs = records(lines)
    return recs[-1].get("end") is not False


# --- OPA ---------------------------------------------------------------------------------

def opa_binary() -> str | None:
    return shutil.which("opa")


_DRIVER = """package driver

import rego.v1

st(prev) := null if {
	prev == null
} else := prev.state

lastok(r, prev) := prev if {
	r == null
} else := prev if {
	r.error
} else := r

s(tr, prev, i) := null if {
	i >= count(tr.obs)
} else := r if {
	r := data.%(pkg)s.result with input as {"state": st(prev), "observation": tr.obs[i], "quantities": tr.q}
}

fin(tr, prev) := null if {
	prev == null
} else := null if {
	not tr.finish
} else := null if {
	prev.state.ended
} else := r if {
	r := data.%(pkg)s.result with input as {"state": prev.state, "finish": true}
}

snap(r) := null if {
	r == null
} else := {"error": r.error} if {
	r.error
} else := {
	"norms": {id: [x.state, x.verdict] | some id, x in r.verdicts.norms},
	"assume": [a.status | some a in r.verdicts.assumptions],
	"guarantee": [g_mark(g) | some g in r.verdicts.guarantees],
	"violations": [[v.norm, v.verdict, v.reparation_activated, v.transition, v.severity, v.sanction] |
		some v in r.violations
	],
	"events": [[e.name, e.performer] | some e in r.institutional_events],
	"unauthorised": [[u.act, u.performer] | some u in r.unauthorised],
	"powers": [[p.power, p.performer, p.act] | some p in r.powers_exercised],
	"changes": [change(c) | some c in r.changes],
	"next_deadline": r.next_deadline,
	"ended": r.ended,
}

change(c) := ["norm", c.id, c.previous_state, c.previous_verdict, c.state, c.verdict] if {
	c.kind == "norm"
} else := ["assumption", c.index, c.previous, c.status] if {
	c.kind == "assumption"
} else := ["guarantee", c.index, c.previous, c.verdict]

g_mark(g) := g.verdict if {
	g.monitored
} else := "-"

run(tr) := out if {
%(unrolled)s
	rs := [%(names)s]
	out := {"steps": [snap(r) | some r in rs; r != null], "finish": snap(fin(tr, %(last)s))}
}

results := [run(tr) | some tr in input.traces]
"""


def opa_driver(package: str, steps: int | None = None) -> str:
    steps = steps or MAX_STEPS
    lines, prev = [], "null"
    for i in range(steps):
        lines.append(f"\tr{i} := s(tr, {prev}, {i})")
        lines.append(f"\tp{i} := lastok(r{i}, {prev})")
        prev = f"p{i}"
    return _DRIVER % {"pkg": package, "unrolled": "\n".join(lines),
                      "names": ", ".join(f"r{i}" for i in range(steps)), "last": prev}


def run_opa(rego_text: str, package: str, traces: list, refs: list, tmp: Path,
            steps: int | None = None, opa: str | None = None) -> list:
    """Replay traces (lists of lines) through the Rego monitor."""
    steps = steps or max([MAX_STEPS] + [len(records(t)) for t in traces])
    inputs = []
    for lines, ref in zip(traces, refs):
        recs = [line for line in lines if line.strip()]
            # the lines as written: their numbers reach OPA with all their digits
        inputs.append('{"obs": [%s], "q": %s, "finish": %s}' % (
            ", ".join(recs), json.dumps(ref.get("quantities", [])),
            json.dumps(finishes(lines))))
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "monitor.rego").write_text(rego_text, encoding="utf-8")
    (tmp / "driver.rego").write_text(opa_driver(package, steps), encoding="utf-8")
    (tmp / "input.json").write_text('{"traces": [%s]}' % ", ".join(inputs), encoding="utf-8")
    proc = subprocess.run(
        [opa or opa_binary(), "eval", "-d", str(tmp / "monitor.rego"), "-d", str(tmp / "driver.rego"),
         "-i", str(tmp / "input.json"), "--format", "json", "data.driver.results"],
        capture_output=True, text=True)
    if proc.returncode != 0:
        raise ReplayError("opa eval failed: " + (proc.stdout[-2000:] + proc.stderr[-2000:]).strip())
    return [_normal(r) for r in json.loads(proc.stdout)["result"][0]["expressions"][0]["value"]]


def _normal(run: dict) -> dict:
    for st in run["steps"] + ([run["finish"]] if run.get("finish") else []):
        if "changes" in st:
            st["changes"] = sorted(st["changes"], key=json.dumps)
            st["next_deadline"] = _round(st["next_deadline"])
    return run


def opa_step(rego_text: str, package: str, input_: dict, tmp: Path) -> dict:
    """One query of `result`."""
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "monitor.rego").write_text(rego_text, encoding="utf-8")
    (tmp / "input.json").write_text(json.dumps(input_), encoding="utf-8")
    proc = subprocess.run(
        [opa_binary(), "eval", "-d", str(tmp / "monitor.rego"), "-i", str(tmp / "input.json"),
         "--format", "json", f"data.{package}.result"], capture_output=True, text=True)
    if proc.returncode != 0:
        raise ReplayError("opa eval failed: " + (proc.stdout[-2000:] + proc.stderr[-2000:]).strip())
    return json.loads(proc.stdout)["result"][0]["expressions"][0]["value"]


# --- Solidity -----------------------------------------------------------------------------

def solc_binary() -> str | None:
    env = os.environ.get("CADL_SOLC")
    if env:
        return env if Path(env).exists() else None
    found = shutil.which("solc")
    if found:
        return found
    solcx = Path.home() / ".solcx"
    if solcx.is_dir():
        cands = sorted((p for p in solcx.glob("solc-v0.8.*") if p.is_file()),
                       key=lambda p: tuple(int(x) for x in p.name[len("solc-v"):].split(".")))
        if cands:
            return str(cands[-1])
    return None


def evm_python() -> str | None:
    """A Python with eth-tester and py-evm (CADL_EVM_PYTHON), or None."""
    env = os.environ.get("CADL_EVM_PYTHON")
    candidates = [env] if env else []
    for py in candidates:
        if py and Path(py).exists():
            proc = subprocess.run([py, "-c", "import eth_tester, eth_abi, eth.vm"],
                                  capture_output=True, text=True)
            if proc.returncode == 0:
                return py
    return None


def compile_solidity(source: str, name: str, tmp: Path, runs: int = 1,
                     solc: str | None = None) -> dict:
    """solc --combined-json abi,bin of the generated file."""
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / "Monitor.sol"
    path.write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [solc or solc_binary(), "--optimize", "--optimize-runs", str(runs), "--combined-json",
         "abi,bin,bin-runtime", "Monitor.sol"], cwd=tmp, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ReplayError("solc failed: " + proc.stderr[-3000:].strip())
    data = json.loads(proc.stdout)["contracts"]
    out = {}
    for key, value in data.items():
        abi = value["abi"] if isinstance(value["abi"], list) else json.loads(value["abi"])
        out[key] = {"abi": abi, "bin": value["bin"], "runtime": len(value["bin-runtime"]) // 2}
    return out


def scalar_values(lines: list) -> bool:
    """Whether every value the trace observes (in `values` and `request`)
    is null, a boolean, a number or a string: the Rego and Solidity
    monitors refuse a list or an object there, while `cadl norms-eval`
    reads it."""
    def flat(v) -> bool:
        return not isinstance(v, (list, dict))
    for rec in records(lines):
        if not all(flat(v) for v in (rec.get("values") or {}).values()):
            return False
        req = rec.get("request")
        if isinstance(req, dict) and any(isinstance(v, list) for v in req.values()):
            return False
    return True


def six_decimals(lines: list) -> bool:
    """Whether every number of the trace, as written, has at most six
    decimals (what a host of the Solidity monitor can pass)."""
    def ok(v) -> bool:
        if isinstance(v, Decimal):
            return (v * 10 ** 6) == (v * 10 ** 6).to_integral_value()
        if isinstance(v, dict):
            return all(ok(x) for x in v.values())
        if isinstance(v, list):
            return all(ok(x) for x in v)
        return True
    try:
        return all(ok(json.loads(line, parse_float=Decimal)) for line in lines if line.strip())
    except ValueError:
        return True


def fixed(value, what: str) -> int:
    d = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    v = d * 10 ** 6
    if v != v.to_integral_value():
        raise ReplayError(f"{what} {value!r} has more than six decimals: the Solidity monitor "
                          "takes fixed-point numbers with six")
    return int(v)


def sol_value(name: str, v) -> list:
    if v is None:
        return [name, 0, 0, ""]
    if isinstance(v, bool):
        return [name, 2, int(v), ""]
    if isinstance(v, (int, float)):
        return [name, 3, fixed(v, name), ""]
    if not isinstance(v, str):
        raise ReplayError(f"{name or 'an argument'}: the Solidity monitor takes null, a boolean, "
                          f"a number or a string, not {type(v).__name__}")
    return [name, 4, 0, v]


def _flat(prefix: str, obj: dict, out: list) -> None:
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            _flat(key + ".", v, out)
        else:
            out.append(sol_value(key, v))


def _sol_args(args) -> list:
    """The arguments of a message: positional ones without a name, named
    ones (an object) with their names."""
    if isinstance(args, dict):
        return [sol_value(k, v) for k, v in args.items()]
    return [sol_value("", a) for a in args]


def sol_run(lines: list, quantities: list) -> dict:
    """A trace as the calls of the Solidity monitor."""
    recs = records(lines)
    first = recs[0]
    # the host's part: a binding written with a fraction or an exponent (1.0)
    # is not an integer; it is passed with a kind the contract refuses
    bindings = [[k, 1, 0, ""] if isinstance(v, float) else sol_value(k, v)
                for k, v in first.get("bindings", {}).items()]
    request: list = []
    _flat("", first.get("request", {}), request)
    steps = []
    for rec in recs:
        values = [sol_value(k, v) for k, v in rec.get("values", {}).items()]
        msgs = [[m["from"], m["to"], m["name"], _sol_args(m.get("args", []))]
                for m in rec.get("messages", [])]
        steps.append({"observe": [fixed(rec["t"], "t"), values, msgs, "state" in rec,
                                  rec.get("state", ""), rec.get("end") is True]})
    if finishes(lines):
        steps.append({"finish": True})
    return {"begin": [bindings, request, list(quantities)], "steps": steps}


def sol_run_regimes(lines: list, quantities: list) -> dict:
    """`sol_run` for a trace that names regimes: setRegime before the
    observation that names one."""
    run = sol_run([json.dumps({k: v for k, v in r.items() if k != "regime"})
                   for r in records(lines)], quantities)
    for st, rec in zip(run["steps"], records(lines)):
        if "regime" in rec:
            st["regime"] = rec["regime"]
    return run


def run_evm(compiled: dict, monitor: str, runs: list, tmp: Path, ctor_args: int = 1,
            ids: bool = False, evm: str | None = None, shared: dict | None = None) -> list:
    # the compiled contents and terms of a shared model (CadlNormsCompiled<k>,
    # CadlNormsTerms<k>), read by CadlNormsEval and CadlNormsActs
    comp = [c for kind in ("Compiled", "Terms")
            for c in sorted((c for c in compiled if re.fullmatch(rf"Monitor\.sol:CadlNorms{kind}\d+", c)),
                            key=lambda c: int(re.search(r"\d+$", c).group()))]
    libs = ["Monitor.sol:CadlNormsValues", *comp, "Monitor.sol:CadlNormsEval",
            "Monitor.sol:CadlNormsWindows", "Monitor.sol:CadlNormsMulti",
            "Monitor.sol:CadlNormsItems", "Monitor.sol:CadlNormsActs"]
    if "Monitor.sol:CadlNormsVersions" in compiled:
        libs.append("Monitor.sol:CadlNormsVersions")
    job = {"contracts": compiled, "libraries": libs, "monitor": monitor, "runs": runs,
           "ctor_args": ctor_args, "ids": ids}
    if shared is not None:
        job["shared"] = shared
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "job.json").write_text(json.dumps(job), encoding="utf-8")
    py = evm or evm_python()
    if py is None:
        raise ReplayError("no EVM: name a Python that has eth-tester[py-evm] "
                          "(--evm-python or CADL_EVM_PYTHON)")
    proc = subprocess.run([py, "-I", str(HERE / "norms_evm_driver.py"),
                           str(tmp / "job.json"), str(tmp / "out.json")],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise ReplayError("the EVM driver failed: "
                          + (proc.stdout[-2000:] + proc.stderr[-3000:]).strip())
    return json.loads((tmp / "out.json").read_text(encoding="utf-8"))


def sol_snapshot(r: dict, ids: list, skip: set) -> dict:
    if "error" in r:
        return {"error": r["error"]}
    states, verdicts, assume, guarantee = r["verdicts"]
    snap = {
        "norms": {i: [STATES[s], VERDICTS[v]] for i, s, v in zip(ids, states, verdicts)},
        "assume": [STATUS[a] for a in assume],
        "guarantee": [VERDICTS[g] if pos not in skip else "-" for pos, g in enumerate(guarantee)],
        "violations": [], "events": [], "unauthorised": [], "powers": [], "changes": [],
        "next_deadline": (r["deadline"][1] / 10 ** 6) if r["deadline"][0] else None,
        "ended": r["ended"],
    }
    snap["next_deadline"] = _round(snap["next_deadline"])
    for name, vals in r["logs"]:
        if name == "Violation":
            snap["violations"].append([vals[0], VERDICTS[vals[2]], vals[5], vals[6] or None,
                                       vals[1], vals[3] or None])
        elif name == "PowerExercised":
            snap["powers"].append([vals[0], vals[1], vals[2]])
        elif name == "NormChanged":
            snap["changes"].append(["norm", vals[1], STATES[vals[4]], VERDICTS[vals[5]],
                                    STATES[vals[2]], VERDICTS[vals[3]]])
        elif name == "ItemChanged":
            names = VERDICTS if vals[0] else STATUS
            if not (vals[0] and (vals[1] - 1) in skip):
                snap["changes"].append(["guarantee" if vals[0] else "assumption", vals[1],
                                        names[vals[3]], names[vals[2]]])
        elif name == "InstitutionalEvent":
            snap["events"].append([vals[0], vals[1] or None])
        elif name == "Unauthorised":
            snap["unauthorised"].append([vals[0], vals[1]])
    snap["changes"] = sorted(snap["changes"], key=json.dumps)
    return snap


def sol_results(raw: list, runs: list, ids: list, skip: set = frozenset()) -> list:
    """The EVM results as the snapshots `compare` reads."""
    out = []
    for results, run in zip(raw, runs):
        if any("error" in r for r in results[:1]) and run["begin"] is not None \
                and len(results) == len(run["steps"]) + 1:
            out.append({"steps": [{"error": results[0]["error"]}], "finish": None})
            continue
        snaps = [sol_snapshot(r, ids, skip) for r in results]
        if run["steps"] and "finish" in run["steps"][-1]:
            out.append({"steps": snaps[:-1], "finish": snaps[-1]})
        else:
            out.append({"steps": snaps, "finish": None})
    return out


# --- versions of a run (Appendix K, K.11) -------------------------------------------------

def _vmarks(eng) -> dict:
    """The marks of the norms monitor of the Python target (its _marks): the
    norms by id, the items by identity, with their positions."""
    out = {"norms": {x.d.id: [x.state, x.verdict] for x in eng.norms}}
    for key in ("assume", "guarantee"):
        out[key] = [(id(it), _item_mark(key, it)) for it in eng.items[key]]
    return out


def _vchanges(before: dict, eng) -> list:
    """The changes as the norms monitor of the Python target reports them
    (its _changes): a norm new in the version has no previous state, a
    removed one no state; an item is followed by its identity."""
    out = []
    for x in eng.norms:
        old = before["norms"].get(x.d.id, [None, None])
        if old != [x.state, x.verdict]:
            out.append(["norm", x.d.id, old[0], old[1], x.state, x.verdict])
    ids = {x.d.id for x in eng.norms}
    for nid, old in before["norms"].items():
        if nid not in ids:
            out.append(["norm", nid, old[0], old[1], None, None])
    for key, kind in (("assume", "assumption"), ("guarantee", "guarantee")):
        prev = dict(before[key])
        for pos, it in enumerate(eng.items[key], start=1):
            now = _item_mark(key, it)
            old = prev.get(id(it), "pending")
            if old != now:
                out.append([kind, pos, old, now])
    return sorted(out, key=json.dumps)


def reference_versions(soses: list, lines: list, contract: str | None = None) -> dict:
    """`reference` for the versions of a run (Appendix K, K.11): `soses`
    are the versions (the first is the file of the monitor); the trace may
    name the version in force with the key ``version``. The steps of the
    norms monitor of the Python target with run_versions, from the engine of
    `cadl norms-eval`; the changes as that monitor reports them."""
    from .norms_eval import (
        Trace, VersionChain, VersionTracker, _VersionEngine, parse_trace_versions,
        run_version_trace, version_info,
    )
    chain = VersionChain([version_info(x) for x in soses])
    cid = select_contract(soses[0], contract).id
    try:
        trace = parse_trace_versions(lines, chain=chain)
        run_version_trace(cid, trace, chain, declared_actors)
    except (TraceError, NormsEvalError) as e:
        return {"error": str(e)}

    def start(tracker, first):
        info = chain.infos[tracker.start(first.t, getattr(first, "version", None))]
        return info, next(c for c in info.sos.contracts if c.id == cid)

    # the names of the quantities: those of the observations up to the end
    probe_trace = parse_trace_versions(lines, chain=chain)
    tracker = VersionTracker(chain, cid)
    info, c0 = start(tracker, probe_trace.observations[0])
    for o in probe_trace.observations:
        o.amend = None
    probe = _VersionEngine(c0, probe_trace, chain, tracker, declared_actors(info.sos))
    probe.run()
    trace = parse_trace_versions(lines, chain=chain)
    obs = trace.observations
    names: set = set()
    for o in obs[:None if probe.ended_at is None else probe.ended_at + 1]:
        names.update(o.values)
    tracker = VersionTracker(chain, cid)
    info, c0 = start(tracker, obs[0])
    kept = Trace(observations=[], bindings=trace.bindings, request=trace.request)
    eng = None
    steps = []
    nv = ne = nu = nt = 0
    last = len(obs) - 1
    for n, o in enumerate(obs):
        o.amend = None
        kept.observations.append(o)
        if eng is None:
            eng = _VersionEngine(c0, kept, chain, tracker, declared_actors(info.sos))
            eng.ev.known = set(names)
            before = {"norms": {x.d.id: ["inactive", "pending"] for x in eng.norms},
                      "assume": [(id(i), "pending") for i in eng.items["assume"]],
                      "guarantee": [(id(i), "pending") for i in eng.items["guarantee"]]}
        elif eng.lifecycle is not None:
            eng._fill_states(n)
        ended = eng._step(n, n == last)
        eng._finish_items()
        snap = {
            "norms": {x.d.id: [x.state, x.verdict] for x in eng.norms},
            "assume": [_item_mark("assume", i) for i in eng.items["assume"]],
            "guarantee": [_item_mark("guarantee", i) for i in eng.items["guarantee"]],
            "violations": [[v["norm"], v["verdict"], v["reparation_activated"], v["transition"],
                            v["severity"], v["sanction"]] for v in eng.violations[nv:]],
            "events": [[e["name"], e["performer"]] for e in eng.inst_events[ne:]],
            "unauthorised": [[u["act"], u["performer"]] for u in eng.unauthorised[nu:]],
            "powers": [],
            "changes": _vchanges(before, eng),
            "next_deadline": _next_deadline(eng, o.t),
            "ended": eng.ended_at is not None,
        }
        for entry in eng.timeline[nt:]:
            if entry["kind"] == "power":
                m = _POWER_RE.match(entry["text"])
                snap["powers"].append([m.group(2), m.group(1), m.group(3)])
        steps.append(snap)
        before = _vmarks(eng)
        nv, ne, nu = len(eng.violations), len(eng.inst_events), len(eng.unauthorised)
        nt = len(eng.timeline)
        if ended:
            break
    effects = sorted({e["effect"] for a in eng.amendments for e in a["effects"]})
    return {"steps": steps, "quantities": sorted(names), "follows": tracker.follows,
            "effects": effects}


def python_monitor(soses: list, tmp: Path, name: str):
    """(the norms monitor module of the Python target for the first version,
    the models of the other versions) of a run."""
    import importlib.util
    from .codegen.norms_monitor_gen import build_model, generate_norms_monitor_module
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"{name}.py"
    path.write_text(generate_norms_monitor_module(soses[0]), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    models = [json.loads(json.dumps(build_model(s))) for s in soses[1:]]
    return mod, models


def _change(c: dict) -> list:
    if c["kind"] == "norm":
        return ["norm", c["id"], c["previous_state"], c["previous_verdict"], c["state"],
                c["verdict"]]
    field = "status" if c["kind"] == "assumption" else "verdict"
    return [c["kind"], c["index"], c["previous"], c[field]]


def reference_monitor(mod, models: list, lines: list, contract: str | None = None) -> dict:
    """The steps of the norms monitor of the Python target with run_versions
    (`mod`, `models`, see python_monitor) on a trace, observation by
    observation, as reference_versions gives them; the end of the instance at
    the last observation is part of its step. For versions with regimes,
    which reference_versions does not take. {"error": text} when the
    monitor refuses the trace (replay)."""
    recs = records(lines)
    try:
        mod.replay(lines, contract, run_versions=models)
    except Exception as e:                    # the trace is refused
        return {"error": str(e), "never": "is not in force at any observation" in str(e)}
    probe = mod.NormsMonitor(contract, run_versions=models)
    count = 0
    for rec in recs:
        probe.observe(rec)
        count += 1
        if probe.ended:
            break
    trace = mod.parse_trace_versions(lines, chain=probe._chain,
                                     bindings=mod.chain_regimes(probe._chain))
    inside = trace.observations[:count]
    names = sorted(inside[-1].values) if inside else []
    m = mod.NormsMonitor(contract, quantities=inside[-1].values if inside else (),
                         run_versions=models)
    steps = []
    counts = [0, 0, 0, 0]
    last = len(recs) - 1

    def snap(changes: list) -> dict:
        eng = m._engine
        if eng is None:
            out = {"norms": {}, "assume": [], "guarantee": [], "violations": [], "events": [],
                   "unauthorised": [], "powers": []}
        else:
            out = {
                "norms": {x.d.id: [x.state, x.verdict] for x in eng.norms},
                "assume": [_item_mark("assume", i) for i in eng.items["assume"]],
                "guarantee": [_item_mark("guarantee", i) for i in eng.items["guarantee"]],
                "violations": [[v["norm"], v["verdict"], v["reparation_activated"],
                                v["transition"], v["severity"], v["sanction"]]
                               for v in eng.violations[counts[0]:]],
                "events": [[e["name"], e["performer"]] for e in eng.inst_events[counts[1]:]],
                "unauthorised": [[u["act"], u["performer"]] for u in eng.unauthorised[counts[2]:]],
                "powers": [],
            }
            for entry in eng.timeline[counts[3]:]:
                if entry["kind"] == "power":
                    p = _POWER_RE.match(entry["text"])
                    out["powers"].append([p.group(2), p.group(1), p.group(3)])
            counts[:] = [len(eng.violations), len(eng.inst_events), len(eng.unauthorised),
                         len(eng.timeline)]
        out["changes"] = sorted((_change(c) for c in changes), key=json.dumps)
        out["next_deadline"] = _round(m.next_deadline()) if m.started else None
        out["ended"] = m.ended
        return out

    out_steps = 0
    for k, rec in enumerate(recs):
        changes = m.observe(rec)
        out_steps += 0 if m.in_force else 1
        st = snap(changes)
        if k == last and not m.ended and rec.get("end") is not False:
            f = snap(m.end())
            f["violations"] = st["violations"] + f["violations"]
            for key in ("events", "unauthorised", "powers"):
                f[key] = st[key] + f[key]
            f["changes"] = _merge(st["changes"], f["changes"])
            st = f
        steps.append(st)
        if m.ended:
            break
    tracker = m._tracker
    return {"steps": steps, "quantities": names, "out": out_steps,
            "follows": tracker is not None and tracker.follows != tracker.started,
            "effects": sorted({e["effect"] for a in (m._engine.amendments if m._engine else [])
                               for e in a["effects"]})}


def name_versions(lines: list, chain) -> list:
    """The lines with the key ``version`` where the version in force changes
    by the effective times of `chain` (a VersionChain with a time base): the
    part of the caller of the Rego and Solidity monitors, which do not know
    the effective times (K.11). The first observation names its version
    unless it is the first of the run."""
    from .norms_eval import _version_in_force
    out, current = [], None
    for line in lines:
        if not line.strip():
            continue
        rec = json.loads(line)
        k = _version_in_force(chain, current, rec["t"], rec.get("version"))
        if k != (0 if current is None else current):
            rec["version"] = chain.infos[k].name
            line = json.dumps(rec)
        current = k
        out.append(line)
    return out


def _seconds(x) -> str:
    """A number of seconds of the time base as the command line of the
    Python monitor takes it."""
    from fractions import Fraction
    x = Fraction(x)
    return str(Decimal(x.numerator) / Decimal(x.denominator))


def sol_run_versions(lines: list, quantities: list) -> dict:
    """A trace that names versions (and regimes) as the calls of the
    Solidity monitor: setRegime and setVersion before the observation that
    names one."""
    recs = records(lines)
    run = sol_run([json.dumps({k: v for k, v in r.items() if k not in ("version", "regime")})
                   for r in recs], quantities)
    for st, rec in zip(run["steps"], recs):
        for key in ("version", "regime"):
            if key in rec:
                st[key] = rec[key]
    return run


def _sol_snapshot_versions(r: dict) -> dict:
    """A result of the EVM as a snapshot of reference_versions: the norms by
    the ids the monitor has after the step; 255 is no state (a norm new in
    the version, or removed by it)."""
    if "error" in r:
        return {"error": r["error"]}
    states = STATES + [None] * (256 - len(STATES))
    verdicts = VERDICTS + [None] * (256 - len(VERDICTS))
    snap = sol_snapshot(dict(r, logs=[x for x in r["logs"] if x[0] != "NormChanged"]),
                        r["ids"], set())
    for name, vals in r["logs"]:
        if name == "NormChanged":
            snap["changes"].append(["norm", vals[1], states[vals[4]], verdicts[vals[5]],
                                    states[vals[2]], verdicts[vals[3]]])
    snap["changes"] = sorted(snap["changes"], key=json.dumps)
    return snap


def sol_results_versions(raw: list, runs: list) -> list:
    """The EVM results of a monitor with versions as the snapshots `compare` reads."""
    out = []
    for results, run in zip(raw, runs):
        snaps = [_sol_snapshot_versions(r) for r in results]
        if run["steps"] and "finish" in run["steps"][-1] and len(results) == len(run["steps"]):
            out.append({"steps": snaps[:-1], "finish": snaps[-1]})
        else:
            out.append({"steps": snaps, "finish": None})
    return out


def compare_never(refs: list, got: list) -> list:
    """`compare`; for a trace that never has the contract in force and does
    not end the instance (an error of the reference, which only the end of
    the trace shows), the monitor reports nothing and refuses nothing."""
    bad = []
    for i, (r, g) in enumerate(zip(refs, got)):
        if r.get("never") and (any(st.get("error") for st in g["steps"])
                               or any(st["changes"] or st["ended"] for st in g["steps"])):
            bad.append((i, "the monitor reports while the contract is never in force", g))
    return bad + compare([{"steps": []} if r.get("never") else r for r in refs], got)


# --- cadl norms-replay ------------------------------------------------------------------

TARGETS = ("python", "opa", "solidity")


def _verdicts(snap: dict) -> dict:
    return {nid: sv[1] for nid, sv in snap["norms"].items()}


def _last(run: dict) -> dict | None:
    """The last report of a monitor: the finish, or the last step."""
    if run.get("finish"):
        return run["finish"]
    steps = [s for s in run["steps"] if "error" not in s]
    return steps[-1] if steps else None


def _difference(ref: dict, bad: tuple) -> dict:
    """A mismatch of `compare` as data: where, what was expected, what the
    monitor reported (only the keys that differ)."""
    if len(bad) == 3:
        detail = bad[2].get("error") if isinstance(bad[2], dict) else bad[2]
        return {"step": None, "reason": bad[1], "detail": detail}
    _, k, want, have = bad
    keys = [key for key in want if want.get(key) != have.get(key)]
    return {"step": k + 1, "reason": "the monitor reports otherwise",
            "expected": {key: want.get(key) for key in keys},
            "monitor": {key: have.get(key) for key in keys}}


def _python_run(contract: str, trace: Path, out: Path, models: list = (),
                timing: list = ()) -> dict:
    """The generated norms_monitor.py on its own command line; `models` are
    the files of the models of the other versions of the run, `timing` the
    options of its time base."""
    extra = [x for m in models for x in ("--run-version", str(m))] + list(timing)
    proc = subprocess.run([sys.executable, "-I", str(out / "norms_monitor.py"), str(trace),
                           "--contract", contract, "--format", "json", *extra],
                          capture_output=True, text=True)
    if proc.returncode not in (0, 1):
        return {"error": (proc.stderr or proc.stdout).strip()[-1000:]}
    result = json.loads(proc.stdout)
    return {"verdicts": {n["id"]: n["verdict"] for n in result["norms"]}}


def _tools(targets: list, opa: str | None, solc: str | None, evm: str | None) -> dict:
    """What each target needs, found or not: {target: (ok, reason)}."""
    out = {}
    for t in targets:
        if t == "python":
            out[t] = (True, None)
        elif t == "opa":
            ok = opa is not None and Path(opa).exists()
            out[t] = (ok, None if ok else "the opa binary is not found (--opa or PATH)")
        else:
            if solc is None or not Path(solc).exists():
                out[t] = (False, "solc is not found (--solc, CADL_SOLC, PATH or ~/.solcx)")
            elif evm is None:
                out[t] = (False, "no EVM: name a Python that has eth-tester[py-evm] "
                                 "(--evm-python or CADL_EVM_PYTHON)")
            else:
                out[t] = (True, None)
    return out


def _check_evm(py: str | None) -> str | None:
    if py is None or not Path(py).exists():
        return None
    proc = subprocess.run([py, "-c", "import eth_tester, eth_abi, eth.vm"],
                          capture_output=True, text=True)
    return py if proc.returncode == 0 else None


def replay_files(cadl_path, trace_paths: list, contract_id: str | None = None,
                 targets: list | None = None, opa: str | None = None,
                 solc: str | None = None, evm: str | None = None,
                 keep: str | None = None, version_paths: list = (),
                 base=None) -> dict:
    """Run the norms monitors that `cadl codegen` generates for one contract
    of a file on recorded traces and compare them with `cadl norms-eval`.
    `version_paths` are the other versions of the run (Appendix K, K.11):
    the monitors are generated with them (`cadl codegen --version`) and the
    traces name the version in force with the key ``version``. With `base`,
    the time base of the run (a TimeBase), norms-eval and the Python monitor
    take it, and the Rego and Solidity monitors get the key ``version``
    where the version in force changes by the effective times.

    For each trace and target the status is one of
      same        the monitor reports what norms-eval reports (python: the
                  verdicts at the end; opa and solidity: every report after
                  every observation, and the end)
      different   it does not; "difference" says where and how
      refused     the trace cannot be passed to the monitor (a list or an
                  object as a value; for solidity a number with more than
                  six decimals); a monitor that refuses at run time an
                  observation that norms-eval reads is "different"
    A target that cannot run (no tool, or no monitor for the contract) is
    listed under "targets" with the reason and has no status.
    """
    from .codegen import generate, norms_monitors
    from .codegen.norms_ir import regime_data
    from .codegen.norms_monitor_gen import build_model
    from .codegen.opa.norms_monitor_rego import monitor_package
    from .codegen.solidity.norms_monitor_sol import monitor_name
    from .norms_eval import evaluate_files, load_version

    targets = list(dict.fromkeys(targets or TARGETS))
    sos_path = Path(cadl_path)
    sos = load_version(sos_path)
    contract = select_contract(sos, contract_id)
    cid = contract.id
    version_paths = [Path(v) for v in version_paths]
    versions = [load_version(v) for v in version_paths]
    regimes = any(regime_data(s, c) is not None for s in [sos] + versions
                  for c in s.contracts if c.id == cid)
    # a file with regimes: whose regimes all have the contract in force: the
    # monitors are those of the file without the block, and do not take the
    # key "regime" (codegen.norms_ir.regime_data)
    from .norms_eval import regime_bindings
    drop_regime = not regimes and any(regime_bindings(s) is not None for s in [sos] + versions)
    if base is not None and not base.given:
        base = None
    chain = None
    if versions and base is not None:
        from .norms_eval import VersionChain, version_info
        chain = VersionChain([version_info(s) for s in [sos] + versions], base)
    timing: list = []
    if base is not None:
        if base.period is not None:
            timing += ["--period", _seconds(base.period), "--origin", _seconds(base.origin)]
        if base.epoch:
            timing.append("--epoch")
    opa = opa or opa_binary()
    solc = solc or solc_binary()
    evm = _check_evm(evm or os.environ.get("CADL_EVM_PYTHON"))
    found = _tools(targets, opa, solc, evm)

    traces = []
    for p in trace_paths:
        p = Path(p)
        if not p.exists():
            raise NormsEvalError(f"File not found: {p}")
        lines = p.read_text(encoding="utf-8").splitlines()
        notes: list = []
        try:
            ne = evaluate_files(sos_path, p, cid, version_paths, base, notes)
            ne_v = {n["id"]: n["verdict"] for n in ne["norms"]}
            if chain is not None:
                lines = name_versions(lines, chain)
            if drop_regime:
                lines = [json.dumps({k: v for k, v in json.loads(x).items() if k != "regime"})
                         for x in lines if x.strip()]
        except TraceError as e:
            ne_v = {"error": f"trace error: {e}"}
        except NormsEvalError as e:
            ne_v = {"error": str(e)}
        traces.append({"trace": str(p), "lines": lines, "norms_eval": ne_v, "targets": {}})

    work = Path(keep) if keep else Path(tempfile.mkdtemp(prefix="cadl-norms-replay-"))
    work.mkdir(parents=True, exist_ok=True)
    info: dict = {}
    try:
        for t in targets:
            ok, reason = found[t]
            info[t] = {"ran": False, "reason": reason}
            if not ok:
                continue
            if t == "python":
                out = work / "python"
                generate(sos, out, target="python")
                if not (out / "norms_monitor.py").exists():
                    info[t]["reason"] = "the python target wrote no norms_monitor.py"
                    continue
                info[t] = {"ran": True, "monitor": str(out / "norms_monitor.py")}
                models = []
                for k, v in enumerate(versions, start=2):
                    models.append(out / f"run_version_{k}.json")
                    models[-1].write_text(json.dumps(build_model(v)), encoding="utf-8")
                for tr in traces:
                    if "error" in tr["norms_eval"]:
                        continue
                    r = _python_run(cid, Path(tr["trace"]), out, models, timing)
                    if "error" in r:
                        tr["targets"][t] = {"status": "different", "difference": {
                            "step": None, "reason": "the monitor refused the trace",
                            "detail": r["error"]}}
                    elif r["verdicts"] == tr["norms_eval"]:
                        tr["targets"][t] = {"status": "same", "verdicts": r["verdicts"]}
                    else:
                        tr["targets"][t] = {"status": "different", "verdicts": r["verdicts"],
                                            "difference": {"step": "end",
                                                           "expected": tr["norms_eval"],
                                                           "monitor": r["verdicts"]}}
                continue

            ms = [x for x in norms_monitors(sos, t, versions or None) if x["contract"] == cid]
            if not ms:
                info[t]["reason"] = "the target generates no norms monitor for the file"
                continue
            m = ms[0]
            if m["text"] is None:
                info[t]["reason"] = "no monitor for the contract: " + "; ".join(m["reasons"])
                continue
            if versions and m["left_out"]:
                info[t]["reason"] = ("the monitor leaves out items, which are not compared "
                                     "with versions: " + "; ".join(
                                         f"{k} {p}: {r}" for k, p, _, r in m["left_out"]))
                continue
            skip = {pos - 1 for key, pos, _, _ in m["left_out"] if key == "guarantee"}
            out = work / t
            out.mkdir(parents=True, exist_ok=True)
            (out / m["file"]).write_text(m["text"], encoding="utf-8")
            info[t] = {"ran": True, "monitor": str(out / m["file"]),
                       "left_out": [f"{k} {p}: {r}" for k, p, _, r in m["left_out"]]}
            jobs = []
            pm = None
            for tr in traces:
                if "error" in tr["norms_eval"]:
                    continue
                if not scalar_values(tr["lines"]):
                    tr["targets"][t] = {"status": "refused", "detail":
                                        "the trace has a list or an object as a value, which "
                                        "the Rego and Solidity monitors do not take"}
                    continue
                if t == "solidity" and not six_decimals(tr["lines"]):
                    tr["targets"][t] = {"status": "refused", "detail":
                                        "a number of the trace has more than six decimals, "
                                        "which the Solidity monitor does not take"}
                    continue
                if versions and regimes:
                    if pm is None:
                        pm = python_monitor([sos] + versions, out / "reference",
                                            f"cadl_replay_reference_{os.getpid()}_{id(out)}")
                    ref = reference_monitor(*pm, tr["lines"], cid)
                elif versions:
                    ref = reference_versions([sos] + versions, tr["lines"], cid)
                elif regimes:
                    ref = reference_regimes(sos, tr["lines"], cid, skip)
                else:
                    ref = reference(sos, tr["lines"], cid, skip)
                if "error" in ref:
                    tr["targets"][t] = {"status": "refused", "detail":
                                        "the reference of the observations cannot be computed: "
                                        + ref["error"]}
                    continue
                jobs.append((tr, ref))
            if not jobs:
                continue
            refs = [r for _, r in jobs]
            if t == "opa":
                got = run_opa(m["text"], monitor_package(cid), [tr["lines"] for tr, _ in jobs],
                              refs, out / "run", opa=opa)
            else:
                compiled = compile_solidity(m["text"], m["file"], out / "run", solc=solc)
                conv = sol_run_versions if versions else sol_run_regimes if regimes else sol_run
                runs = [conv(tr["lines"], ref.get("quantities", [])) for tr, ref in jobs]
                name = monitor_name(cid)
                shared = None
                if m.get("shared"):
                    # the shared model (the default since 0.3.55): the data
                    # contracts and the factory, which makes a clone per run
                    data = sorted((k for k in compiled if k.startswith(f"Monitor.sol:{name}Data")),
                                  key=lambda k: int(k.rsplit("Data", 1)[1]))
                    shared = {"data": data, "factory": "Monitor.sol:CadlNormsMonitorFactory"}
                raw = run_evm(compiled, f"Monitor.sol:{name}", runs, out / "run",
                              ctor_args=2 if regimes or versions else 1, ids=bool(versions),
                              evm=evm, shared=shared)
                got = (sol_results_versions(raw, runs) if versions
                       else sol_results(raw, runs, [n.id for n in contract.norms], skip))
            for (tr, ref), g in zip(jobs, got):
                bad = compare_never([ref], [g]) if versions else compare([ref], [g])
                last = _last(g)
                entry: dict = {"verdicts": _verdicts(last) if last and "norms" in last else None}
                if not bad:
                    entry["status"] = "same"
                else:
                    entry.update(status="different", difference=_difference(ref, bad[0]))
                tr["targets"][t] = entry
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)
            for i in info.values():
                if "monitor" in i:
                    i["monitor"] = Path(i["monitor"]).name

    summary = {t: {"same": 0, "different": 0, "refused": 0} for t in targets if info[t]["ran"]}
    for tr in traces:
        for t, e in tr["targets"].items():
            summary[t][e["status"]] += 1
    for tr in traces:
        del tr["lines"]
    ok = all(s["different"] == 0 for s in summary.values())
    return {"file": str(sos_path), "versions": [str(v) for v in version_paths],
            "contract": cid, "regimes": regimes, "targets": info,
            "traces": traces, "summary": summary, "ok": ok}


def format_text(result: dict) -> str:
    lines = [f"Contract {result['contract']} of {result['file']}"]
    if result.get("versions"):
        lines[0] += f" with the versions {', '.join(result['versions'])}"
    for t, i in result["targets"].items():
        if i["ran"]:
            extra = f" (left out: {'; '.join(i['left_out'])})" if i.get("left_out") else ""
            lines.append(f"  {t}: {i['monitor']}{extra}")
        else:
            lines.append(f"  {t}: not run, {i['reason']}")
    lines.append("")
    for tr in result["traces"]:
        name = tr["trace"]
        if "error" in tr["norms_eval"]:
            lines.append(f"{name}: norms-eval refuses the trace: {tr['norms_eval']['error']}")
            continue
        marks = ", ".join(f"{t} {e['status']}" for t, e in tr["targets"].items())
        lines.append(f"{name}: {marks or 'no target ran'}")
        for t, e in tr["targets"].items():
            if e["status"] == "refused":
                lines.append(f"  {t}: {e.get('detail')}")
            elif e["status"] == "different":
                d = e["difference"]
                where = "at the end" if d.get("step") == "end" else (
                    f"after observation {d['step']}" if d.get("step") else "")
                lines.append(f"  {t} differs {where}: {d.get('reason', '')}".rstrip(": "))
                if "expected" in d:
                    lines.append(f"    norms-eval: {json.dumps(d['expected'], ensure_ascii=False)}")
                    lines.append(f"    {t}: {json.dumps(d['monitor'], ensure_ascii=False)}")
                elif d.get("detail"):
                    lines.append(f"    {d['detail']}")
    lines.append("")
    for t, s in result["summary"].items():
        lines.append(f"{t}: {s['same']} same, {s['different']} different, "
                     f"{s['refused']} refused")
    return "\n".join(lines)
