"""`cadl norms-replay` (cadl/norms_replay.py): the generated norms monitors
of the targets python, opa and solidity run on recorded traces and compared
with norms-eval. The opa and solidity cases are skipped without their tools,
as in tests/test_norms_monitor_targets.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import cadl.codegen
from cadl.norms_replay import replay_files
from cadl.parser import parse

from tests import norms_targets_support as S

ROOT = Path(__file__).parent.parent
EXAMPLE = ROOT / "examples" / "norms_robot_delivery.cadl"
TRACES = sorted((ROOT / "examples" / "traces").glob("norms_robot_delivery_*.jsonl"))
VIOLATED = ROOT / "examples" / "traces" / "norms_robot_delivery_c_violated.jsonl"

needs_opa = pytest.mark.skipif(S.opa_binary() is None, reason="the opa binary is not on PATH")
REQUIRE_EVM = os.environ.get("CADL_REQUIRE_EVM") == "1"
needs_evm = pytest.mark.skipif(
    not REQUIRE_EVM and (S.solc_binary() is None or S.evm_python() is None),
    reason="no solc, or no EVM (CADL_EVM_PYTHON: a Python with eth-tester[py-evm])")


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "cadl.cli", "norms-replay", *args],
                          capture_output=True, text=True)


def _traces() -> list:
    return [x for t in TRACES for x in ("--trace", str(t))]


def test_python_monitor_on_the_example_traces():
    proc = _cli(str(EXAMPLE), *_traces(), "-t", "python", "--format", "json")
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)
    assert r["contract"] == "DELIVERY_SLA" and r["ok"]
    assert r["summary"] == {"python": {"same": 5, "different": 0, "refused": 0}}
    assert all(t["targets"]["python"]["verdicts"] == t["norms_eval"] for t in r["traces"])


@needs_opa
def test_opa_monitor_on_the_example_traces():
    proc = _cli(str(EXAMPLE), *_traces(), "-t", "opa")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "opa: 5 same, 0 different, 0 refused" in proc.stdout


@needs_evm
def test_solidity_monitor_on_an_evm():
    r = replay_files(EXAMPLE, TRACES, targets=["solidity"])
    assert r["ok"] and r["summary"]["solidity"]["same"] == 5, r


def _mutated(monkeypatch, old: str, new: str) -> None:
    """The opa and solidity monitors of the file with `old` replaced by
    `new`: generated code that does not follow the model."""
    text = EXAMPLE.read_text(encoding="utf-8")
    assert old in text
    other = parse(text.replace(old, new))
    real = cadl.codegen.norms_monitors
    monkeypatch.setattr(cadl.codegen, "norms_monitors",
                        lambda sos, target, versions=None: real(other, target, versions))


@needs_opa
def test_a_monitor_that_differs_is_reported(monkeypatch):
    """The deadline of `acknowledge` is 10s in the monitor and 5s in the
    file: the monitor misses the violation of trace c."""
    _mutated(monkeypatch, "deadline: 5s", "deadline: 10s")
    r = replay_files(EXAMPLE, [VIOLATED], targets=["opa"])
    assert not r["ok"]
    [t] = r["traces"]
    e = t["targets"]["opa"]
    assert e["status"] == "different"
    d = e["difference"]
    # the first report that differs: the deadline after the assignment at t=1
    assert d["step"] == 2
    assert d["expected"] == {"next_deadline": 6.0} and d["monitor"] == {"next_deadline": 11.0}
    assert t["norms_eval"]["acknowledge"] == "violated"
    assert e["verdicts"]["acknowledge"] != "violated"


@needs_opa
def test_exit_status_one_when_a_monitor_differs(monkeypatch, tmp_path, capsys):
    from cadl.cli import main
    _mutated(monkeypatch, "deadline: 5s", "deadline: 10s")
    code = main(["norms-replay", str(EXAMPLE), "--trace", str(VIOLATED), "-t", "opa"])
    out = capsys.readouterr().out
    assert code == 1
    assert "opa differs after observation" in out and "opa: 0 same, 1 different" in out


@needs_opa
def test_a_list_value_is_refused_by_opa_not_python(tmp_path):
    trace = tmp_path / "list.jsonl"
    lines = VIOLATED.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["values"]["DISPATCHER.queue"] = [1, 2]
    trace.write_text("\n".join([json.dumps(first)] + lines[1:]) + "\n", encoding="utf-8")
    r = replay_files(EXAMPLE, [trace], targets=["python", "opa"])
    [t] = r["traces"]
    assert t["targets"]["python"]["status"] == "same"
    assert t["targets"]["opa"]["status"] == "refused"
    assert r["ok"]


def test_a_number_with_seven_decimals_is_refused_by_solidity(tmp_path):
    from cadl.norms_replay import six_decimals
    assert six_decimals(['{"t": 1.123456}'])
    assert not six_decimals(['{"t": 1.1234567}'])


def test_a_trace_that_norms_eval_refuses(tmp_path):
    trace = tmp_path / "back.jsonl"
    trace.write_text('{"t": 5, "bindings": {"i": 2}}\n{"t": 1}\n', encoding="utf-8")
    r = replay_files(EXAMPLE, [trace], targets=["python"])
    [t] = r["traces"]
    assert "error" in t["norms_eval"] and t["targets"] == {}
    assert r["ok"]


def test_a_named_target_without_its_tool_is_a_usage_error(tmp_path):
    proc = _cli(str(EXAMPLE), "--trace", str(VIOLATED), "-t", "opa",
                "--opa", str(tmp_path / "no-opa"))
    assert proc.returncode == 2
    assert "opa was not run" in proc.stderr


def test_without_target_a_missing_tool_is_left_out(tmp_path, monkeypatch):
    monkeypatch.delenv("CADL_EVM_PYTHON", raising=False)
    proc = _cli(str(EXAMPLE), "--trace", str(VIOLATED), "--opa", str(tmp_path / "no-opa"))
    assert proc.returncode == 0, proc.stderr
    assert "opa: not run" in proc.stdout and "python: 1 same" in proc.stdout


def test_keep_writes_the_monitors(tmp_path):
    r = replay_files(EXAMPLE, [VIOLATED], targets=["python"], keep=str(tmp_path / "k"))
    assert Path(r["targets"]["python"]["monitor"]).exists()


def test_a_target_named_twice_runs_once():
    r = replay_files(EXAMPLE, [VIOLATED], targets=["python", "python"])
    assert r["summary"] == {"python": {"same": 1, "different": 0, "refused": 0}}


# --- versions of a run (Appendix K, K.11) -----------------------------------------------

V1 = ROOT / "examples" / "amendment_norms_v1.cadl"
V2 = ROOT / "examples" / "amendment_norms_v2.cadl"
AMEND = [ROOT / "examples" / "traces" / "amendment_norms_v1_a_switch.jsonl",
         ROOT / "examples" / "traces" / "amendment_norms_v1_b_keep.jsonl"]


def _hour():
    from cadl.norms_eval import TimeBase
    return TimeBase(period=3600)


def test_name_versions_by_the_effective_times():
    from cadl.norms_eval import VersionChain, load_version, version_info
    from cadl.norms_replay import name_versions
    chain = VersionChain([version_info(load_version(p)) for p in (V1, V2)], _hour())
    lines = AMEND[0].read_text(encoding="utf-8").splitlines()
    named = [json.loads(x).get("version") for x in name_versions(lines, chain)]
    assert named == [None, "2", None, None]            # t=3600 starts period 2
    late = ['{"t": 3700, "bindings": {"i": 1}}', '{"t": 3710}']
    assert [json.loads(x).get("version") for x in name_versions(late, chain)] == ["2", None]


def test_python_monitor_with_versions_and_a_period():
    proc = _cli(str(V1), "--version", str(V2), "--period", "3600s",
                *[x for t in AMEND for x in ("--trace", str(t))], "-t", "python",
                "--format", "json")
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)
    assert r["versions"] == [str(V2)]
    assert r["summary"] == {"python": {"same": 2, "different": 0, "refused": 0}}
    # the switch shortens the deadline of pick_up to 90 s: violated in trace a
    assert r["traces"][0]["norms_eval"]["pick_up"] == "violated"
    assert r["traces"][1]["norms_eval"]["pick_up"] == "fulfilled"


@needs_opa
def test_opa_monitor_with_versions_and_a_period(tmp_path):
    r = replay_files(V1, AMEND, targets=["opa"], version_paths=[V2], base=_hour(),
                     keep=str(tmp_path / "k"))
    assert r["ok"] and r["summary"]["opa"]["same"] == 2, r
    sent = json.loads((tmp_path / "k" / "opa" / "run" / "input.json").read_text())
    assert [o.get("version") for o in sent["traces"][0]["obs"]] == [None, "2", None, None]


@needs_evm
def test_solidity_monitor_with_versions_on_an_evm():
    r = replay_files(V1, AMEND, targets=["solidity"], version_paths=[V2], base=_hour())
    assert r["ok"] and r["summary"]["solidity"]["same"] == 2, r


@needs_opa
def test_a_monitor_with_versions_that_differs_is_reported(monkeypatch):
    """Version 2 of the monitor has a deadline of 60 s, the file 90 s."""
    from cadl.norms_eval import load_version
    text = V2.read_text(encoding="utf-8")
    other = parse(text.replace("deadline: 90s", "deadline: 60s").replace("value: 90s",
                                                                        "value: 60s"))
    real = cadl.codegen.norms_monitors
    monkeypatch.setattr(cadl.codegen, "norms_monitors",
                        lambda sos, target, versions=None: real(sos, target, [other]))
    assert load_version(V2)                              # the file itself is valid
    r = replay_files(V1, AMEND[:1], targets=["opa"], version_paths=[V2], base=_hour())
    e = r["traces"][0]["targets"]["opa"]
    assert not r["ok"] and e["status"] == "different"
    assert e["difference"]["step"] == 2
    assert e["difference"]["expected"]["next_deadline"] == 3640.0
    assert e["difference"]["monitor"]["next_deadline"] == 3610.0


@needs_opa
def test_versions_with_regimes(tmp_path):
    """Versions whose regimes take the contract out of force: the trace
    names the version and the regime; the reference is the Python monitor
    with run_versions."""
    from tests.test_regime_runtime import _with_regimes
    a, b = tmp_path / "v1.cadl", tmp_path / "v2.cadl"
    a.write_text(_with_regimes(V1, "DELIVERY_SLA"), encoding="utf-8")
    b.write_text(_with_regimes(V2, "DELIVERY_SLA"), encoding="utf-8")
    frozen = tmp_path / "frozen.jsonl"
    frozen.write_text("\n".join([
        '{"t": 0, "bindings": {"i": 1}}', '{"t": 10, "regime": "STORM"}',
        '{"t": 20, "state": "PickedUp"}', '{"t": 30, "version": "2"}',
        '{"t": 40, "regime": "NORMAL"}', '{"t": 45, "end": false}']) + "\n", encoding="utf-8")
    violated = tmp_path / "violated.jsonl"
    violated.write_text("\n".join([
        '{"t": 0, "bindings": {"i": 1}}', '{"t": 100}', '{"t": 110, "regime": "STORM"}',
        '{"t": 120, "version": "2"}', '{"t": 130, "end": true}']) + "\n", encoding="utf-8")
    r = replay_files(a, [frozen, violated], targets=["python", "opa"], version_paths=[b])
    assert r["regimes"] and r["ok"], r
    assert r["summary"]["opa"] == {"same": 2, "different": 0, "refused": 0}
    assert r["traces"][1]["norms_eval"]["pick_up"] == "violated"


@needs_opa
def test_regimes_that_all_have_the_contract_in_force(tmp_path):
    """The monitor is that of the file without regimes: (regime_data);
    norms-replay leaves out the key "regime" of the trace for it."""
    from tests.test_regime_runtime import _with_regimes
    path = tmp_path / "all.cadl"
    path.write_text(_with_regimes(EXAMPLE, "DELIVERY_SLA").replace(
        "suspended: [DELIVERY_SLA]", "active: [DELIVERY_SLA]"), encoding="utf-8")
    trace = tmp_path / "storm.jsonl"
    lines = VIOLATED.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["regime"] = "STORM"
    trace.write_text("\n".join([json.dumps(first)] + lines[1:]) + "\n", encoding="utf-8")
    r = replay_files(path, [trace], targets=["python", "opa"])
    assert not r["regimes"] and r["ok"], r
    assert r["summary"]["opa"]["same"] == 1
