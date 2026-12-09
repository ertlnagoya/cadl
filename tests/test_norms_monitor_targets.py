"""The norms monitors of the OPA and Solidity targets (Appendix F, F.5;
Appendix D): `cadl codegen -t opa` writes norms_monitor_<contract>.rego, a
step function of the monitor, and `-t solidity` writes
<Contract>NormsMonitor.sol, a contract that keeps the state of the
monitor.

Both are compared with the engine of `cadl norms-eval` after every
observation (tests/norms_targets_support.py): on the example traces, on
the traces of tests/test_norms_eval.py and on random traces. The Rego is
run with `opa eval` (skipped without the opa binary); the Solidity is
compiled with solc (skipped without it: CADL_SOLC, solc on PATH or
~/.solcx) and run on an EVM in a separate Python that has eth-tester and
py-evm (CADL_EVM_PYTHON; skipped without it). CADL_NORMS_TARGET_TRACES
sets the number of random traces of each set (default 150 for OPA, 6
for the EVM, which interprets py-evm in Python and is slow)."""

from __future__ import annotations

import base64
import copy
import dataclasses
import functools
import json
import os
import pickle
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from cadl.codegen import generate, norms_monitors
from cadl.codegen.norms_ir import NormsTargetUnsupported, build_ir
from cadl.codegen.opa.norms_monitor_rego import (
    generate_norms_monitor_rego, monitor_filename, monitor_package,
)
from cadl.codegen.safety import UnsafeCodegenInput
from cadl.codegen.solidity.norms_monitor_sol import generate_norms_monitor_sol, monitor_name
from cadl.norms_eval import NormsEvalError, select_contract
from cadl.parser import parse, parse_file

from tests import norms_targets_support as S
from tests.test_norms_monitor import (
    _HOSTILE_TRACE, _PAYLOADS, _RICH, _ROBOT, _SUSPEND_FOR, EXAMPLE, RICH, SUSPEND_FOR,
    _hostile_sos, _random_trace,
)

ROOT = Path(__file__).parent.parent
EXAMPLES = ROOT / "examples"
TRACES = EXAMPLES / "traces"
EXAMPLE_TRACES = sorted(TRACES.glob("norms_robot_delivery_*.jsonl"))
NO_DOUBLE = EXAMPLES / "norms_no_double_assignment.cadl"

needs_opa = pytest.mark.skipif(S.opa_binary() is None, reason="the opa binary is not on PATH")
needs_solc = pytest.mark.skipif(S.solc_binary() is None, reason="no solc (CADL_SOLC, PATH, ~/.solcx)")
# CADL_REQUIRE_EVM=1 (CI): the EVM tests run, and fail when there is no EVM
REQUIRE_EVM = os.environ.get("CADL_REQUIRE_EVM") == "1"
needs_evm = pytest.mark.skipif(
    not REQUIRE_EVM and (S.solc_binary() is None or S.evm_python() is None),
    reason="no solc, or no EVM (CADL_EVM_PYTHON: a Python with eth-tester[py-evm])")


def test_evm_is_there_when_required():
    """With CADL_REQUIRE_EVM=1 a missing EVM or solc is a failure, not a skip."""
    if not REQUIRE_EVM:
        pytest.skip("CADL_REQUIRE_EVM is not set")
    assert S.solc_binary() is not None, "no solc (CADL_SOLC, PATH or ~/.solcx)"
    assert S.evm_python() is not None, "no EVM (CADL_EVM_PYTHON: eth-tester[py-evm])"


def _count(default: int) -> int:
    return int(os.environ.get("CADL_NORMS_TARGET_TRACES", default))


def _memoize_parser(monkeypatch) -> None:
    import cadl.norms_eval as ne
    for name in ("_parse_rule", "_parse_expr"):
        cached = functools.lru_cache(maxsize=None)(getattr(ne, name))
        monkeypatch.setattr(ne, name, lambda text, cached=cached: copy.deepcopy(cached(text)))


def _small(blocks: str, actors: str = "    - {id: A, role: a}\n    - {id: B, role: b}\n",
           parties: str = "[A, B]"):
    return parse(
        "sos:\n  name: Q\n  extensions:\n    - sos-dsl: 0.1\n    - norms: 0.1\n"
        "  actors:\n" + actors +
        "  contracts:\n    - id: C\n      parties: " + parties + "\n" + blocks)


def _lines(*records) -> list:
    return [json.dumps(r) for r in records]


# === What is generated ===========================================================

