"""The Solidity norms monitor with a shared model (cadl 0.3.55,
docs/design/solidity-shared-model.md): the model in data contracts, each
instance an EIP-1167 clone. The same traces give the same states and
verdicts as the reference evaluator (`cadl norms-eval`), as for the
monitor per instance."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

import tests.norms_targets_support as S
from cadl.codegen.norms_split import norm_groups, part_of, sos_with
from cadl.codegen.solidity import norms_monitor_compiled as C
from cadl.codegen.solidity.norms_monitor_sol import monitor_name
from cadl.codegen.solidity.norms_monitor_shared import (
    CHUNK, abi_encode, blob, chunks, generate_shared, model_of, records, shared_runtime,
)
from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol
from cadl.parser import parse_file

from tests.test_norms_monitor import _RICH, _ROBOT, EXAMPLE, RICH, _random_trace
from tests.test_norms_monitor_targets import _ex_traces, _memoize_parser, _count, needs_evm


_LAST_COMPILED: list = []  # the contracts of the last _evm_shared
_RAW: list = []          # the raw results of the last _evm_shared, for the gas


def _evm_shared(sos, traces: list, tmp: Path, contract=None) -> tuple:
    contract = contract or sos.contracts[0]
    name = monitor_name(contract.id)
    refs = [S.reference(sos, lines) for lines in traces]
    text = generate_shared(sos, contract)
    compiled = S.compile_solidity(text, name, tmp)
    assert compiled[f"Monitor.sol:{name}"]["runtime"] <= shared_runtime(text)
    _LAST_COMPILED[:] = list(compiled)
    data = sorted((k for k in compiled if k.startswith(f"Monitor.sol:{name}Data")),
                  key=lambda k: int(k.rsplit("Data", 1)[1]))
    runs = [S.sol_run(lines, r.get("quantities", [])) for lines, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{name}", runs, tmp,
                    shared={"data": data, "factory": "Monitor.sol:CadlNormsMonitorFactory"})
    _RAW[:] = [raw]
    got = S.sol_results(raw, runs, [n.id for n in contract.norms])
    return refs, got


def test_the_abi_encoding_of_a_struct():
    """abi.encode((uint8, string, uint256[])) as solc writes it."""
    enc = abi_encode([("tuple", ["uint", "string", ("array", "uint")])], [[7, "ab", [1, 2]]])
    words = [enc[i:i + 32].hex() for i in range(0, len(enc), 32)]
    assert int(words[0], 16) == 0x20                       # the struct is dynamic
    assert int(words[1], 16) == 7 and int(words[2], 16) == 0x60 and int(words[3], 16) == 0xa0
    assert int(words[4], 16) == 2 and words[5].startswith("6162")
    assert [int(w, 16) for w in words[6:]] == [2, 1, 2]


def test_the_model_is_the_one_of_the_constructor():
    sos = parse_file(EXAMPLE)
    c = sos.contracts[0]
    md = model_of(generate_norms_monitor_sol(sos, c))
    assert [d[0].decode() for d in md["norms"]] == [n.id for n in c.norms]
    assert md["contractId"].decode() == c.id and md["hasLifecycle"]
    recs = records(md)
    data = blob(recs)
    # the table of a kind gives its count and the offsets of its records
    tab = int.from_bytes(data[4 * 3:4 * 3 + 4], "big")
    assert int.from_bytes(data[tab:tab + 4], "big") == len(c.norms)
    first = int.from_bytes(data[tab + 4:tab + 8], "big")
    assert data[first:first + len(recs[3][0])] == recs[3][0]
    assert b"".join(chunks(data)) == data and all(len(x) <= CHUNK for x in chunks(data))


@needs_evm
def test_evm_example_traces(tmp_path):
    refs, got = _evm_shared(parse_file(EXAMPLE), _ex_traces(), tmp_path)
    assert S.compare(refs, got) == []


RANDOM = [("robot_delivery", EXAMPLE, _ROBOT, 20261121), ("rich", RICH, _RICH, 20261122)]


@needs_evm
@pytest.mark.parametrize("name,path,vocab,seed", RANDOM, ids=[r[0] for r in RANDOM])
def test_evm_random_traces(name, path, vocab, seed, tmp_path, monkeypatch):
    """The random traces of the monitor per instance; the rich contract has
    contents with two or more temporal operators and General ones, whose
    operators the clone copies at their first use."""
    _memoize_parser(monkeypatch)
    sos = parse_file(path)
    rng = random.Random(seed + 100)
    traces = [_random_trace(rng, vocab) for _ in range(_count(6))]
    refs, got = _evm_shared(sos, traces, tmp_path)
    assert S.compare(refs, got) == []


@needs_evm
@pytest.mark.parametrize("nodes,terms", [(3, 2), (0, 0)], ids=["many_libraries", "interpreted"])
def test_evm_compiled_contents_in_libraries(nodes, terms, tmp_path, monkeypatch):
    """The compiled contents and terms split into many libraries (3 nodes,
    2 terms each), and none compiled (the interpreter alone), on the random
    traces of the rich contract."""
    _memoize_parser(monkeypatch)
    monkeypatch.setattr(C, "NODES_PER_LIBRARY", nodes)
    monkeypatch.setattr(C, "TERMS_PER_LIBRARY", terms)
    sos = parse_file(RICH)
    rng = random.Random(20261207)
    traces = [_random_trace(rng, _RICH) for _ in range(_count(4))]
    refs, got = _evm_shared(sos, traces, tmp_path)
    assert S.compare(refs, got) == []
    libs = [x for x in _LAST_COMPILED if "CadlNormsCompiled" in x or "CadlNormsTerms" in x]
    assert (len(libs) > 4) if nodes else libs == []


@needs_evm
def test_evm_values_beyond_one_word(tmp_path, monkeypatch):
    """A value of a quantity is one storage word with the number as int128;
    a string, or a number beyond int128 (here 10**33 and -10**40 times
    10**6), is kept apart (EvalData.wide), and the values read back are
    the same as `cadl norms-eval` reads, also after earlier ones are pruned."""
    _memoize_parser(monkeypatch)
    vocab = dict(_RICH, values=dict(_RICH["values"]))
    vocab["values"]["R[1].load"] = [0, 10**33, -(10**33), 9, 12, None]
    vocab["values"]["R[1].temp"] = [20, 10**40, -(10**40), 95, None]
    vocab["values"]["demand"] = [0, 2**130, 4, None]
    sos = parse_file(RICH)
    rng = random.Random(20261209)
    traces = [_random_trace(rng, vocab) for _ in range(_count(4))]
    refs, got = _evm_shared(sos, traces, tmp_path)
    assert S.compare(refs, got) == []


def test_compiled_roots_read_only_values():
    """A compiled root and the nodes below it are literals, names, quantities,
    the request, NOT, AND, OR, comparisons and IN; every other node is
    interpreted, and every node of a compiled subtree has a function."""
    sos = parse_file(RICH)
    md = model_of(generate_norms_monitor_sol(sos, sos.contracts[0]))
    text, nlibs = C.compiled(md)
    below = {i for r in C.roots(md) for i in C._subtree(md, r)}
    assert below and nlibs >= 1
    for i, x in enumerate(md["nodes"]):
        if i in below:
            assert x[0] <= C.OP_IN and (x[0] not in (C.OP_SYM, C.OP_MEM) or x[5] in (C.I_NONE, C.I_LIT))
            assert f"function n{i}(" in text
        else:
            assert f"function n{i}(" not in text
    terms, _ = C.compiled_terms(md)
    for j, t in enumerate(md["terms"]):
        assert (f"function t{j}(" in terms) == (t[0] in (C.T_EVENT, C.T_MESSAGE))


@needs_evm
def test_evm_every_part_with_a_shared_model(tmp_path, monkeypatch):
    """Each part of a split contract (cadl.codegen.norms_split), with a
    shared model, decides its norms as `cadl norms-eval` does on the part,
    which decides them as on the whole contract (test_norms_monitor_split.py)."""
    _memoize_parser(monkeypatch)
    sos = parse_file(EXAMPLE)
    c = sos.contracts[0]
    rng = random.Random(20261208)
    traces = [_random_trace(rng, _ROBOT) for _ in range(_count(4))]
    for k, g in enumerate(norm_groups([c])):
        psos = sos_with(sos, part_of(c, g, k == 0))
        refs, got = _evm_shared(psos, traces, tmp_path / f"p{k}")
        assert S.compare(refs, got) == [], g


def test_cli_shared_model(tmp_path):
    """The shared form is the default (`--shared-model` names it): the data
    contracts, the implementation and the factory are in the monitor's file
    and the size of the model is reported; `--per-instance` gives one monitor
    per instance."""
    import subprocess
    import sys
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, "-m", "cadl.cli", "codegen", str(EXAMPLE), "-t", "solidity",
                           "--shared-model", "-o", str(out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "shared model:" in proc.stdout and "CadlNormsMonitorFactory.create(reporter)" in proc.stdout
    text = (out / "DeliverySlaNormsMonitor.sol").read_text()
    assert "contract CadlNormsMonitorFactory" in text
    assert "contract DeliverySlaNormsMonitorData0" in text
    default = subprocess.run([sys.executable, "-m", "cadl.cli", "codegen", str(EXAMPLE), "-t", "solidity",
                              "-o", str(tmp_path / "default")], capture_output=True, text=True)
    assert default.returncode == 0, default.stderr
    assert (tmp_path / "default" / "DeliverySlaNormsMonitor.sol").read_text() == text
    plain = subprocess.run([sys.executable, "-m", "cadl.cli", "codegen", str(EXAMPLE), "-t", "solidity",
                            "--per-instance", "-o", str(tmp_path / "plain")], capture_output=True, text=True)
    assert plain.returncode == 0, plain.stderr
    text = (tmp_path / "plain" / "DeliverySlaNormsMonitor.sol").read_text()
    assert "CadlNormsMonitorFactory" not in text and "--per-instance" in text


# === Regimes (A.7.1) ===============================================================

def _shared_compiled(sos, c, tmp: Path) -> tuple:
    name = monitor_name(c.id)
    text = generate_shared(sos, c)
    compiled = S.compile_solidity(text, name, tmp)
    assert compiled[f"Monitor.sol:{name}"]["runtime"] <= shared_runtime(text)
    data = sorted((k for k in compiled if k.startswith(f"Monitor.sol:{name}Data")),
                  key=lambda k: int(k.rsplit("Data", 1)[1]))
    return compiled, {"data": data, "factory": "Monitor.sol:CadlNormsMonitorFactory"}


@needs_evm
@pytest.mark.parametrize("which,seed", [("robot", 21), ("rich", 22)])
def test_evm_regimes(which, seed, tmp_path, monkeypatch):
    """The regimes in the model (kind 16): the random traces with regimes of
    test_regime_targets.py give what the reference gives, as for the
    monitor per instance; the contract is out of force in STORM."""
    from cadl.codegen.norms_ir import unsupported_items
    from cadl.codegen.solidity.norms_monitor_sol import solidity_ir
    from tests.test_regime_targets import _check, _sos, _traces
    _memoize_parser(monkeypatch)
    sos, c, vocab = _sos(which)
    rng = random.Random(seed)
    traces = _traces(rng, vocab, _count(6), keep=lambda t: S.scalar_values(t) and S.six_decimals(t))
    skip = {pos - 1 for key, pos, _, _ in unsupported_items(solidity_ir(sos, c)) if key == "guarantee"}
    refs = [S.reference_regimes(sos, t, c.id, skip) for t in traces]
    compiled, shared = _shared_compiled(sos, c, tmp_path)
    runs = [S.sol_run_regimes(t, r.get("quantities", [])) for t, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path, ctor_args=2,
                    shared=shared)
    got = S.sol_results(raw, runs, [n.id for n in c.norms], skip)
    assert _check(refs, got) == []


@needs_evm
def test_evm_regimes_orchestrator(tmp_path):
    """Only the orchestrator (the caller of create when zero) sets the
    regime, and only to a regime of the file."""
    from tests.test_regime_targets import _sos
    sos, c, _ = _sos("robot")
    compiled, shared = _shared_compiled(sos, c, tmp_path)
    good = S.sol_run_regimes([json.dumps({"t": 0, "bindings": {"i": 2}, "regime": "STORM"})], [])
    other = json.loads(json.dumps(good))
    other["steps"][0]["regime_as"] = 1
    unknown = S.sol_run_regimes([json.dumps({"t": 0, "bindings": {"i": 2}, "regime": "FOG"})], [])
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", [good, other, unknown],
                    tmp_path, ctor_args=2, shared=shared)
    assert "error" not in raw[0][0] and raw[0][0]["deadline"] == [False, 0]
    assert "only the orchestrator" in raw[1][0]["error"]
    assert "regime of the file" in raw[2][0]["error"]


def _chains(raw: list) -> list:
    return [[[x.hex() if isinstance(x, bytes) else x for x in vals]
             for r in results for name, vals in r.get("logs", []) if name == "Commitment"]
            for results in raw]


@needs_evm
@pytest.mark.parametrize("regimes", [False, True], ids=["plain", "regimes"])
def test_evm_same_commitments_as_per_instance(regimes, tmp_path, monkeypatch):
    """The shared form keeps the state of an instance in fewer words (the
    states of the norms packed, times not written until they are not
    zero, `before` of a norm closed by the end not written, an observation
    in one word), but its state hash is the one of the monitor per
    instance: the same calls give the same chain of commitments."""
    _memoize_parser(monkeypatch)
    if regimes:
        from tests.test_regime_targets import _sos, _traces
        sos, c, vocab = _sos("rich")
        rng = random.Random(23)
        traces = _traces(rng, vocab, _count(4), keep=lambda t: S.scalar_values(t) and S.six_decimals(t))
        runs = [S.sol_run_regimes(t, []) for t in traces]
    else:
        sos = parse_file(RICH)
        c = sos.contracts[0]
        rng = random.Random(20261210)
        runs = [S.sol_run(_random_trace(rng, _RICH), []) for _ in range(_count(4))]
    name = monitor_name(c.id)
    nargs = 2 if regimes else 1
    per = S.compile_solidity(generate_norms_monitor_sol(sos, c), name, tmp_path / "per")
    a = S.run_evm(per, f"Monitor.sol:{name}", runs, tmp_path / "per", ctor_args=nargs)
    compiled, shared = _shared_compiled(sos, c, tmp_path / "shared")
    b = S.run_evm(compiled, f"Monitor.sol:{name}", runs, tmp_path / "shared", ctor_args=nargs,
                  shared=shared)
    ca, cb = _chains(a), _chains(b)
    assert sum(len(x) for x in ca) > 10
    assert ca == cb


def _shared_versions_compiled(soses, tmp: Path) -> tuple:
    from cadl.codegen.solidity.norms_monitor_shared_versions import generate_shared_versions
    c = soses[0].contracts[0]
    name = monitor_name(c.id)
    text = generate_shared_versions(soses[0], c, soses[1:])
    compiled = S.compile_solidity(text, name, tmp)
    assert compiled[f"Monitor.sol:{name}"]["runtime"] <= shared_runtime(text)
    data = sorted((k for k in compiled if k.startswith(f"Monitor.sol:{name}Data")),
                  key=lambda k: int(k.rsplit("Data", 1)[1]))
    return compiled, {"data": data, "factory": "Monitor.sol:CadlNormsMonitorFactory"}


@needs_evm
@pytest.mark.parametrize("seed", [3636, 3638])
def test_evm_versions(seed, tmp_path, monkeypatch):
    """The versions of a run in the model (kinds 17 and 18): the random runs
    of versions and traces of test_version_targets.py give what the
    reference (run_versions) gives, as for the monitor per instance; every
    other run also changes the assume: and guarantee: items."""
    from tests import versions_targets_support as V
    from tests.test_version_targets import _traces
    rng = random.Random(seed)
    seen = {"traces": 0, "switched": 0, "effects": set()}
    for r in range(_count(3)):
        soses, texts, rules = V.make_run(rng, items=r % 2 == 1)
        traces = [t for t in _traces(rng, 12, len(soses), strings=True)
                  if S.scalar_values(t) and S.six_decimals(t)]
        c = soses[0].contracts[0]
        compiled, shared = _shared_versions_compiled(soses, tmp_path / f"r{r}")
        refs = [S.reference_versions(soses, t) for t in traces]
        runs = [V.sol_run_versions(t, x.get("quantities", [])) for t, x in zip(traces, refs)]
        raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path / f"r{r}",
                        ctor_args=2, ids=True, shared=shared)
        bad = S.compare_versions(refs, V.sol_results_versions(raw, runs))
        assert bad == [], (texts, traces[bad[0][0]], bad[0])
        seen["traces"] += len(traces)
        seen["switched"] += sum(1 for x in refs if x.get("follows"))
        for x in refs:
            seen["effects"].update(x.get("effects", []))
    assert seen["switched"] > 0 and "carry_over" in seen["effects"]


@needs_evm
def test_evm_versions_orchestrator(tmp_path):
    """Only the orchestrator (the caller of create when zero) sets the
    version, only to a version of the run, and not back before the
    version in force while the instance runs."""
    from tests import versions_targets_support as V
    ex = Path(__file__).parent.parent / "examples"
    v1, v2 = parse_file(ex / "amendment_norms_v1.cadl"), parse_file(ex / "amendment_norms_v2.cadl")
    c = v1.contracts[0]
    compiled, shared = _shared_versions_compiled([v1, v2], tmp_path)
    first = json.dumps({"t": 0, "bindings": {"i": 2}})
    good = V.sol_run_versions([first, json.dumps({"t": 5, "version": "2"})], [])
    other = json.loads(json.dumps(good))
    other["steps"][1]["version_as"] = 1
    unknown = V.sol_run_versions([first, json.dumps({"t": 5, "version": "9"})], [])
    back = V.sol_run_versions([json.dumps({"t": 0, "bindings": {"i": 2}, "version": "2"}),
                               json.dumps({"t": 5, "version": "1"})], [])
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", [good, other, unknown, back],
                    tmp_path, ctor_args=2, ids=True, shared=shared)
    assert all("error" not in x for x in raw[0])
    assert "only the orchestrator" in raw[1][1]["error"]
    assert "version of the run" in raw[2][1]["error"]
    assert "comes before the version in force" in raw[3][1]["error"]


def test_versions_with_regimes_are_shared():
    """A run of versions gets the shared model with `shared`, also when its
    versions have regimes."""
    from cadl.codegen import norms_monitors
    from cadl.parser import parse
    from tests.test_regime_runtime import _with_regimes
    ex = Path(__file__).parent.parent / "examples"
    v1, v2 = parse_file(ex / "amendment_norms_v1.cadl"), parse_file(ex / "amendment_norms_v2.cadl")
    [m] = norms_monitors(v1, "solidity", [v2], shared=True)
    assert m["shared"] and "function setVersion(" in m["text"]
    assert "// 1, 2; with a shared model" in m["text"]
    a = parse(_with_regimes(ex / "amendment_norms_v1.cadl", "DELIVERY_SLA"))
    [m] = norms_monitors(a, "solidity", [v2], shared=True)
    assert m["shared"] and "function setRegime(" in m["text"] and "function setVersion(" in m["text"]


@needs_evm
@pytest.mark.parametrize("seed", [3637, 3643])
def test_evm_versions_with_regimes(seed, tmp_path):
    """Versions whose regime bindings take the contract out of force (K.11,
    "Versions and regimes"), the regimes of every version in the model:
    against the norms monitor of the Python target with run_versions,
    observation by observation, as for the monitor per instance."""
    from tests import versions_targets_support as V
    from tests.test_version_targets import _early_end
    rng = random.Random(seed)
    seen = {"traces": 0, "out": 0, "switched": 0}
    for r in range(_count(3)):
        soses, texts, rules = V.make_run(rng, regimes=True, items=r % 2 == 1)
        c = soses[0].contracts[0]
        traces = []
        for _ in range(12):
            lines = [l for l in _random_trace(rng, _ROBOT) if l.strip()][:S.MAX_STEPS]
            lines = V.with_regimes(rng, V.with_versions(rng, lines, len(soses)))
            lines = _early_end(rng, lines, strings=True)
            if S.scalar_values(lines) and S.six_decimals(lines):
                traces.append(lines)
        mod, models = V.python_monitor(soses, tmp_path / f"r{r}", f"pm_svr_{seed}_{r}")
        refs = [V.reference_monitor(mod, models, t) for t in traces]
        compiled, shared = _shared_versions_compiled(soses, tmp_path / f"r{r}")
        runs = [V.sol_run_versions(t, ref.get("quantities", [])) for t, ref in zip(traces, refs)]
        raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path / f"r{r}",
                        ctor_args=2, ids=True, shared=shared)
        bad = V.compare_never(refs, V.sol_results_versions(raw, runs))
        assert bad == [], (texts, traces[bad[0][0]], bad[0])
        seen["traces"] += len(traces)
        seen["out"] += sum(1 for x in refs if x.get("out"))
        seen["switched"] += sum(1 for x in refs if x.get("follows"))
    assert seen["out"] > seen["traces"] // 4 and seen["switched"] > 0


def test_cli_shared_model_with_versions(tmp_path):
    import subprocess
    import sys
    ex = Path(__file__).parent.parent / "examples"
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, "-m", "cadl.cli", "codegen", str(ex / "amendment_norms_v2.cadl"),
                           "-t", "solidity", "--shared-model", "--version",
                           str(ex / "amendment_norms_v1.cadl"), "-o", str(out)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "CadlNormsMonitorFactory.create(reporter, orchestrator)" in proc.stdout
    assert "function setVersion(" in (out / "DeliverySlaNormsMonitor.sol").read_text()


@needs_evm
@pytest.mark.parametrize("regimes", [False, True], ids=["versions", "versions_regimes"])
def test_evm_versions_same_commitments_as_per_instance(regimes, tmp_path, monkeypatch):
    """With versions, the norms of an instance follow their definitions
    (dbase, dpx) and its items carry theirs, but the state hash is the one
    of the monitor per instance: the same chain of commitments, also with
    regimes."""
    from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol_versions
    from tests import versions_targets_support as V
    from tests.test_version_targets import _traces
    rng = random.Random(3641)
    soses, texts, rules = V.make_run(rng, items=True, regimes=regimes)
    traces = [t for t in _traces(rng, _count(8), len(soses), strings=True)
              if S.scalar_values(t) and S.six_decimals(t)]
    if regimes:
        traces = [V.with_regimes(rng, t) for t in traces]
    runs = [V.sol_run_versions(t, []) for t in traces]
    c = soses[0].contracts[0]
    name = monitor_name(c.id)
    per = S.compile_solidity(generate_norms_monitor_sol_versions(soses[0], c, soses[1:]), name,
                             tmp_path / "per")
    a = S.run_evm(per, f"Monitor.sol:{name}", runs, tmp_path / "per", ctor_args=2, ids=True)
    compiled, shared = _shared_versions_compiled(soses, tmp_path / "shared")
    b = S.run_evm(compiled, f"Monitor.sol:{name}", runs, tmp_path / "shared", ctor_args=2, ids=True,
                  shared=shared)
    ca, cb = _chains(a), _chains(b)
    assert sum(len(x) for x in ca) > 10
    assert ca == cb


@needs_evm
def test_evm_versions_with_regimes_orchestrator(tmp_path):
    """With versions and regimes, only the orchestrator sets the regime, and
    only to a regime of a version of the run."""
    from cadl.parser import parse
    from tests import versions_targets_support as V
    from tests.test_regime_runtime import _with_regimes
    ex = Path(__file__).parent.parent / "examples"
    a = parse(_with_regimes(ex / "amendment_norms_v1.cadl", "DELIVERY_SLA"))
    v2 = parse_file(ex / "amendment_norms_v2.cadl")
    c = a.contracts[0]
    compiled, shared = _shared_versions_compiled([a, v2], tmp_path)
    first = json.dumps({"t": 0, "bindings": {"i": 2}})
    good = V.sol_run_versions([first, json.dumps({"t": 5, "regime": "STORM"})], [])
    other = json.loads(json.dumps(good))
    other["steps"][1]["regime_as"] = 1
    unknown = V.sol_run_versions([first, json.dumps({"t": 5, "regime": "FOG"})], [])
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", [good, other, unknown],
                    tmp_path, ctor_args=2, ids=True, shared=shared)
    assert all("error" not in x for x in raw[0])
    assert "only the orchestrator" in raw[1][1]["error"]
    assert "regime of a version of the run" in raw[2][1]["error"]
