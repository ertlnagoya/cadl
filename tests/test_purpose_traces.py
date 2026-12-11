"""The interests and the basis of a norm in the records of its verdicts
(purpose 0.1, Appendix M, M.9): `cadl norms-eval`, the Python monitor and
the Rego monitor write them next to each violation."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cadl.codegen import generate
from cadl.codegen.norms_ir import NormsTargetUnsupported, check_versions
from cadl.metrics_eval import _from_text
from cadl.norms_eval import (TimeBase, evaluate, evaluate_files, format_text, load_version,
                             parse_trace)

ROOT = Path(__file__).resolve().parent.parent
V1 = ROOT / "examples" / "purpose_av_responder_v1.cadl"
V2 = ROOT / "examples" / "purpose_av_responder_v2.cadl"
CALL = {"from": "RESPONDER", "to": "REMOTE_OPERATOR", "name": "emergency_call"}
# the call is not answered within 30 s: answer_call is violated
LATE = [{"t": 0, "messages": [CALL]}, {"t": 45, "end": True}]

AB1777 = {"source": "veh38751_ab1777", "provision": "(b)(1)(B)", "role": "direct"}
SB1246 = {"source": "veh38751_sb1246", "provision": "(b)(1)(B)", "role": "direct"}


def _trace(tmp_path: Path, lines: list) -> Path:
    path = tmp_path / "trace.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    return path


def test_a_violation_carries_the_interests_and_the_basis(tmp_path):
    r = evaluate_files(V1, _trace(tmp_path, LATE), "RESPONDER_HOTLINE")
    (v,) = r["violations"]
    assert v["norm"] == "answer_call"
    assert v["serves"] == ["realtime_contact"]
    assert v["basis"] == [AB1777]
    (n,) = r["norms"]
    assert n["serves"] == ["realtime_contact"] and n["basis"] == [AB1777]
    text = format_text(r)
    assert "serves realtime_contact; basis veh38751_ab1777 (b)(1)(B)" in text


def test_the_basis_is_that_of_the_version_that_defines_the_norm(tmp_path):
    r = evaluate_files(V2, _trace(tmp_path, LATE), "RESPONDER_HOTLINE")
    assert r["violations"][0]["basis"] == [SB1246]


def test_an_instance_that_switches_versions_reports_the_new_basis(tmp_path):
    # SB 1246 (version 2) takes effect on 2028-07-01 while the call waits
    t0 = 1846022390                     # 2028-06-30T23:59:50Z
    lines = [{"t": t0, "messages": [CALL]}, {"t": t0 + 45, "end": True}]
    r = evaluate_files(V1, _trace(tmp_path, lines), "RESPONDER_HOTLINE",
                       version_paths=[V2], base=TimeBase(epoch=True))
    assert r["versions"]["follows"] == "2"
    assert r["violations"][0]["basis"] == [SB1246]


def test_without_the_extension_the_records_are_as_before(tmp_path):
    text = V1.read_text(encoding="utf-8").replace("    - purpose: 0.1\n", "")
    path = tmp_path / "plain.cadl"
    path.write_text(text, encoding="utf-8")
    r = evaluate_files(path, _trace(tmp_path, LATE), "RESPONDER_HOTLINE")
    assert "serves" not in r["violations"][0] and "basis" not in r["violations"][0]
    assert "serves" not in r["norms"][0]


def test_a_file_passed_to_evaluate_gets_the_keys_too(tmp_path):
    from cadl.parser import parse_file
    sos = parse_file(V1)                # not read with load_version
    trace = parse_trace([json.dumps(x) for x in LATE])
    r = evaluate(sos, trace, "RESPONDER_HOTLINE")
    assert r["violations"][0]["basis"] == [AB1777]


def _python_monitor(tmp_path: Path, src: Path):
    out = tmp_path / "py"
    generate(load_version(src), out, target="python")
    name = f"nm_{abs(hash(str(tmp_path)))}"
    spec = importlib.util.spec_from_file_location(name, out / "norms_monitor.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_python_monitor_writes_them(tmp_path):
    nm = _python_monitor(tmp_path, V1)
    m = nm.NormsMonitor("RESPONDER_HOTLINE")
    m.observe({"t": 0, "messages": [CALL]})
    (change,) = m.observe({"t": 45})
    assert change["verdict"] == "violated"
    assert change["serves"] == ["realtime_contact"] and change["basis"] == [AB1777]
    assert m.result()["violations"][0]["basis"] == [AB1777]
    r = nm.replay([json.dumps(x) for x in LATE], contract="RESPONDER_HOTLINE")
    assert r["violations"][0]["serves"] == ["realtime_contact"]


@pytest.mark.skipif(shutil.which("opa") is None, reason="needs the opa binary")
def test_the_rego_monitor_writes_them(tmp_path):
    # without effective:, version 1 is the first version and needs no others
    text = V1.read_text(encoding="utf-8").replace(
        '    effective: { at: "2026-07-01" }\n', "")
    src = tmp_path / "first.cadl"
    src.write_text(text, encoding="utf-8")
    out = tmp_path / "opa"
    generate(load_version(src), out, target="opa")
    rego = out / "norms_monitor_responder_hotline.rego"
    package = next(line.split()[1] for line in rego.read_text().splitlines()
                   if line.startswith("package "))

    def step(inp: dict) -> dict:
        path = tmp_path / "input.json"
        path.write_text(json.dumps(inp), encoding="utf-8")
        proc = subprocess.run(["opa", "eval", "-f", "json", "-d", str(rego), "-i", str(path),
                               f"data.{package}.result"], capture_output=True, text=True,
                              check=True)
        return json.loads(proc.stdout)["result"][0]["expressions"][0]["value"]

    r = step({"observation": {"t": 0, "messages": [CALL]}})
    r = step({"state": r["state"], "observation": {"t": 45}})
    (v,) = r["violations"]
    assert v["norm"] == "answer_call"
    assert v["serves"] == ["realtime_contact"] and v["basis"] == [AB1777]


def test_the_reason_of_a_missing_monitor_writes_the_date_once():
    sos = load_version(V1)
    contract = next(c for c in sos.contracts if c.id == "RESPONDER_HOTLINE")
    with pytest.raises(NormsTargetUnsupported) as e:
        check_versions(sos, contract, "opa")
    reason = e.value.reasons[0]
    assert "takes effect at 2026-07-01," in reason
    assert "at at" not in reason


def test_a_schedule_entry_is_written_by_its_time():
    assert _from_text({"at": "2026-07-01"}) == "2026-07-01"
    assert _from_text({"period": 3}) == "period 3"
    assert _from_text({"version": "2"}) == "version 2"