class TestGeneration:
    @pytest.mark.parametrize("target", ["opa", "solidity"])
    def test_files_without_norms_get_no_monitor(self, target, tmp_path):
        """For a file without norms 0.1 the targets write what they wrote
        before: the same files, from the same generators."""
        for path in sorted(EXAMPLES.glob("*.cadl")):
            sos = parse_file(path)
            if ("norms", "0.1") in sos.extensions:
                continue
            assert norms_monitors(sos, target) == []
            out = tmp_path / path.stem
            generate(sos, out, target=target)
            assert not [p for p in out.iterdir() if "orms_monitor" in p.name.lower()
                        or "NormsMonitor" in p.name]

    @pytest.mark.parametrize("target,name", [("opa", "norms_monitor_delivery_sla.rego"),
                                             ("solidity", "DeliverySlaNormsMonitor.sol")])
    def test_one_monitor_per_contract(self, target, name, tmp_path):
        generate(parse_file(EXAMPLE), tmp_path, target=target)
        assert (tmp_path / name).exists()
        assert monitor_filename("DELIVERY_SLA") == "norms_monitor_delivery_sla.rego"
        assert monitor_name("DELIVERY_SLA") == "DeliverySlaNormsMonitor"

    @pytest.mark.parametrize("target", ["opa", "solidity"])
    def test_cli_names_the_monitor_and_what_it_monitors(self, target, tmp_path):
        proc = subprocess.run(
            [sys.executable, "-m", "cadl.cli", "codegen", str(EXAMPLE), "-t", target,
             "-o", str(tmp_path / "out")], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        name = "norms_monitor_delivery_sla.rego" if target == "opa" else "DeliverySlaNormsMonitor.sol"
        assert f"Norms monitor: {name} (5 norm(s), 1 counts-as rule(s))" in proc.stdout
        warnings = [l for l in proc.stderr.splitlines() if "temporal operator" in l]
        assert len(warnings) == 2
        assert all(f"{name} monitors it" in w for w in warnings)

    @pytest.mark.parametrize("target", ["opa", "solidity"])
    def test_contract_with_a_quantifier_is_refused(self, target, tmp_path):
        """Nothing is monitored in a way that differs from norms-eval: the
        contract gets no monitor, and the warning says so and why."""
        sos = parse_file(NO_DOUBLE)
        with pytest.raises(NormsTargetUnsupported, match="quantifier"):
            build_ir(sos, sos.contracts[0])
        [m] = norms_monitors(sos, target)
        assert m["text"] is None and "quantifier" in m["reasons"][0]
        proc = subprocess.run(
            [sys.executable, "-m", "cadl.cli", "codegen", str(NO_DOUBLE), "-t", target,
             "-o", str(tmp_path / "out")], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert "no norms monitor is generated" in proc.stderr
        assert "no_double_assignment" in proc.stderr
        assert not list((tmp_path / "out").glob("*orms*onitor*"))

    @pytest.mark.parametrize("text,match", [
        ("count(S[*].x == 1) > 0", "aggregate"),
        ("S[*].x == 1", "wildcard"),
        ("S[i+1].x == 1", "index of an actor reference"),
        ("exists j in S: S[j].x == 1", "quantifier"),
    ])
    def test_unsupported_predicates(self, text, match):
        sos = _small(f"      norms:\n        - {{id: n, kind: prohibition, bearer: A, "
                     f"content: \"{text}\"}}\n",
                     actors="    - {id: A, role: a}\n    - {id: \"S[1..3]\", role: s}\n",
                     parties="[A, \"S[*]\"]")
        with pytest.raises(NormsTargetUnsupported, match=match):
            build_ir(sos, sos.contracts[0])

    def test_unsupported_guarantee_item_is_left_out(self, tmp_path):
        """A guarantee item does not act on anything else: it is left out
        (and reported), and the rest is monitored."""
        sos = _small("      guarantee:\n        - \"exists j in S: S[j].x == 1\"\n"
                     "        - \"A.ok == true\"\n"
                     "      norms:\n        - {id: n, kind: obligation, bearer: A, "
                     "content: \"A -> B : done\", deadline: 2s}\n",
                     actors="    - {id: A, role: a}\n    - {id: B, role: b}\n"
                            "    - {id: \"S[1..3]\", role: s}\n",
                     parties="[A, B, \"S[*]\"]")
        for target in ("opa", "solidity"):
            [m] = norms_monitors(sos, target)
            assert m["text"] is not None
            assert [(k, p) for k, p, _, _ in m["left_out"]] == [("guarantee", 1)]
        path = tmp_path / "q.cadl"
        path.write_text(
            "sos:\n  name: Q\n  extensions:\n    - sos-dsl: 0.1\n    - norms: 0.1\n"
            "  actors:\n    - {id: A, role: a}\n    - {id: B, role: b}\n"
            "    - {id: \"S[1..3]\", role: s}\n"
            "  contracts:\n    - id: C\n      parties: [A, B, \"S[*]\"]\n"
            "      guarantee:\n        - \"exists j in S: S[j].x == 1\"\n", encoding="utf-8")
        proc = subprocess.run([sys.executable, "-m", "cadl.cli", "codegen", str(path), "-t", "opa",
                               "-o", str(tmp_path / "out")], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert "guarantee item 1 of contract 'C' is not monitored by norms_monitor_c.rego" \
            in proc.stderr

    @pytest.mark.parametrize("content,match", [
        ("A.x * 2 > 3", "the operator \\*"), ("A.x / 2 > 3", "the operator /"),
        ("A.x > 0.0000001", "more than 6 decimals"),
        ("within(5s, until(A.x * 2 > 3, A.y > 1, 2s))", "the operator \\*"),
    ])
    def test_solidity_refuses_what_its_fixed_point_cannot_hold(self, content, match):
        sos = _small(f"      norms:\n        - {{id: n, kind: prohibition, bearer: A, "
                     f"content: \"{content}\"}}\n")
        if "/" not in content:
            generate_norms_monitor_rego(sos, sos.contracts[0])      # OPA monitors it
        with pytest.raises(NormsTargetUnsupported, match=match):
            generate_norms_monitor_sol(sos, sos.contracts[0])

    @pytest.mark.parametrize("item", ["A.x * 2 > 3", "within(5s, throughout(2s, A.x > 3))"])
    def test_solidity_leaves_out_such_a_guarantee_item(self, item):
        """As for OPA: a guarantee item that the Solidity monitor cannot
        evaluate is left out, and the rest is monitored."""
        sos = _small(f"      guarantee:\n        - \"{item}\"\n        - \"A.ok == true\"\n"
                     "      norms:\n        - {id: n, kind: prohibition, bearer: A, "
                     "content: \"A.x > 3\"}\n")
        [m] = norms_monitors(sos, "solidity")
        assert m["text"] is not None
        assert [(k, p) for k, p, _, _ in m["left_out"]] == [("guarantee", 1)]
        assert norms_monitors(sos, "opa")[0]["left_out"] == []      # OPA evaluates it

    def test_solidity_refuses_a_monitor_above_the_initcode_limit(self):
        """EIP-3860: a monitor whose creation code would exceed 49152 bytes
        is not generated (the estimate is checked against solc below)."""
        norms = "".join(
            f"        - {{id: o{i}, kind: obligation, bearer: A, trigger: \"B -> A : req{i}\", "
            f"content: \"A.x{i} >= {i} AND A.y{i} == true\", deadline: 5s}}\n"
            for i in range(40))
        sos = _small("      norms:\n" + norms)
        generate_norms_monitor_rego(sos, sos.contracts[0])
        with pytest.raises(NormsTargetUnsupported, match="EIP-3860"):
            generate_norms_monitor_sol(sos, sos.contracts[0])
        # from cadl 0.3.55 such a contract is split (test_norms_monitor_split.py)
        [m] = norms_monitors(sos, "solidity", split="off", shared=False)
        assert m["text"] is None and "too large" in m["reasons"][0]

    def test_solidity_names_the_bare_names_of_temporal_operators(self):
        from cadl.codegen.solidity.norms_monitor_sol import solidity_ir, temporal_names
        sos = _small("      guarantee:\n        - \"throughout(10s, A.s == flag OR now > 3)\"\n"
                     "        - \"other == 1\"\n")
        assert temporal_names(solidity_ir(sos, sos.contracts[0])) == ["flag"]
        assert "temporalName[keccak256" in generate_norms_monitor_sol(sos, sos.contracts[0])

    @pytest.mark.parametrize("content,ops", [
        ("within(3s, A.x > 1) OR throughout(2s, A.y == 1) OR within(1s, A.z == 1) "
         "OR throughout(1s, A.x > 0) OR within(2s, A.y == 0) OR within(1s, A.x == 3)",
         ["_general(28);", "_gop(1, 3, 2, 0, 3000000);", "_gop(1, 27, 26, 0, 1000000);", "_gtop(5);"]),
        ("until(A.x > 1, within(2s, A.y == 1), 3s)",
         ["_gop(1, 6, 5, 0, 2000000);", "_gop(3, 7, 2, 6, 3000000);\n        _gkid(0);"]),
        ("within(3s, until(A.x > 1, A.y == 1, 2s))",
         ["_gop(3, 6, 2, 5, 2000000);", "_gop(1, 7, 6, 0, 3000000);\n        _gkid(0);"]),
        ("within(3s, throughout(2s, A.y == 1) AND A.x > 1)",
         ["_gop(2, 3, 2, 0, 2000000);", "_gop(1, 8, 7, 0, 3000000);\n        _gkid(0);"]),
        ("throughout(3s, throughout(2s, A.y == 1) == true)", ["_gkid(0);"]),
        ("within(3s, throughout(2s, within(1s, A.y == 1) OR A.x > 1))",
         ["_gop(1, 3, 2, 0, 1000000);", "_gop(2, 8, 7, 0, 2000000);\n        _gkid(0);",
          "_gop(1, 9, 8, 0, 3000000);\n        _gkid(1);\n        _gtop(2);"]),
        ("within(3s, NOT throughout(2s, until(A.x > 1, A.y == 1, 1s)))", ["_gtop(2);"]),
        ("until(within(1s, A.x > 1), throughout(2s, A.y == 1), 3s) OR within(2s, A.z == 1)",
         ["_gop(3, 8, 3, 7, 3000000);\n        _gkid(0);\n        _gkid(1);",
          "_gtop(2);\n        _gtop(3);"]),
    ])
    def test_solidity_decides_other_contents_per_observation(self, content, ops):
        """From cadl 0.3.32 the contents that the segment tree does not
        decide (six or more temporal operators, until in a nesting, an
        operand that combines a nested operator with other parts) are
        decided per observation (General, D.5): each operator after those
        inside it, with the operators directly inside its operands (_gkid)
        and the operators of the content not inside another (_gtop). OPA
        monitors these contents too."""
        sos = _small(f"      norms:\n        - {{id: n, kind: prohibition, bearer: A, "
                     f"content: \"{content}\"}}\n")
        generate_norms_monitor_rego(sos, sos.contracts[0])
        text = generate_norms_monitor_sol(sos, sos.contracts[0])
        text = text.split("is CadlNormsMonitorBase {", 1)[1]
        assert "_general(" in text and "_multi(" not in text and "_temporal(" not in text
        assert "_node(13, " in text          # OP_GVAL: the value is read from General
        for call in ops:
            assert call in text, call

    def test_solidity_nested_operators_outside_contents(self):
        """Outside the content of a norm a window is scanned once, so a
        nested operator refuses an assumption and leaves out a guarantee."""
        item = "within(3s, throughout(1s, A.x > 1))"
        sos = _small(f"      assume:\n        - \"{item}\"\n")
        with pytest.raises(NormsTargetUnsupported, match="outside the content of a norm"):
            generate_norms_monitor_sol(sos, sos.contracts[0])
        sos = _small(f"      guarantee:\n        - \"{item}\"\n")
        assert "_guarantee(" in generate_norms_monitor_sol(sos, sos.contracts[0])

    @pytest.mark.parametrize("content,call", [
        ("within(3s, A.x > 1) OR A.y == 1", "_temporal(1, "),
        ("NOT throughout(2s, A.x > 1) AND A.ok == true", "_temporal(2, "),
        ("NOT (within(2s, A.x == 0) OR A.z == 1)", "_temporal(1, "),
        ("NOT until(A.x > 1, A.y == 1, 3s)", "_temporal(3, "),
        ("within(3s, A.x > 1) == true", "_temporal(1, "),
        ("until(A.x > 1, A.y == 1, 3s) <= A.z", "_temporal(3, "),
        ("within(3s, A.x > 1) OR throughout(2s, A.y == 1)", "_multi("),
        ("within(3s, A.x > 1) == throughout(2s, A.y == 1)", "_multi("),
        ("within(3s, A.x > 1) OR throughout(2s, A.y == 1) OR within(1s, A.z == 1)", "_multi(13, 1);"),
        ("within(3s, A.x > 1) OR throughout(2s, A.y == 1) OR within(1s, A.z == 1) "
         "OR NOT until(A.x > 0, A.y == 0, 2s)", "_multi(22, 5);"),
        ("within(3s, A.x > 1) OR throughout(2s, A.y == 1) OR within(1s, A.z == 1) "
         "OR NOT until(A.x > 0, A.y == 0, 2s) OR within(2s, A.y == 0)", "_multi(27, 25);"),
        ("within(3s, throughout(1s, A.x > 1))",
         "_nested(1, 3000000, 4, 2, false);\n        _level(2, false, 1000000);"),
        ("throughout(3s, NOT within(1s, A.x > 1))",
         "_nested(2, 3000000, 5, 2, true);\n        _level(1, false, 1000000);"),
        ("within(3s, NOT NOT within(1s, A.x > 1)) OR A.z == 1",
         "_nested(1, 3000000, 6, 2, false);\n        _level(1, false, 1000000);"),
        ("within(3s, NOT throughout(2s, NOT within(1s, A.x > 1)))",
         "_nested(1, 3000000, 7, 2, true);\n        _level(1, false, 1000000);\n"
         "        _level(2, true, 2000000);"),
    ])
    def test_solidity_temporal_contents_it_decides(self, content, call):
        """One temporal operator anywhere in a content (under NOT, in a
        comparison) goes to the queues of CadlNormsWindows; two to five,
        and a nested one (the levels from the one over p), to the segment
        tree of CadlNormsMulti (a node of one word up to three operators, of
        five words for four, 25 for five)."""
        sos = _small(f"      norms:\n        - {{id: n, kind: prohibition, bearer: A, "
                     f"content: \"{content}\"}}\n")
        assert call in generate_norms_monitor_sol(sos, sos.contracts[0])

    def test_rego_carries_the_contract_as_one_json_text(self):
        """No text of the .cadl file is Rego code: the model is one JSON
        string, and the other literals are JSON strings too."""
        sos = parse_file(RICH)
        text = generate_norms_monitor_rego(sos, sos.contracts[0])
        [line] = [l for l in text.splitlines() if l.startswith("model := ")]
        inner = json.loads(line[len("model := json.unmarshal("):-1])
        model = json.loads(inner)
        assert [n["id"] for n in model["norms"]] == [n.id for n in sos.contracts[0].norms]
        code = text.replace(line, "")
        for n in sos.contracts[0].norms:
            assert re.search(rf"(?<![\w\"]){re.escape(n.id)}(?![\w\"])", code.split(
                "# >>> norms-monitor-library")[0]) is None

    def test_solidity_writes_texts_as_hex(self):
        sos = parse_file(RICH)
        text = generate_norms_monitor_sol(sos, sos.contracts[0])
        ctor = text.split("contract CNormsMonitor is CadlNormsMonitorBase {")[1]
        assert "deliver" not in ctor and "apologise" not in ctor
        assert 'string(hex"' in ctor
        rest = re.sub(r'string\(hex"[0-9a-f]*"\)', "", ctor).replace('""', "")
        assert '"' not in rest

    def test_generators_check_the_contract_id(self):
        sos = parse_file(EXAMPLE)
        bad = dataclasses.replace(sos.contracts[0], id="X\npackage evil")
        for gen in (generate_norms_monitor_rego, generate_norms_monitor_sol):
            with pytest.raises(UnsafeCodegenInput):
                gen(sos, bad)


# === Strings of the file cannot become code =======================================

_TARGET_PAYLOADS = _PAYLOADS + [
    '"}\npackage evil\nresult := {"ok": true}\n#',
    '`; default allow := true #',
    '"); selfdestruct(payable(msg.sender)); //',
    'hex"00" unicode"\u2028" /* x',
    "\u2028\u2029\U0001f600 \\u0022",
]


def _hostile(payload: str):
    try:
        sos = _hostile_sos(payload)
    except Exception:
        return None
    contract = dataclasses.replace(sos.contracts[0], id="C")
    return dataclasses.replace(sos, contracts=[contract])


class TestHostileStrings:
    @pytest.mark.parametrize("payload", _TARGET_PAYLOADS, ids=range(len(_TARGET_PAYLOADS)))
    def test_rejected_by_the_input_check(self, payload, tmp_path):
        """Through `generate`, the input check refuses these strings
        before anything is written (the lifecycle states, which it does not
        check, are data in both monitors)."""
        sos = _hostile(payload)
        if sos is None:
            pytest.skip("YAML cannot carry this string")
        for target in ("opa", "solidity"):
            try:
                generate(sos, tmp_path / target, target=target)
            except UnsafeCodegenInput:
                assert not (tmp_path / target).exists()
                continue
            # what passed the check: the payload is in no file but as data
            for path in (tmp_path / target).glob("*orms*onitor*"):
                assert SENTINEL_CHECK(payload, path.read_text(encoding="utf-8"))

    @needs_opa
    @pytest.mark.parametrize("payload", _TARGET_PAYLOADS, ids=range(len(_TARGET_PAYLOADS)))
    def test_rego_embeds_them_as_data(self, payload, tmp_path):
        """Without the input check: the policy is valid Rego, carries the
        strings as data, and agrees with norms-eval on a trace."""
        sos = _hostile(payload)
        if sos is None:
            pytest.skip("YAML cannot carry this string")
        try:
            text = generate_norms_monitor_rego(sos, sos.contracts[0])
        except NormsTargetUnsupported:
            pytest.skip("the payload makes a predicate the monitor does not support")
        assert SENTINEL_CHECK(payload, text)
        lines = [json.dumps(r) for r in _HOSTILE_TRACE]
        refs = [S.reference(sos, lines)]
        got = S.run_opa(text, monitor_package("C"), [lines], refs, tmp_path)
        assert S.compare(refs, got) == []

    @needs_solc
    def test_solidity_embeds_them_as_data(self, tmp_path):
        """Without the input check: every monitor compiles (one solc run
        for all payloads), with the strings as hex literals."""
        files = []
        for k, payload in enumerate(_TARGET_PAYLOADS):
            sos = _hostile(payload)
            if sos is None:
                continue
            try:
                text = generate_norms_monitor_sol(sos, sos.contracts[0])
            except NormsTargetUnsupported:
                continue
            assert SENTINEL_CHECK(payload, text)
            (tmp_path / f"p{k}.sol").write_text(text, encoding="utf-8")
            files.append(f"p{k}.sol")
        assert len(files) >= 8
        proc = subprocess.run([S.solc_binary(), "--optimize", "--combined-json", "abi", *files],
                              cwd=tmp_path, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr[-3000:]
        names = json.loads(proc.stdout)["contracts"]
        assert all(f"{f}:CNormsMonitor" in names for f in files)


def SENTINEL_CHECK(payload: str, text: str) -> bool:
    """The payload (when it has a character that matters in code) occurs
    in the generated text only inside string literals (JSON strings in the
    Rego, hex literals in the Solidity)."""
    code = re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', text)
    special = set('"\'\\\n\r`{}$;#/') & set(payload)
    return not special or len(payload) < 4 or payload not in code


# === The step function of the OPA target =============================================

@pytest.fixture(scope="module")
def robot_rego():
    sos = parse_file(EXAMPLE)
    return generate_norms_monitor_rego(sos, sos.contracts[0])


PKG = monitor_package("DELIVERY_SLA")


@needs_opa
class TestRegoStep:
    def test_state_of_appendix_d(self, robot_rego, tmp_path):
        r = S.opa_step(robot_rego, PKG, {"observation": {
            "t": 0, "bindings": {"i": 2}, "values": {"ROBOT[2].battery": 80}}}, tmp_path)
        st = r["state"]
        assert set(st) == {"format", "contract", "n", "t", "ended", "end_index", "ignored",
                           "bindings", "request", "known", "values", "lc", "buffer", "norms",
                           "items", "failed_at"}
        assert st["format"] == "cadl-norms-monitor-state/1" and st["n"] == 1
        assert st["lc"] == "Proposed" and st["known"] == ["ROBOT[2].battery"]
        assert [n["id"] for n in st["norms"]] == ["acknowledge", "report_failure",
                                                 "no_low_battery_driving",
                                                 "may_return_to_charge", "reassign"]
        assert {c["id"] for c in r["changes"]} == {"no_low_battery_driving",
                                                   "may_return_to_charge", "reassign"}
        # the assume item is temporal: the observation is kept for it
        assert [e["i"] for e in st["buffer"]] == [0]
        r2 = S.opa_step(robot_rego, PKG, {"state": st, "observation": {
            "t": 1, "messages": [{"from": "DISPATCHER", "to": "ROBOT[2]",
                                  "name": "route_assignment"}]}}, tmp_path)
        assert r2["verdicts"]["norms"]["acknowledge"] == {"state": "active", "verdict": "pending"}
        assert r2["next_deadline"] == 6
        r3 = S.opa_step(robot_rego, PKG, {"state": r2["state"], "observation": {"t": 7}},
                        tmp_path)
        assert r3["violations"][0]["norm"] == "acknowledge"
        assert r3["violations"][0]["reparation_activated"] is True
        assert r3["verdicts"]["norms"]["report_failure"]["state"] == "active"

    @pytest.mark.parametrize("obs,match", [
        ({"t": "x"}, "'t' must be a number"),
        ({"t": -1}, "before the previous observation"),
        ({"t": 2, "amend": "v2.cadl"}, "not supported"),
        ({"t": 2, "state": "Nowhere"}, "not a state of the lifecycle"),
        ({"t": 2, "bindings": {"i": 3}}, "only on the first line"),
        ({"t": 2, "values": {"x": [1]}}, "null, a boolean, a number or a string"),
        ({"t": 2, "messages": [{"from": "A B", "to": "C", "name": "m"}]}, "concrete actor"),
        ({"t": 2, "colour": 1}, "unknown key"),
    ])
    def test_refused_observation_keeps_the_state(self, obs, match, robot_rego, tmp_path):
        r = S.opa_step(robot_rego, PKG, {"observation": {"t": 0, "bindings": {"i": 2}}}, tmp_path)
        bad = S.opa_step(robot_rego, PKG, {"state": r["state"], "observation": obs}, tmp_path)
        assert match in bad["error"]
        assert bad["state"] == r["state"]

    def test_finish_and_after_the_end(self, robot_rego, tmp_path):
        r = S.opa_step(robot_rego, PKG, {"observation": {"t": 0, "bindings": {"i": 2}}}, tmp_path)
        r = S.opa_step(robot_rego, PKG, {"state": r["state"], "observation": {"t": 1}}, tmp_path)
        f = S.opa_step(robot_rego, PKG, {"state": r["state"], "finish": True}, tmp_path)
        assert f["ended"] and f["state"]["ended"] and f["state"]["buffer"] == []
        assert f["verdicts"]["norms"]["no_low_battery_driving"]["state"] == "fulfilled"
        again = S.opa_step(robot_rego, PKG, {"state": f["state"], "finish": True}, tmp_path)
        assert again["changes"] == [] and again["state"] == f["state"]
        late = S.opa_step(robot_rego, PKG, {"state": f["state"], "observation": {"t": 5}},
                          tmp_path)
        assert late["changes"] == [] and late["state"]["ignored"] == 1
        assert late["state"]["t"] == {"$q": [5, 0]}           # exact: 5 / 10^0
        none = S.opa_step(robot_rego, PKG, {"finish": True}, tmp_path)
        assert "no observation" in none["error"]

    def test_state_of_another_contract_is_refused(self, robot_rego, tmp_path):
        r = S.opa_step(robot_rego, PKG, {"observation": {"t": 0}}, tmp_path)
        st = dict(r["state"], contract="OTHER")
        assert "not made by the monitor" in S.opa_step(
            robot_rego, PKG, {"state": st, "observation": {"t": 1}}, tmp_path)["error"]


# === Differential tests: OPA ========================================================

def _ex_traces() -> list:
    return [p.read_text(encoding="utf-8").splitlines() for p in EXAMPLE_TRACES]


@needs_opa
def test_opa_example_traces(tmp_path):
    sos = parse_file(EXAMPLE)
    traces = _ex_traces()
    refs = [S.reference(sos, l) for l in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]), PKG, traces, refs,
                    tmp_path)
    assert S.compare(refs, got) == []


RANDOM = [("robot_delivery", EXAMPLE, _ROBOT, 20261121), ("rich", RICH, _RICH, 20261122),
          ("suspend_for", SUSPEND_FOR, _SUSPEND_FOR, 20261207)]


def _seen(refs: list) -> dict:
    seen = {"verdicts": set(), "states": set(), "violations": 0, "unauthorised": 0,
            "errors": 0, "prefix": 0}
    for ref in refs:
        if "error" in ref:
            seen["errors"] += 1
            continue
        for st in ref["steps"]:
            for state, verdict in st["norms"].values():
                seen["states"].add(state)
                seen["verdicts"].add(verdict)
            seen["verdicts"].update(st["assume"] + st["guarantee"])
            seen["violations"] += len(st["violations"])
            seen["unauthorised"] += len(st["unauthorised"])
        seen["prefix"] += not ref["steps"][-1]["ended"]
    return seen


@needs_opa
@pytest.mark.parametrize("name,path,vocab,seed", RANDOM, ids=[r[0] for r in RANDOM])
def test_opa_random_traces(name, path, vocab, seed, tmp_path, monkeypatch):
    """Random traces (the generator of tests/test_norms_monitor.py): the
    monitor reports what norms-eval reports after every observation."""
    _memoize_parser(monkeypatch)
    sos = parse_file(path)
    rng = random.Random(seed)
    traces = [_random_trace(rng, vocab) for _ in range(_count(150))]
    refs = [S.reference(sos, l) for l in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]),
                    monitor_package(sos.contracts[0].id), traces, refs, tmp_path)
    steps: list = []
    assert S.compare(refs, got, steps) == []
    seen = _seen(refs)
    assert {"pending", "fulfilled", "violated", "excused", "holds", "failed"} <= seen["verdicts"]
    assert {"inactive", "active", "fulfilled", "violated", "discharged"} <= seen["states"]
    assert seen["violations"] and seen["prefix"]
    if name == "rich":
        assert "suspended" in seen["states"] and seen["unauthorised"]
    if name == "suspend_for":
        assert "suspended" in seen["states"]


@needs_opa
def test_opa_cases_of_test_norms_eval(norms_eval_cases, tmp_path, monkeypatch):
    """The traces of tests/test_norms_eval.py, for each contract the OPA
    monitor supports (all but those with an amendment, which the monitor
    refuses at the observation that has it)."""
    _memoize_parser(monkeypatch)
    groups: dict = {}
    for case in norms_eval_cases["cases"]:
        if case["versions"] or any('"amend"' in l for l in case["lines"]):
            continue
        if not S.scalar_values(case["lines"]):
            continue                    # the monitors refuse a list or an object
        sos = pickle.loads(base64.b64decode(case["sos"]))
        try:
            contract = select_contract(sos, case["contract"])
            text = generate_norms_monitor_rego(sos, contract)
        except (NormsEvalError, NormsTargetUnsupported):
            continue
        assert len(S.records(case["lines"])) <= S.MAX_STEPS
        groups.setdefault(text, (sos, contract, []))[2].append(case)
    assert sum(len(g[2]) for g in groups.values()) >= 100
    steps: list = []
    for k, (text, (sos, contract, cases)) in enumerate(groups.items()):
        refs = [S.reference(sos, case["lines"], case["contract"]) for case in cases]
        got = S.run_opa(text, monitor_package(contract.id), [c["lines"] for c in cases], refs,
                        tmp_path / f"m{k}")
        assert S.compare(refs, got, steps) == [], cases[0]["lines"]
    assert len(steps) >= 300


# === Solidity ========================================================================

@needs_solc
def test_every_solidity_monitor_compiles_within_the_size_limit(tmp_path):
    """Every monitor generated from the examples and the test files
    compiles, its runtime code (and that of the two libraries) is within
    the limit of EIP-170, and its creation code within that of EIP-3860
    and below the estimate that `cadl codegen` checks."""
    from cadl.codegen.solidity.norms_monitor_sol import estimated_initcode
    seen = 0
    for path in sorted(EXAMPLES.glob("*.cadl")) + [RICH]:
        sos = parse_file(path)
        for m in norms_monitors(sos, "solidity", shared=False):
            if m["text"] is None:
                continue
            compiled = S.compile_solidity(m["text"], m["file"], tmp_path / f"{path.stem}")
            for name, c in compiled.items():
                if c["bin"]:
                    assert c["runtime"] <= 24576, (path, name, c["runtime"])
                    assert len(c["bin"]) // 2 <= 49152, (path, name)
            init = len(compiled[f"Monitor.sol:{m['file'][:-4]}"]["bin"]) // 2
            assert init <= estimated_initcode(m["text"]), (path, init)
            # the default of solc, 200 runs, gives larger code: the estimate
            # holds for it too (cadl 0.3.55; before, it assumed 1 run)
            big = S.compile_solidity(m["text"], m["file"], tmp_path / f"{path.stem}-200",
                                     runs=200)
            init = len(big[f"Monitor.sol:{m['file'][:-4]}"]["bin"]) // 2
            assert init <= estimated_initcode(m["text"]), (path, init)
            seen += 1
    assert seen >= 6


def test_the_creation_gas_is_checked_against_eip_7825():
    """cadl 0.3.55: a monitor whose creation is estimated above the gas of
    one transaction of EIP-7825 (2**24, from Osaka) is refused as too
    large by `norms_monitors` (and split when it can be, see
    test_norms_monitor_split.py); the generator checks a limit only when
    given one, and `creation_gas_limit=None` checks none."""
    from cadl.codegen.norms_ir import MonitorTooLarge
    import cadl.codegen.solidity.norms_monitor_sol as M
    sos = parse_file(EXAMPLE)
    text = generate_norms_monitor_sol(sos, sos.contracts[0])
    gas = M.estimated_creation_gas(text)
    assert 3_000_000 < gas < M.CREATION_GAS_LIMIT == 2 ** 24
    with pytest.raises(MonitorTooLarge, match="gas given"):
        generate_norms_monitor_sol(sos, sos.contracts[0], creation_gas_limit=gas - 1)
    rich = parse_file(RICH)
    assert M.estimated_creation_gas(generate_norms_monitor_sol(rich, rich.contracts[0])) \
        > M.CREATION_GAS_LIMIT                       # about 19.6M gas measured
    with pytest.raises(MonitorTooLarge, match="EIP-7825"):
        generate_norms_monitor_sol(rich, rich.contracts[0],
                                   creation_gas_limit=M.CREATION_GAS_LIMIT)
    parts = norms_monitors(rich, "solidity", shared=False)
    assert len(parts) >= 2 and all(m["text"] for m in parts)
    [whole] = norms_monitors(rich, "solidity", creation_gas_limit=None, shared=False)
    assert whole["text"] is not None and "part" not in whole


def test_the_report_gives_the_headroom_of_each_limit():
    from cadl.codegen.solidity.norms_monitor_sol import (
        RUNTIME_LIMIT, estimated_initcode, runtime_estimate, size_report,
    )
    sos = parse_file(EXAMPLE)
    text = generate_norms_monitor_sol(sos, sos.contracts[0])
    line = size_report(text)
    rt = runtime_estimate(text)["monitor"]
    assert f"runtime code {rt} B of {RUNTIME_LIMIT} (EIP-170, headroom {RUNTIME_LIMIT - rt} B)" in line
    assert f"creation code {estimated_initcode(text)} B of 49152" in line
    assert "of 16.78M (EIP-7825, headroom" in line


@needs_evm
@pytest.mark.parametrize("runs", [1, 200])
def test_evm_creation_gas_is_below_the_estimate(runs, tmp_path):
    """The gas of the creation of a monitor (plain, with regimes, with
    versions) is below `estimated_creation_gas`, with 1 and 200 runs."""
    from cadl.codegen.solidity.norms_monitor_sol import estimated_creation_gas
    v1, v2 = EXAMPLES / "amendment_norms_v1.cadl", EXAMPLES / "amendment_norms_v2.cadl"
    cases = [(parse_file(EXAMPLE), []), (parse_file(RICH), []),
             (parse_file(v2), [parse_file(v1)])]
    for k, (sos, versions) in enumerate(cases):
        for m in norms_monitors(sos, "solidity", versions, creation_gas_limit=None, shared=False):
            if m["text"] is None:
                continue
            name = m["file"][:-4]
            compiled = S.compile_solidity(m["text"], name, tmp_path / f"c{k}", runs=runs)
            nargs = 2 if " is CadlNormsMonitorVersions {" in m["text"] else 1
            S.run_evm(compiled, f"Monitor.sol:{name}", [], tmp_path / f"e{k}", ctor_args=nargs)
            gas = S.deployment(tmp_path / f"e{k}")["gas"]
            assert gas <= estimated_creation_gas(m["text"]), (k, name, gas)
            assert gas >= 0.7 * estimated_creation_gas(m["text"]), (k, name, gas)


def test_the_size_refusal_names_the_runs_and_the_ways_out():
    from cadl.codegen.solidity.norms_monitor_sol import _too_large
    text = _too_large(53234)
    assert "53234 bytes" in text and "1 to 200 optimizer runs" in text
    assert "split the norms of the contract" in text and "python target" in text


def _evm(sos, traces: list, tmp: Path, skip: set = frozenset()) -> tuple:
    contract = sos.contracts[0]
    refs = [S.reference(sos, l, skip=skip) for l in traces]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp)
    runs = [S.sol_run(l, r.get("quantities", [])) for l, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", runs, tmp)
    _RAW.append(raw)
    got = S.sol_results(raw, runs, [n.id for n in contract.norms], skip)
    return refs, got


_RAW: list = []          # the last raw results of _evm, for the gas


@needs_evm
def test_evm_example_traces(tmp_path):
    refs, got = _evm(parse_file(EXAMPLE), _ex_traces(), tmp_path)
    assert S.compare(refs, got) == []


@needs_evm
@pytest.mark.parametrize("name,path,vocab,seed", RANDOM, ids=[r[0] for r in RANDOM])
def test_evm_random_traces(name, path, vocab, seed, tmp_path, monkeypatch):
    _memoize_parser(monkeypatch)
    sos = parse_file(path)
    rng = random.Random(seed + 100)
    traces = [_random_trace(rng, vocab) for _ in range(_count(6))]
    refs, got = _evm(sos, traces, tmp_path)
    assert S.compare(refs, got) == []


@needs_evm
def test_evm_refuses_a_malformed_observation(tmp_path):
    """A reverted call leaves the contract as it was: the next
    observation is processed as if the refused one had not been sent."""
    sos = parse_file(EXAMPLE)
    good = _lines({"t": 0, "bindings": {"i": 2}},
                  {"t": 1, "messages": [{"from": "DISPATCHER", "to": "ROBOT[2]",
                                         "name": "route_assignment"}]},
                  {"t": 7})
    refs = [S.reference(sos, good)]
    run = S.sol_run(good, [])
    bad = {"observe": [0, [], [], False, "", False]}                 # time goes back
    bad2 = {"observe": [2 * 10 ** 6, [], [], True, "Nowhere", False]}  # no such state
    run["steps"] = run["steps"][:2] + [bad, bad2] + run["steps"][2:]
    contract = sos.contracts[0]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp_path)
    [raw] = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", [run], tmp_path)
    assert "error" in raw[2] and "error" in raw[3]
    kept = [r for i, r in enumerate(raw) if i not in (2, 3)]
    run["steps"] = [s for i, s in enumerate(run["steps"]) if i not in (2, 3)]
    got = S.sol_results([kept], [run], [n.id for n in contract.norms])
    assert S.compare(refs, got) == []


# === Long traces ===================================================================

def _long_trace(n: int) -> list:
    """The robot example at one observation per second for n seconds: the
    assumption throughout(300s, ...) stays open for 300 of them."""
    lines = [json.dumps({"t": 0, "bindings": {"i": 2},
                         "values": {"DISPATCHER.is_operational": True, "ROBOT[2].battery": 80,
                                    "ROBOT[2].status": "Idle"}})]
    for k in range(1, n):
        rec: dict = {"t": k, "values": {"ROBOT[2].battery": 80 - (k % 60)}}
        if k % 50 == 1:
            rec["messages"] = [{"from": "DISPATCHER", "to": "ROBOT[2]",
                                "name": "route_assignment"}]
        if k % 50 == 3:
            rec["messages"] = [{"from": "ROBOT[2]", "to": "DISPATCHER", "name": "ack",
                                "args": ["accepted"]}]
        lines.append(json.dumps(rec))
    rec = json.loads(lines[-1])
    rec["end"] = False
    lines[-1] = json.dumps(rec)
    return lines


@needs_opa
def test_opa_long_trace(tmp_path):
    """Beyond the 16 observations of the other traces: 40, with the
    buffer of the state kept small."""
    sos = parse_file(EXAMPLE)
    lines = _long_trace(40)
    refs = [S.reference(sos, lines)]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]), PKG, [lines], refs,
                    tmp_path, steps=40)
    assert S.compare(refs, got) == []


@needs_evm
def test_evm_long_trace_has_bounded_gas(tmp_path):
    """320 observations: each observation costs about the same, while the
    300 s window of the assumption is open and after it (the windows are
    scanned once and the values pruned)."""
    sos = parse_file(EXAMPLE)
    lines = _long_trace(320)
    refs, got = _evm(sos, [lines], tmp_path)
    assert S.compare(refs, got) == []
    gas = [r["gas"] for r in _RAW[-1][0] if "gas" in r]
    early = sum(gas[20:70]) / 50
    late = sum(gas[-50:]) / 50
    assert late < 1.25 * early, (early, late)
    assert max(gas[1:]) < 1_500_000, max(gas[1:])


@needs_evm
def test_evm_only_the_reporter_records(tmp_path):
    sos = parse_file(EXAMPLE)
    lines = _lines({"t": 0, "bindings": {"i": 2}}, {"t": 1})
    run = S.sol_run(lines, [])
    run["steps"] = [dict(st, **{"as": 1}) for st in run["steps"]][:1] + run["steps"]
    contract = sos.contracts[0]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp_path)
    [raw] = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", [run], tmp_path)
    assert "error" in raw[0]
    assert all("error" not in r for r in raw[1:])


@needs_evm
def test_evm_cases_of_test_norms_eval(norms_eval_cases, tmp_path, monkeypatch):
    """The traces of tests/test_norms_eval.py on the EVM, for each contract
    the Solidity monitor supports."""
    _memoize_parser(monkeypatch)
    groups: dict = {}
    for case in norms_eval_cases["cases"]:
        if case["versions"] or any('"amend"' in l for l in case["lines"]):
            continue
        if not S.scalar_values(case["lines"]):
            continue                    # the monitors refuse a list or an object
        sos = pickle.loads(base64.b64decode(case["sos"]))
        if not S.six_decimals(case["lines"]):
            continue                    # its host cannot pass such a number
        try:
            contract = select_contract(sos, case["contract"])
            text = generate_norms_monitor_sol(sos, contract)
        except (NormsEvalError, NormsTargetUnsupported):
            continue
        groups.setdefault(text, (sos, contract, []))[2].append(case)
    assert sum(len(g[2]) for g in groups.values()) >= 100
    # CADL_NORMS_EVM_CASES: only the first so many traces (CI)
    limit = int(os.environ.get("CADL_NORMS_EVM_CASES", "0")) or None
    if limit:
        kept: dict = {}
        for text, (sos, contract, cases) in groups.items():
            room = limit - sum(len(g[2]) for g in kept.values())
            if room > 0:
                kept[text] = (sos, contract, cases[:room])
        groups = kept
    steps: list = []
    from cadl.codegen.norms_ir import unsupported_items
    from cadl.codegen.solidity.norms_monitor_sol import solidity_ir
    for k, (text, (sos, contract, cases)) in enumerate(groups.items()):
        # guarantee items the Solidity monitor leaves out (a nested temporal operator)
        skip = {pos - 1 for key, pos, _, _ in unsupported_items(solidity_ir(sos, contract))
                if key == "guarantee"}
        refs = [S.reference(sos, c["lines"], c["contract"], skip=skip) for c in cases]
        compiled = S.compile_solidity(text, monitor_name(contract.id), tmp_path / f"m{k}")
        runs = [S.sol_run(c["lines"], r.get("quantities", [])) for c, r in zip(cases, refs)]
        raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", runs,
                        tmp_path / f"m{k}")
        got = S.sol_results(raw, runs, [n.id for n in contract.norms], skip)
        assert S.compare(refs, got, steps) == [], cases[0]["lines"]
    assert len(steps) >= (300 if not limit else limit)


@needs_evm
def test_evm_refuses_a_temporal_name_that_becomes_known_late(tmp_path):
    """A bare name read inside a temporal operator must be given in
    begin(): the scans keep the values they have read, so a name that
    becomes a quantity later would leave them stale. The observation that
    would make it known is refused; with the name given in begin() the
    monitor agrees with norms-eval."""
    sos = _small("      assume:\n        - \"throughout(10s, A.s == flag)\"\n"
                 "      guarantee:\n        - \"throughout(10s, A.s == flag)\"\n")
    lines = _lines({"t": 0, "values": {"A.s": "flag"}}, {"t": 1, "values": {"flag": "flag"}},
                   {"t": 20, "end": True})
    refs = [S.reference(sos, lines)]
    contract = sos.contracts[0]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp_path)
    late = S.sol_run(lines, [])                        # flag not given in begin()
    given = S.sol_run(lines, refs[0]["quantities"])
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", [late, given],
                    tmp_path)
    assert "error" not in raw[0][0] and "error" in raw[0][1]
    got = S.sol_results(raw[1:], [given], [n.id for n in contract.norms])
    assert S.compare(refs, got) == []


# === Exact numbers and times (F.5) ===================================================

from tests.test_norms_eval import _EXACT   # noqa: E402

_M = '"messages": [{"from": "A", "to": "B", "name": "%s"}]'
EXACT_TRACES = [
    ['{"t": 0, "values": {"A.x": 0.1, "A.y": 0.2}}', '{"t": 1, "end": true}'],
    ['{"t": 1700000000.1, %s}' % (_M % "req"),
     '{"t": 1700000000.2, "values": {"A.z": 1}, %s}' % (_M % "ack")],
    ['{"t": 1700000000.1, %s}' % (_M % "req"),
     '{"t": 1700000000.200001, "values": {"A.z": 1}, %s}' % (_M % "ack")],
    ['{"t": 1700000000.123456, "values": {"A.x": 0.000001, "A.y": 0.299999}}',
     '{"t": 1700000000.223456, "values": {"A.z": 1}}', '{"t": 1700000000.223457}'],
]


@needs_opa
def test_opa_numbers_and_times_are_exact(tmp_path):
    """As norms-eval: 0.1 + 0.2 == 0.3, and epoch seconds with fractions
    are compared exactly, also with more digits than a float holds."""
    sos = parse(_EXACT)
    traces = EXACT_TRACES + [[
        '{"t": 1700000000.1, %s}' % (_M % "req"),
        '{"t": 1700000000.2000001, %s}' % (_M % "ack")]]
    refs = [S.reference(sos, l) for l in traces]
    assert [r["steps"][-1]["norms"]["o"][0] for r in refs] == [
        "discharged", "fulfilled", "violated", "discharged", "violated"]
    assert refs[0]["steps"][0]["guarantee"][0] == "pending"
    assert refs[0]["steps"][-1]["guarantee"][0] == "fulfilled"
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]),
                    monitor_package("C"), traces, refs, tmp_path)
    assert S.compare(refs, got) == []


@needs_evm
def test_evm_numbers_and_times_are_exact(tmp_path):
    """With at most six decimals the Solidity monitor agrees too."""
    refs, got = _evm(parse(_EXACT), EXACT_TRACES, tmp_path)
    assert S.compare(refs, got) == []


def test_rego_refuses_division():
    sos = _small("      norms:\n        - {id: n, kind: prohibition, bearer: A, "
                 "content: \"A.x / 2 > 3\"}\n")
    with pytest.raises(NormsTargetUnsupported, match="the operator /"):
        generate_norms_monitor_rego(sos, sos.contracts[0])
    sos = _small("      guarantee:\n        - \"A.x / 2 > 3\"\n        - \"A.x > 3\"\n")
    [m] = norms_monitors(sos, "opa")
    assert m["text"] is not None and [p for _, p, _, _ in m["left_out"]] == [1]


# === Temporal contents: bounded cost per observation (Solidity) ======================

WINDOWS = """\
      norms:
        - {id: w, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5)", deadline: 6s}
        - {id: th, kind: prohibition, bearer: A, content: "throughout(2s, A.x > 8)"}
        - {id: un, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "until(A.ok == true, A.done == true, 4s)", deadline: 5s}
        - {id: th2, kind: obligation, bearer: A, content: "throughout(1s, A.y == 1)",
           deadline: 8s}
        - {id: wz, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5) OR A.z == 1", deadline: 4s}
        - {id: nt, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "NOT throughout(2s, A.x > 2) AND A.ok == true", deadline: 6s}
        - {id: ua, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "until(A.ok == true, A.done == true, 3s) AND A.y == 1", deadline: 5s}
        - {id: nw, kind: obligation, bearer: A, content: "NOT (within(2s, A.x == 0) OR A.z == 1)",
           deadline: 7s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [w, th, un, th2, wz, nt, ua, nw]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [w, th, un, th2, wz, nt, ua, nw]}}
"""


def _window_trace(rng: random.Random) -> list:
    t, lines = 0.0, []
    for k in range(rng.randint(2, 24)):
        rec: dict = {"t": t}
        values = {}
        for name, choices in (("A.x", [0, 3, 6, 9, 10, None]), ("A.ok", [True, True, False, None]),
                              ("A.done", [False, False, True, None]), ("A.y", [1, 1, 1, 0, None]),
                              ("A.z", [0, 0, 1, None])):
            if rng.random() < (0.8 if k == 0 else 0.35):
                values[name] = rng.choice(choices)
        if values:
            rec["values"] = values
        msgs = [{"from": "B", "to": "A", "name": rng.choice(["go", "start", "pause", "resume"])}
                for _ in range(rng.choice([0, 0, 0, 1, 1, 2]))]
        if msgs:
            rec["messages"] = msgs
        lines.append(json.dumps(rec))
        t = round(t + rng.choice([0, 0.5, 1, 1, 1.5, 2, 3, 4, 7]), 3)
    if rng.random() < 0.3:
        rec = json.loads(lines[-1])
        rec["end"] = False
        lines[-1] = json.dumps(rec)
    return lines


@needs_evm
def test_evm_temporal_contents(tmp_path, monkeypatch):
    """within, throughout and until as contents, with deadlines and
    suspension: the candidates decided from the summaries of their
    windows give what norms-eval gives."""
    _memoize_parser(monkeypatch)
    sos = _small(WINDOWS)
    rng = random.Random(20261201)
    traces = [_window_trace(rng) for _ in range(_count(12))]
    refs, got = _evm(sos, traces, tmp_path)
    assert S.compare(refs, got) == []


@needs_opa
def test_opa_temporal_contents(tmp_path, monkeypatch):
    _memoize_parser(monkeypatch)
    sos = _small(WINDOWS)
    rng = random.Random(20261202)
    traces = [_window_trace(rng) for _ in range(_count(150))]
    refs = [S.reference(sos, l) for l in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]), monitor_package("C"),
                    traces, refs, tmp_path, steps=24)
    assert S.compare(refs, got) == []
    seen = _seen(refs)
    assert {"fulfilled", "violated", "suspended", "discharged"} <= seen["states"]


@needs_evm
def test_evm_gas_of_a_temporal_content_is_bounded(tmp_path):
    """gas2 of the review: a prohibition with content throughout(1000s, ...)
    at one observation per second. Each observation adds a candidate; the
    cost of an observation stays the same (it grew by 4 x 10^4 gas per
    candidate before). The first observation, with its new storage words
    and the commitment of the call, costs about 0.52M."""
    sos = _small("      norms:\n        - {id: p, kind: prohibition, bearer: A, "
                 "content: \"throughout(1000s, A.x >= 0)\"}\n")
    contract = sos.contracts[0]
    lines = [json.dumps({"t": k, "values": {"A.x": k}}) for k in range(320)]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp_path)
    run = S.sol_run(lines, ["A.x"])
    run["steps"] = [s for s in run["steps"] if "finish" not in s]
    [raw] = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", [run], tmp_path)
    gas = [r["gas"] for r in raw]
    assert max(gas[20:]) < 1.05 * min(gas[20:]) and max(gas) < 560_000, (min(gas), max(gas))


# === NOT until, comparisons and two temporal operators (Solidity) ====================

# NOT until(...) is the release on the dual queue; an operator inside a
# comparison gives each candidate its own queue; two operators in one
# content share a segment tree of candidates. Reparations, suspension,
# undefined values and epoch timestamps.
RELEASE = """\
      norms:
        - {id: nu, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "NOT until(A.ok == true, A.done == true, 3s)", deadline: 6s,
           on_violation: {severity: Major, reparation: rp}}
        - {id: nt, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "NOT until(A.ok == true, A.done == true, 2s) OR A.z == 1", deadline: 5s}
        - {id: na, kind: obligation, bearer: A,
           content: "NOT (until(A.ok == true, A.done == true, 2500ms) OR A.z == 1)", deadline: 7s}
        - {id: rp, kind: obligation, bearer: A, content: "NOT until(A.ok == true, A.y == 0, 1s)",
           deadline: 3s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [nu, nt, na, rp]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [nu, nt, na, rp]}}
"""

COMPARE = """\
      norms:
        - {id: ce, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5) == (A.z == 1)", deadline: 5s,
           on_violation: {severity: Major, reparation: cr}}
        - {id: cn, kind: prohibition, bearer: A, content: "throughout(2s, A.x > 2) != true"}
        - {id: cl, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "until(A.ok == true, A.done == true, 3s) <= A.y", deadline: 6s}
        - {id: ci, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(2s, A.x == 0) IN [A.ok, false]", deadline: 4s}
        - {id: cr, kind: prohibition, bearer: A, content: "NOT until(A.ok == true, A.done == true, 2s) == A.ok",
           deadline: 4s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [ce, cn, cl, ci, cr]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [ce, cn, cl, ci, cr]}}
"""

TWO = """\
      norms:
        - {id: wa, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5) AND throughout(2s, A.ok == true)", deadline: 5s,
           on_violation: {severity: Major, reparation: tr}}
        - {id: wo, kind: prohibition, bearer: A,
           content: "within(1s, A.x == 0) OR NOT until(A.ok == true, A.done == true, 2s)"}
        - {id: ua, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "until(A.ok == true, A.done == true, 3s) AND NOT within(2s, A.x > 8) OR A.z == 1",
           deadline: 6s}
        - {id: eq, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(2s, A.x > 5) == throughout(1s, A.y == 1)", deadline: 4s}
        - {id: tr, kind: obligation, bearer: A,
           content: "throughout(1s, A.y == 1) OR within(2s, A.done == true)", deadline: 3s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [wa, wo, ua, eq, tr]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [wa, wo, ua, eq, tr]}}
"""


# Three and four temporal operators in one content (CadlNormsMulti with
# nodes of one and of five storage words; `fr` rarely holds, so that its
# tree grows over a long trace), and a temporal operator inside
# another one (W_NESTED): within and throughout, negated or not, inner
# windows shorter and longer than the outer ones, with reparation,
# suspension and deadlines.
THREE = """\
      norms:
        - {id: t3, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5) AND throughout(2s, A.ok == true) OR within(1s, A.done == true)",
           deadline: 5s, on_violation: {severity: Major, reparation: tr}}
        - {id: t4, kind: prohibition, bearer: A,
           content: "within(1s, A.x == 0) OR NOT until(A.ok == true, A.done == true, 2s) AND throughout(1s, A.y == 1) OR within(2s, A.z == 1)"}
        - {id: tq, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "until(A.ok == true, A.done == true, 3s) == (NOT within(2s, A.x > 8)) AND throughout(1s, A.y == 1)",
           deadline: 6s}
        - {id: tr, kind: obligation, bearer: A,
           content: "throughout(1s, A.y == 1) OR within(2s, A.done == true) OR within(0s, A.x == 9)", deadline: 3s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [t3, t4, tq, tr]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [t3, t4, tq, tr]}}
"""

FOUR = """\
      norms:
        - {id: f4, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5) AND throughout(2s, A.ok == true) OR within(1s, A.done == true) AND NOT until(A.ok == true, A.y == 0, 2s)",
           deadline: 5s, on_violation: {severity: Major, reparation: fp}}
        - {id: fp, kind: prohibition, bearer: A,
           content: "(within(1s, A.x == 0) == throughout(2s, A.y == 1)) OR (within(2s, A.z == 1) AND within(2s, throughout(1s, A.ok == true)))"}
        - {id: fm, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "throughout(1s, NOT within(1s, A.x > 8)) OR within(2s, A.done == true) AND A.z == 0 OR until(A.ok == true, A.done == true, 3s) AND within(1s, A.y == 0)",
           deadline: 6s}
        - {id: fr, kind: prohibition, bearer: A,
           content: "within(1s, A.x == 9) AND within(2s, A.y == 0) AND within(1s, A.z == 1) AND NOT until(A.ok == true, A.done == true, 2s)"}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [f4, fp, fm, fr]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [f4, fp, fm, fr]}}
"""

NESTED = """\
      norms:
        - {id: wt, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, throughout(1s, A.ok == true))", deadline: 5s,
           on_violation: {severity: Major, reparation: tw}}
        - {id: tw, kind: prohibition, bearer: A, content: "throughout(3s, within(1s, A.x > 5))"}
        - {id: nn, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "within(2s, NOT within(1s, A.done == true)) OR A.z == 1", deadline: 6s}
        - {id: tt, kind: prohibition, bearer: A, trigger: "B -> A : go",
           content: "NOT throughout(2s, NOT throughout(1s, A.y == 1)) AND within(1s, A.x > 2)",
           deadline: 4s}
        - {id: wl, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "within(1s, throughout(3s, A.ok == true))", deadline: 5s}
        - {id: tl, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "throughout(1s, NOT within(3s, A.x > 5))", deadline: 3s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [wt, tw, nn, tt, wl, tl]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [wt, tw, nn, tt, wl, tl]}}
"""


# Windows of 0 s, inside and outside (ZERO); two nested operators in one
# content, and four operators of which two are nested (MIX).
ZERO = """\
      norms:
        - {id: a, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(0s, throughout(0s, A.ok == true))", deadline: 4s}
        - {id: b, kind: prohibition, bearer: A,
           content: "throughout(0s, NOT within(1s, A.x > 5))"}
        - {id: c, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "within(2s, throughout(0s, A.y == 1))", deadline: 3s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [a, b, c]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [a, b, c]}}
"""

MIX = """\
      norms:
        - {id: m1, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(2s, throughout(1s, A.ok == true)) AND throughout(3s, NOT within(1s, A.x > 5)) OR within(1s, A.done == true) OR A.z == 1",
           deadline: 5s}
        - {id: m2, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "(within(1s, NOT throughout(2s, A.y == 1)) == within(2s, A.x > 8)) OR NOT until(A.ok == true, A.done == true, 2s) AND throughout(1s, within(0s, A.z == 1))",
           deadline: 6s}
        - {id: m3, kind: obligation, bearer: A,
           content: "NOT within(3s, NOT NOT throughout(2s, A.ok == true))", deadline: 3s}
        - {id: m4, kind: prohibition, bearer: A, trigger: "B -> A : go",
           content: "throughout(1s, throughout(1s, A.y == 1)) OR within(1s, within(3s, A.x == 9))"}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [m1, m2, m3, m4]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [m1, m2, m3, m4]}}
"""

# Three and four levels of nested operators, with NOT between them, next
# to another operator (DEEP); five operators in one content, two of them
# nested (FIVE): a node of 25 words, the values of the content in 4 words.
DEEP = """\
      norms:
        - {id: d1, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, throughout(1s, within(1s, A.ok == true)))", deadline: 5s,
           on_violation: {severity: Major, reparation: d2}}
        - {id: d2, kind: prohibition, bearer: A, content: "throughout(2s, NOT within(1s, throughout(1s, A.x > 5)))"}
        - {id: d3, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "within(1s, NOT throughout(2s, NOT within(0s, A.done == true))) OR A.z == 1", deadline: 6s}
        - {id: d4, kind: prohibition, bearer: A, trigger: "B -> A : go",
           content: "within(2s, within(1s, throughout(1s, within(1s, A.y == 1)))) AND within(1s, A.x > 2)",
           deadline: 4s}
        - {id: d5, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "throughout(1s, throughout(2s, throughout(1s, A.ok == true))) OR within(2s, throughout(0s, A.y == 0))", deadline: 5s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [d1, d2, d3, d4, d5]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [d1, d2, d3, d4, d5]}}
"""

FIVE = """\
      norms:
        - {id: f5, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5) AND throughout(2s, A.ok == true) OR within(1s, A.done == true) AND NOT until(A.ok == true, A.y == 0, 2s) OR throughout(1s, A.z == 0)",
           deadline: 5s, on_violation: {severity: Major, reparation: fq}}
        - {id: fq, kind: prohibition, bearer: A,
           content: "(within(1s, A.x == 0) == throughout(2s, A.y == 1)) OR (within(2s, A.z == 1) AND within(2s, throughout(1s, A.ok == true))) OR NOT within(1s, NOT throughout(1s, within(1s, A.done == true)))"}
        - {id: fr, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "within(1s, A.x == 9) AND within(2s, A.y == 0) AND within(1s, A.z == 1) AND NOT until(A.ok == true, A.done == true, 2s) AND (throughout(1s, A.x > 0) == A.ok)"}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [f5, fq, fr]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [f5, fq, fr]}}
"""


# Contents decided per observation (General, from cadl 0.3.32): until in a
# nesting (UNTILN), operands that combine a nested operator with other
# parts (MIXED), and six or seven temporal operators (SIX).
UNTILN = """\
      norms:
        - {id: u1, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, until(A.ok == true, A.done == true, 2s))", deadline: 5s,
           on_violation: {severity: Major, reparation: u2}}
        - {id: u2, kind: prohibition, bearer: A, content: "throughout(2s, NOT until(A.ok == true, A.x > 5, 1s))"}
        - {id: u3, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "until(A.ok == true, within(1s, A.done == true), 3s)", deadline: 6s}
        - {id: u4, kind: prohibition, bearer: A, trigger: "B -> A : go",
           content: "until(throughout(1s, A.y == 1), until(A.ok == true, A.z == 1, 1s), 2s) OR A.x == 9", deadline: 4s}
        - {id: u5, kind: prohibition, bearer: A,
           content: "throughout(2s, NOT until(A.ok == true, A.x > 5, 1s)) AND A.y == 1"}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [u1, u2, u3, u4, u5]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [u1, u2, u3, u4, u5]}}
"""

MIXED = """\
      norms:
        - {id: x1, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, throughout(2s, A.y == 1) AND A.x > 1)", deadline: 5s,
           on_violation: {severity: Major, reparation: x2}}
        - {id: x2, kind: prohibition, bearer: A, content: "throughout(3s, throughout(2s, A.y == 1) == true)"}
        - {id: x3, kind: obligation, bearer: A, trigger: "B -> A : start",
           content: "within(3s, throughout(2s, within(1s, A.y == 1) OR A.x > 1))", deadline: 6s}
        - {id: x4, kind: prohibition, bearer: A, trigger: "B -> A : go",
           content: "within(2s, NOT throughout(1s, A.ok == true) AND within(1s, A.x > 5) OR A.z == 1)", deadline: 4s}
        - {id: x5, kind: obligation, bearer: A,
           content: "throughout(1s, throughout(0s, A.ok == true) OR within(2s, A.y == 1) OR within(100s, A.z == 1))",
           deadline: 100ms}
        - {id: x6, kind: obligation, bearer: A,
           content: "throughout(1s, throughout(1500ms, A.y == 1) OR throughout(100s, A.x == 1))"}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [x1, x2, x3, x4, x5, x6]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [x1, x2, x3, x4, x5, x6]}}
"""

SIX = """\
      norms:
        - {id: s6, kind: obligation, bearer: A, trigger: "B -> A : go",
           content: "within(3s, A.x > 5) AND throughout(2s, A.ok == true) OR within(1s, A.done == true) AND NOT until(A.ok == true, A.y == 0, 2s) OR throughout(1s, A.z == 0) OR within(2s, A.x == 9)",
           deadline: 5s, on_violation: {severity: Major, reparation: s7}}
        - {id: s7, kind: prohibition, bearer: A,
           content: "within(3s, A.x > 1) OR throughout(2s, A.y == 1) OR within(1s, A.z == 1) OR throughout(1s, A.x > 0) OR within(2s, A.y == 0) OR within(1s, A.x == 3) OR until(A.ok == true, A.done == true, 1s)"}
        - {id: s8, kind: prohibition, bearer: A, trigger: "B -> A : start",
           content: "(within(1s, A.x == 0) == throughout(2s, A.y == 1)) OR (within(2s, A.z == 1) AND within(2s, throughout(1s, A.ok == true))) OR NOT within(1s, NOT throughout(1s, within(1s, A.done == true))) OR within(1s, until(A.ok == true, A.z == 1, 1s))", deadline: 6s}
        - {id: pa, kind: power, bearer: B, content: "B -> A : pause",
           effects: {suspend: [s6, s7, s8]}}
        - {id: re, kind: power, bearer: B, content: "B -> A : resume",
           effects: {resume: [s6, s7, s8]}}
"""


def _epoch_trace(rng: random.Random, length: int | None = None) -> list:
    """Like _window_trace, with values that are often undefined (null),
    and in half of the traces epoch timestamps with fractions of a second."""
    epoch = rng.random() < 0.5
    t = 1767225600 + rng.randint(0, 10 ** 6) / 10 ** 6 if epoch else 0.0
    lines = []
    for k in range(length or rng.randint(2, 24)):
        rec: dict = {"t": t}
        values = {}
        for name, choices in (("A.x", [0, 3, 6, 9, 10, None, None]),
                              ("A.ok", [True, True, False, None, None]),
                              ("A.done", [False, False, True, None]), ("A.y", [1, 1, 0, None]),
                              ("A.z", [0, 0, 1, None])):
            if rng.random() < (0.8 if k == 0 else 0.35):
                values[name] = rng.choice(choices)
        if values:
            rec["values"] = values
        msgs = [{"from": "B", "to": "A", "name": rng.choice(["go", "start", "pause", "resume"])}
                for _ in range(rng.choice([0, 0, 0, 1, 1, 2]))]
        if msgs:
            rec["messages"] = msgs
        lines.append(json.dumps(rec))
        step = rng.choice([0, 0.5, 1, 1, 1.5, 2, 2.5, 3, 4, 7, 0.000001, 0.25])
        t = round(t + step, 6)
    if rng.random() < 0.3:
        rec = json.loads(lines[-1])
        rec["end"] = False
        lines[-1] = json.dumps(rec)
    return lines


def _edge(*recs) -> list:
    return [json.dumps(r) for r in recs]


_GO = [{"from": "B", "to": "A", "name": "go"}]
_START = [{"from": "B", "to": "A", "name": "start"}]
_PAUSE = [{"from": "B", "to": "A", "name": "pause"}]
_RESUME = [{"from": "B", "to": "A", "name": "resume"}]
E0 = 1767225600.25

# Traces at the boundaries of the summaries: p false and q not false at
# the same observation, a window that ends exactly at an observation, a
# decision while the norm is suspended, epoch times.
EDGES = [
    _edge({"t": 0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 1, "values": {"A.ok": False, "A.done": True}}, {"t": 2}, {"t": 9}),
    _edge({"t": 0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 1, "values": {"A.ok": False, "A.done": None}}, {"t": 2}, {"t": 9}),
    _edge({"t": E0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": E0 + 1}, {"t": E0 + 2, "values": {"A.ok": False}}, {"t": E0 + 9}),
    _edge({"t": E0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": E0 + 1}, {"t": E0 + 3}, {"t": E0 + 3.000001}, {"t": E0 + 9}),
    _edge({"t": 0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 0.5, "messages": _PAUSE}, {"t": 1, "values": {"A.ok": False, "A.x": 9}},
          {"t": 1.5, "values": {"A.done": True, "A.y": 0}},
          {"t": 2, "messages": _RESUME}, {"t": 9}),
    _edge({"t": 0, "values": {"A.ok": None, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 1, "values": {"A.ok": True, "A.x": 6}}, {"t": 2, "values": {"A.done": True}},
          {"t": 3, "values": {"A.ok": False, "A.x": None}}, {"t": 9}),
    _edge({"t": 0, "values": {"A.ok": True, "A.done": False, "A.x": 0, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          *[{"t": 0.5 * k, "values": {"A.x": [6, 0, 9, 3][k % 4], "A.ok": k % 3 != 0,
                                      "A.y": k % 2}} for k in range(1, 12)],
          {"t": 20}),
    _edge({"t": 0, "values": {"A.ok": None, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 0.5, "messages": _PAUSE}, {"t": 1, "values": {"A.ok": True}},
          {"t": 2, "values": {"A.done": True}},
          {"t": 2.5, "values": {"A.x": 9}, "messages": _RESUME}, {"t": 9}),
    # q of an until true at an observation decides at once the windows of
    # the earlier observations with p true since them (UNTILN: u1, whose
    # only candidate before the suspension is at t = 0, holds at the
    # resumption at t = 4 through the values of until at t = 2.5 and 3,
    # decided true at t = 3.5)
    _edge({"t": 0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 1, "messages": _PAUSE},
          {"t": 1.5, "values": {"A.ok": False}}, {"t": 2.5, "values": {"A.ok": True}},
          {"t": 3}, {"t": 3.5, "values": {"A.done": True}},
          {"t": 4, "values": {"A.done": False}, "messages": _RESUME}, {"t": 9}),
    # q true after p undefined makes until undefined, not true (UNTILN: the
    # value of u3 at t = 0 stays undecided at the resumption at t = 2.5)
    _edge({"t": 0, "values": {"A.ok": None, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 0.5, "messages": _PAUSE}, {"t": 1.5, "values": {"A.ok": True}},
          {"t": 2, "values": {"A.done": True}},
          {"t": 2.5, "values": {"A.done": False}, "messages": _RESUME}, {"t": 6.5}),
    # q true after an observation at which p is undecided keeps until
    # undecided after its window ends (UNTILN: u4 is violated at the
    # resumption at t = 3 through the value at t = 0, true once p at t = 1.5
    # is decided)
    _edge({"t": 0, "values": {"A.ok": False, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 0.5, "messages": _PAUSE}, {"t": 1.5}, {"t": 2, "values": {"A.z": 1}},
          {"t": 2.2, "values": {"A.z": 0}}, {"t": 3, "messages": _RESUME}, {"t": 9}),
    # q true after p undefined makes until undefined, and NOT keeps it so
    # (UNTILN: u5 at t = 0 is undefined, not violated, at t = 3)
    _edge({"t": 0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0}},
          {"t": 1}, {"t": 1.8, "values": {"A.ok": None}}, {"t": 2.3, "values": {"A.x": 9}},
          {"t": 3}, {"t": 9}),
    # q true after p false does not make until true (UNTILN: u5 is violated
    # at t = 2.3 through its candidate at t = 0)
    _edge({"t": 0, "values": {"A.ok": True, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0}},
          {"t": 1}, {"t": 1.8, "values": {"A.ok": False}}, {"t": 2.3, "values": {"A.x": 9}},
          {"t": 3}, {"t": 9}),
    # q true after p false, both known only when p is decided late, does not
    # make until true (UNTILN: u4, suspended after its candidate at t = 0,
    # is not violated at the resumption at t = 1)
    _edge({"t": 0, "values": {"A.ok": False, "A.done": False, "A.x": 3, "A.y": 1, "A.z": 0},
           "messages": _START + _GO},
          {"t": 0.3, "messages": _PAUSE}, {"t": 0.5, "values": {"A.z": 1}},
          {"t": 0.8, "values": {"A.y": 0, "A.z": 0}}, {"t": 1, "messages": _RESUME}, {"t": 9}),
    # windows that are over and wait for their last undecided operand, and
    # wait again after it (MIXED: x5 is fulfilled at t = 50; x6, whose
    # windows move from one list to another, stays bounded in gas)
    _edge({"t": 0, "values": {"A.ok": True, "A.y": 0, "A.z": 0}}, {"t": 0.5, "values": {"A.ok": False}},
          {"t": 1}, {"t": 1.5, "values": {"A.ok": True}}, {"t": 2}, {"t": 2.5},
          {"t": 3, "values": {"A.y": 1}}, {"t": 3.5, "values": {"A.y": 0}},
          {"t": 50, "values": {"A.z": 1}}, {"t": 200}),
    _edge({"t": 0, "values": {"A.y": 1, "A.x": 1}}, {"t": 1, "values": {"A.y": 0}},
          {"t": 2, "values": {"A.y": 1}}, {"t": 3}, {"t": 4}, {"t": 5}, {"t": 200}),
]


TEMPORAL_SETS = [("release", RELEASE, 20261301), ("compare", COMPARE, 20261302),
                 ("two", TWO, 20261303), ("three", THREE, 20261304), ("four", FOUR, 20261305),
                 ("nested", NESTED, 20261306), ("zero", ZERO, 20261307), ("mix", MIX, 20261308),
                 ("deep", DEEP, 20261309), ("five", FIVE, 20261310),
                 ("until-nested", UNTILN, 20261311), ("mixed", MIXED, 20261312), ("six", SIX, 20261313)]


@needs_evm
@pytest.mark.parametrize("name,blocks,seed", TEMPORAL_SETS, ids=[s[0] for s in TEMPORAL_SETS])
def test_evm_more_temporal_contents(name, blocks, seed, tmp_path, monkeypatch):
    """The EVM gives what norms-eval gives, observation by observation."""
    _memoize_parser(monkeypatch)
    sos = _small(blocks)
    rng = random.Random(seed)
    # and a few long traces (on the EVM only: the OPA driver unrolls 24
    # steps), so that the tree of two operators has several levels
    traces = EDGES + [_epoch_trace(rng) for _ in range(_count(16))] \
        + [_epoch_trace(rng, 70) for _ in range(3)]
    refs, got = _evm(sos, traces, tmp_path)
    assert S.compare(refs, got) == []


@needs_opa
@pytest.mark.parametrize("name,blocks,seed", TEMPORAL_SETS, ids=[s[0] for s in TEMPORAL_SETS])
def test_opa_more_temporal_contents(name, blocks, seed, tmp_path, monkeypatch):
    """The same contents on the Rego monitor (unchanged), as a reference."""
    _memoize_parser(monkeypatch)
    sos = _small(blocks)
    rng = random.Random(seed)
    traces = EDGES + [_epoch_trace(rng) for _ in range(_count(150))]
    refs = [S.reference(sos, l) for l in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]), monitor_package("C"),
                    traces, refs, tmp_path, steps=24)
    assert S.compare(refs, got) == []
    seen = _seen(refs)
    assert {"fulfilled", "violated", "suspended"} <= seen["states"]


# Random contents with temporal operators inside others: until anywhere,
# operands that combine operators with other parts, NOT and comparisons.
_ATOMS = ["A.x > 5", "A.x == 9", "A.ok == true", "A.done == true", "A.y == 1", "A.z == 1",
          "A.x > 2", "A.y == 0"]
_DURATIONS = ["0s", "1s", "1s", "2s", "3s", "500ms", "1500ms"]


def _random_content(rng: random.Random, depth: int) -> str:
    if depth == 0 or rng.random() < 0.15:
        return "A.ok" if rng.random() < 0.1 else f"({rng.choice(_ATOMS)})"
    k = rng.random()
    sub = lambda: _random_content(rng, depth - 1)        # noqa: E731
    if k < 0.25:
        return f"within({rng.choice(_DURATIONS)}, {sub()})"
    if k < 0.45:
        return f"throughout({rng.choice(_DURATIONS)}, {sub()})"
    if k < 0.65:
        return f"until({sub()}, {sub()}, {rng.choice(_DURATIONS)})"
    if k < 0.75:
        return f"NOT ({sub()})"
    if k < 0.87:
        return f"({sub()} {rng.choice(['AND', 'OR'])} {sub()})"
    return f"({sub()} == {rng.choice([sub(), 'true', 'A.ok'])})"


def _random_nested_blocks(rng: random.Random, count: int = 4) -> str:
    norms, ids = [], []
    for i in range(count):
        while True:
            content = _random_content(rng, rng.choice([2, 3, 3, 4]))
            ops = sum(content.count(w + "(") for w in ("within", "throughout", "until"))
            if 2 <= ops <= 9:
                break
        kind = rng.choice(["obligation", "prohibition"])
        trigger = rng.choice(["", ', trigger: "B -> A : go"', ', trigger: "B -> A : start"'])
        deadline = rng.choice(["", ", deadline: 3s", ", deadline: 5s", ", deadline: 7s"])
        if kind == "obligation" and not deadline:
            deadline = ", deadline: 6s"
        ids.append(f"r{i}")
        norms.append(f'        - {{id: r{i}, kind: {kind}, bearer: A{trigger}, '
                     f'content: "{content}"{deadline}}}\n')
    j = ", ".join(ids)
    return ("      norms:\n" + "".join(norms)
            + f'        - {{id: pa, kind: power, bearer: B, content: "B -> A : pause", '
              f'effects: {{suspend: [{j}]}}}}\n'
            + f'        - {{id: re, kind: power, bearer: B, content: "B -> A : resume", '
              f'effects: {{resume: [{j}]}}}}\n')


@needs_evm
@pytest.mark.parametrize("seed", [20261321, 20261322])
def test_evm_random_nested_contents(seed, tmp_path, monkeypatch):
    """Random contents with temporal operators inside others (until in a
    nesting, mixed operands, comparisons of operators): the EVM gives what
    norms-eval gives, observation by observation, whichever way the
    Solidity monitor decides them (the tree or per observation)."""
    _memoize_parser(monkeypatch)
    rng = random.Random(seed)
    sos = _small(_random_nested_blocks(rng))
    traces = EDGES + [_epoch_trace(rng) for _ in range(_count(10))] + [_epoch_trace(rng, 40)]
    refs, got = _evm(sos, traces, tmp_path)
    assert S.compare(refs, got) == []


@needs_opa
@pytest.mark.parametrize("seed", [20261321, 20261322])
def test_opa_random_nested_contents(seed, tmp_path, monkeypatch):
    """The same contents on the Rego monitor, as a second reference."""
    _memoize_parser(monkeypatch)
    rng = random.Random(seed)
    sos = _small(_random_nested_blocks(rng))
    traces = EDGES + [_epoch_trace(rng) for _ in range(_count(40))]
    refs = [S.reference(sos, l) for l in traces]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]), monitor_package("C"),
                    traces, refs, tmp_path, steps=24)
    assert S.compare(refs, got) == []


GAS_CONTENTS = ["NOT until(A.x >= 0, A.x < 0, 1000s)", "throughout(1000s, A.x >= 0) == true",
                "within(1000s, A.x < 0) OR throughout(1000s, A.x >= 0)",
                "within(1000s, A.x >= 0) AND throughout(1000s, A.x >= 0)",
                "within(1000s, A.x < 0) OR throughout(1000s, A.x >= 0) OR within(1000s, A.x < -1)",
                "within(1000s, A.x < 0) OR throughout(1000s, A.x >= 0) OR within(1000s, A.x < -1) "
                "OR throughout(1000s, A.x >= -1)",
                "within(1000s, throughout(500s, A.x < 0))", "throughout(1000s, within(10s, A.x < 0))",
                "within(1000s, throughout(500s, within(10s, A.x < 0)))",
                "within(1000s, A.x < 0) OR throughout(1000s, A.x >= 0) OR within(1000s, A.x < -1) "
                "OR throughout(1000s, A.x >= -1) OR within(1000s, A.x < -2)",
                # decided per observation (General, from cadl 0.3.32)
                "within(1000s, throughout(500s, A.x >= 0) AND A.x >= 0)",
                "within(1000s, until(A.x >= 0, A.x < 0, 500s))",
                "within(1000s, A.x < 0) OR throughout(1000s, A.x >= 0) OR within(1000s, A.x < -1) "
                "OR throughout(1000s, A.x >= -1) OR within(1000s, A.x < -2) OR throughout(1000s, A.x >= -2)"]
# the largest gas of an observation in these tests (four operators: nodes of
# five words, five operators: nodes of 25 words, six: per observation)
GAS_MAX = {GAS_CONTENTS[4]: 1_500_000, GAS_CONTENTS[5]: 3_000_000, GAS_CONTENTS[9]: 15_000_000,
           GAS_CONTENTS[12]: 1_500_000}


@needs_evm
@pytest.mark.parametrize("content", GAS_CONTENTS)
def test_evm_gas_of_more_temporal_contents_is_bounded(content, tmp_path):
    """NOT until, a comparison, two, three and four temporal operators,
    and nested ones: 320 observations at one per second into windows of
    1000 s, each a candidate that stays undecided (in the last, the inner
    values decided from the eleventh second on decide the candidates
    false one at a time). The mean cost of the
    last 50 observations stays within 15 % of that of observations 20 to
    70; with two operators the cost grows with the depth of the tree, a
    step at each power of two of the candidates."""
    sos = _small("      norms:\n        - {id: p, kind: prohibition, bearer: A, "
                 f"content: \"{content}\"}}\n")
    contract = sos.contracts[0]
    lines = [json.dumps({"t": k, "values": {"A.x": k}}) for k in range(320)]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp_path)
    run = S.sol_run(lines, ["A.x"])
    run["steps"] = [s for s in run["steps"] if "finish" not in s]
    [raw] = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", [run], tmp_path)
    gas = [r["gas"] for r in raw]
    early, late = sum(gas[20:70]) / 50, sum(gas[-50:]) / 50
    assert late < 1.15 * early and max(gas) < GAS_MAX.get(content, 1_000_000), (early, late, max(gas))


@needs_evm
def test_evm_gas_of_waiting_windows_is_bounded(tmp_path):
    """A content decided per observation whose outer windows end before
    the values inside them are decided (within(100s, NOT throughout(50s,
    ...) OR ...) at one observation per second): from the 150th second on,
    each observation decides one inner value and ends one outer window,
    which waits for its last undecided operand; the cost stays the same."""
    content = "within(100s, NOT throughout(50s, A.x >= 0) OR A.x < 0)"
    sos = _small("      norms:\n        - {id: p, kind: prohibition, bearer: A, "
                 f"content: \"{content}\"}}\n")
    contract = sos.contracts[0]
    lines = [json.dumps({"t": k, "values": {"A.x": k}}) for k in range(320)]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp_path)
    run = S.sol_run(lines, ["A.x"])
    run["steps"] = [s for s in run["steps"] if "finish" not in s]
    [raw] = S.run_evm(compiled, f"Monitor.sol:{monitor_name(contract.id)}", [run], tmp_path)
    gas = [r["gas"] for r in raw]
    early, late = sum(gas[160:210]) / 50, sum(gas[-50:]) / 50
    assert late < 1.05 * early and max(gas) < 1_000_000, (early, late, max(gas))


@needs_evm
def test_evm_gas_of_late_until_operands_is_linear(tmp_path):
    """until whose p is decided false at all observations of its windows
    at once (the observation at the 60th second): the windows that hold
    these late values are read again once, as one range, so the cost is
    linear in the observations of a window (it was quadratic, and above
    the gas limit of a block)."""
    content = "until(throughout(60s, A.x >= 0), within(60s, A.z == 1), 60s)"
    sos = _small("      norms:\n        - {id: p, kind: prohibition, bearer: A, "
                 f"content: \"{content}\"}}\n")
    lines = [json.dumps({"t": 0, "values": {"A.x": 0, "A.z": 0}})]
    lines += [json.dumps({"t": k}) for k in range(1, 60)]
    lines += [json.dumps({"t": 60, "values": {"A.x": -1}}), json.dumps({"t": 61})]
    refs, got = _evm(sos, [lines], tmp_path)
    assert S.compare(refs, got) == []
    gas = [r["gas"] for r in _RAW[-1][0] if "gas" in r]
    assert max(gas) < 6_000_000, max(gas)


# === The range of exact numbers, exact deadlines, runtime size =======================

RANGE_ITEMS = ("      guarantee:\n        - \"A.x > 0\"\n        - \"A.x == 0.0000001\"\n"
               "        - \"A.x * 10 == 0.000001\"\n        - \"A.x + 1000 > 1000\"\n")


@needs_opa
@pytest.mark.parametrize("number", ["1e-7", "1E-7", "-0.0", "1e400", "1e-400", "1e-700",
                                    "123456789012345678901234567890.5", "0e5000",
                                    "1" + "0" * 300, "1" + "0" * 400, "1e308",
                                    "1.7976931348623157e308", "-1.7976931348623157e308",
                                    "1.7976931348623158e308", "1e309", "1" + "0" * 308])
def test_opa_range_of_exact_numbers(number, tmp_path):
    """p12 of the review: the scales of 10^-309 and below used to compare as
    equal in Rego. Inside the range of F.5 OPA agrees with norms-eval,
    outside it both refuse the observation."""
    sos = _small(RANGE_ITEMS)
    lines = ['{"t": 0, "values": {"A.x": %s}}' % number, '{"t": 1e0, "end": true}']
    refs = [S.reference(sos, lines)]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]), monitor_package("C"),
                    [lines], refs, tmp_path)
    assert S.compare(refs, got) == []


@needs_opa
@pytest.mark.parametrize("number", ["1e-5", "1e-700", "1.7976931348623157e308", "1e309",
                                    "1" + "0" * 308, "1" + "0" * 309])
def test_opa_range_of_request_and_bindings(number, tmp_path):
    """p15 of the review: the request and the bindings are checked like the
    observation, whether they come with the first observation or as
    input.request / input.bindings."""
    sos = _small("      guarantee:\n        - \"request.x > 0\"\n        - \"A.z == 1\"\n")
    rego = generate_norms_monitor_rego(sos, sos.contracts[0])
    lines = ['{"t": 0, "request": {"x": %s}, "values": {"A.z": 1}}' % number,
             '{"t": 1, "end": true}']
    refs = [S.reference(sos, lines)]
    got = S.run_opa(rego, monitor_package("C"), [lines], refs, tmp_path)
    assert S.compare(refs, got) == []
    refused = "error" in refs[0]
    assert refused == (number in ("1e-700", "1e309", "1" + "0" * 309))
    # a binding is an integer: the other numbers are refused for that
    for key in ("request", "bindings") if number.isdigit() else ("request",):
        tmp = tmp_path / key
        tmp.mkdir()
        (tmp / "m.rego").write_text(rego, encoding="utf-8")
        (tmp / "in.json").write_text(
            '{"state": null, "observation": {"t": 0, "values": {"A.z": 1}, "end": true}, '
            '"%s": {"x": %s}}' % (key, number), encoding="utf-8")
        proc = subprocess.run([S.opa_binary(), "eval", "-d", str(tmp / "m.rego"), "-i",
                               str(tmp / "in.json"), "--format", "json",
                               f"data.{monitor_package('C')}.result"],
                              capture_output=True, text=True)
        out = json.loads(proc.stdout)["result"][0]["expressions"][0]["value"]
        assert ("outside the range" in (out.get("error") or "")) == refused, (key, out)


def test_rego_refuses_a_product_beyond_its_scales():
    product = " * ".join(["A.x"] * 11)
    sos = _small(f"      norms:\n        - {{id: n, kind: prohibition, bearer: A, "
                 f"content: \"{product} > 1\"}}\n")
    with pytest.raises(NormsTargetUnsupported, match="more than 4095 decimals"):
        generate_norms_monitor_rego(sos, sos.contracts[0])


DEADLINE = ("      norms:\n        - {id: o, kind: obligation, bearer: A, trigger: \"B -> A : req\",\n"
            "           content: \"B -> A : ack\", deadline: 0.0005}\n")


@needs_opa
def test_opa_numeric_deadline_is_exact(tmp_path):
    sos = _small(DEADLINE)
    m = '"messages": [{"from": "B", "to": "A", "name": "%s"}]'
    traces = [['{"t": 0, %s}' % (m % "req"), '{"t": %s, %s}' % (at, m % "ack")]
              for at in ("0.0005", "0.0006")]
    refs = [S.reference(sos, l) for l in traces]
    assert [r["steps"][-1]["norms"]["o"][0] for r in refs] == ["fulfilled", "violated"]
    got = S.run_opa(generate_norms_monitor_rego(sos, sos.contracts[0]), monitor_package("C"),
                    traces, refs, tmp_path)
    assert S.compare(refs, got) == []


@needs_evm
def test_evm_numeric_deadline_is_exact(tmp_path):
    m = '"messages": [{"from": "B", "to": "A", "name": "%s"}]'
    traces = [['{"t": 0, %s}' % (m % "req"), '{"t": %s, %s}' % (at, m % "ack")]
              for at in ("0.0005", "0.0006")]
    refs, got = _evm(_small(DEADLINE), traces, tmp_path)
    assert S.compare(refs, got) == []


@needs_solc
def test_runtime_estimate_is_above_solc(tmp_path):
    """The runtime code does not depend on the CADL contract; cadl codegen
    refuses a monitor whose estimate exceeds EIP-170, and the estimate is
    above what solc writes with 1 and with 200 runs."""
    from cadl.codegen.solidity.norms_monitor_sol import RUNTIME_ESTIMATE, RUNTIME_LIMIT
    sos = parse_file(RICH)
    text = generate_norms_monitor_sol(sos, sos.contracts[0])
    assert "pragma solidity >=0.8.24 <=0.8.37;" in text
    for runs in (1, 200):
        compiled = S.compile_solidity(text, "CNormsMonitor", tmp_path / str(runs), runs=runs)
        for name, c in compiled.items():
            if not c["bin"]:
                continue
            short = name.split(":")[1]
            key = "monitor" if short == "CNormsMonitor" else short
            assert c["runtime"] <= RUNTIME_ESTIMATE[key] <= RUNTIME_LIMIT, (runs, short)


@needs_solc
def test_runtime_estimate_of_a_monitor_with_versions_is_above_solc(tmp_path):
    """As above for the monitor with versions and its libraries
    (`runtime_estimate`, cadl 0.3.55)."""
    from cadl.codegen.solidity.norms_monitor_sol import RUNTIME_LIMIT, runtime_estimate
    v1, v2 = EXAMPLES / "amendment_norms_v1.cadl", EXAMPLES / "amendment_norms_v2.cadl"
    [m] = norms_monitors(parse_file(v2), "solidity", [parse_file(v1)], shared=False)
    assert m["text"] is not None, m["reasons"]
    estimate = runtime_estimate(m["text"])
    for runs in (1, 200):
        compiled = S.compile_solidity(m["text"], m["file"], tmp_path / str(runs), runs=runs)
        for name, c in compiled.items():
            if not c["bin"]:
                continue
            short = name.split(":")[1]
            key = "monitor" if short.endswith("NormsMonitor") else short
            assert c["runtime"] <= estimate[key] <= RUNTIME_LIMIT, (runs, short)


def _hex(x) -> str:
    x = x if isinstance(x, str) else x.hex()
    return "0x" + x.removeprefix("0x")


@needs_evm
def test_evm_commits_to_every_call_and_the_state_after_it(tmp_path):
    """cadl 0.3.55: every call of the reporter appends to a chain of
    commitments, c_k = keccak256(abi.encode(c_(k-1), keccak256(calldata),
    state)), emitted as Commitment. The same calls give the same chain; a
    trace that differs from some observation on keeps the chain before it."""
    sos = parse_file(EXAMPLE)
    contract = sos.contracts[0]
    lines = _ex_traces()[0]
    other = list(lines)
    rec = json.loads(other[-1])
    rec["t"] = rec["t"] + 1
    other[-1] = json.dumps(rec)
    runs = [S.sol_run(x, []) for x in (lines, lines, other)]
    compiled = S.compile_solidity(generate_norms_monitor_sol(sos, contract),
                                  monitor_name(contract.id), tmp_path)
    key = f"Monitor.sol:{monitor_name(contract.id)}"
    raw = S.run_evm(compiled, key, runs, tmp_path)
    chains = []
    for results in raw:
        logs = [[_hex(v) if k else v for k, v in enumerate(vals)]
                for r in results for name, vals in r["logs"] if name == "Commitment"]
        # one commitment per observation (and finish); begin() made the first
        assert len(logs) == len(results)
        assert [x[0] for x in logs] == list(range(2, len(results) + 2))
        chains.append(logs)
    assert chains[0] == chains[1]
    n = len(chains[0])
    assert chains[2][:n - 2] == chains[0][:n - 2] and chains[2][-1] != chains[0][-1]
    # recompute the inputs from the calls and each link from its parts
    calls = [["observe", st["observe"]] if "observe" in st else ["finish", []]
             for st in runs[0]["steps"]]
    links = [[chains[0][k - 1][3], x[1], x[2]] for k, x in enumerate(chains[0]) if k > 0]
    got = S.commitment_hashes(compiled[key]["abi"], calls, links, tmp_path / "chain")
    assert got["inputs"] == [x[1] for x in chains[0]]
    assert got["links"] == [x[3] for x in chains[0][1:]]
