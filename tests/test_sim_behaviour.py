"""`cadl sim-gen -t behaviour`: a simulator whose agents keep or break the
norms, judged by the generated monitor. Its traces are checked here with
`cadl norms-eval`, independently of the monitor the simulator used."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from cadl.norms_eval import evaluate, parse_trace
from cadl.parser import parse_file
from cadl.sim.behaviour import BehaviourError, behaviour_scenario, generate_behaviour

ROOT = Path(__file__).parent.parent
EXAMPLES = ROOT / "examples"
ROBOT = EXAMPLES / "norms_robot_delivery.cadl"


def test_scenario_of_the_robot_example():
    sc = behaviour_scenario(parse_file(str(ROBOT)))["contracts"]["DELIVERY_SLA"]
    names = {m["name"]: m for m in sc["messages"]}
    assert names["route_assignment"]["roles"] == ["trigger:acknowledge", "transition:assign"]
    assert names["ack"]["args"] == ["accepted"]          # a symbol
    norms = {n["id"]: n for n in sc["norms"]}
    assert norms["acknowledge"]["deadline"] == 5.0
    assert norms["acknowledge"]["reparation"] == "report_failure"
    assert norms["reassign"]["effects"] == {"discharge": ["acknowledge", "report_failure"]}
    assert norms["no_low_battery_driving"]["content"]["predicate"].startswith("ROBOT[i].battery")
    status = sc["quantities"]["ROBOT[i].status"]["values"]
    assert {"InTransit", "Delivered"} <= set(status)
    assert {9, 10, 11} <= set(sc["quantities"]["ROBOT[i].battery"]["values"])
    assert sc["variables"] == {"i": [1, 3]}              # ROBOT[1..N]: three members
    trs = {t["id"]: t for t in sc["lifecycle"]["transitions"]}
    assert trs["complete"]["condition"] == [["ROBOT[i].status", "==", "Delivered"]]


def test_a_file_without_norms_is_refused():
    with pytest.raises(BehaviourError, match="norms"):
        behaviour_scenario(parse_file(str(EXAMPLES / "a_sos_robot_delivery.cadl")))


def _simulate(path: Path, out: Path, *extra: str) -> tuple[int, dict, str]:
    generate_behaviour(parse_file(str(path)), out)
    proc = subprocess.run(
        [sys.executable, str(out / "simulate.py"), "--instances", "12", "--seed", "3",
         "--faults", "each", "--out", str(out / "runs"), *extra],
        capture_output=True, text=True, timeout=600)
    assert proc.returncode in (0, 1), proc.stderr[-3000:]
    return proc.returncode, json.loads((out / "runs" / "summary.json").read_text()), proc.stdout


def _check_with_norms_eval(path: Path, runs: Path, summary: dict,
                           also: frozenset = frozenset()) -> int:
    """Every trace: no norm violated in a baseline run, only broken norms
    in a fault run (and the norms `also`); returns the number of traces
    checked."""
    sos = parse_file(str(path))
    n = 0
    for cid, rows in summary.items():
        for row in rows:
            faults = set(row["faults"])
            for trace in sorted((runs / cid / row["scenario"]).glob("*.jsonl")):
                lines = trace.read_text().splitlines()
                res = evaluate(sos, parse_trace(lines), cid)
                violated = {x["id"] for x in res["norms"] if x["state"] == "violated"}
                assert violated <= faults | also, (trace, violated)
                n += 1
    return n


def test_robot_example_every_fault_is_found(tmp_path):
    code, summary, out = _simulate(ROBOT, tmp_path)
    rows = {r["scenario"]: r for r in summary["DELIVERY_SLA"]}
    assert set(rows) == {"baseline", "acknowledge", "acknowledge+report_failure",
                         "no_low_battery_driving"}, out
    assert rows["baseline"]["injected"] == 0 and not rows["baseline"]["unexpected"]
    for name in ("acknowledge", "acknowledge+report_failure", "no_low_battery_driving"):
        r = rows[name]
        assert r["injected"] > 0 and r["missed"] == 0 and not r["unexpected"], (name, r)
        assert r["detected"] + r["cancelled"] == r["injected"], (name, r)
        assert r["detected"] >= r["injected"] - 1, (name, r)
    assert code == 0, out
    assert _check_with_norms_eval(ROBOT, tmp_path / "runs", summary) == 48


def test_late_fault_mode(tmp_path):
    generate_behaviour(parse_file(str(ROBOT)), tmp_path)
    proc = subprocess.run(
        [sys.executable, str(tmp_path / "simulate.py"), "--instances", "8", "--fault",
         "acknowledge", "--fault-mode", "late", "--out", str(tmp_path / "runs")],
        capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    summary = json.loads((tmp_path / "runs" / "summary.json").read_text())
    r = summary["DELIVERY_SLA"][0]
    assert r["scenario"] == "acknowledge" and r["detected"] == r["injected"] > 0
    # the acknowledgement is sent, but after the deadline
    late = 0
    for trace in (tmp_path / "runs" / "DELIVERY_SLA" / "acknowledge").glob("*.jsonl"):
        late += any(m["name"] == "ack" for line in trace.read_text().splitlines()
                    for m in json.loads(line).get("messages", []))
    assert late > 0


def test_design_error_shows_as_another_violation(tmp_path):
    """norms_check_conflict plants a reparation with a deadline of 0s
    (apologise): once report_status is broken, apologise is violated too,
    whatever its bearer does. The simulator reports it as a violation of
    another norm, and norms-eval agrees on every trace."""
    path = EXAMPLES / "norms_check_conflict.cadl"
    code, summary, out = _simulate(path, tmp_path)
    assert code == 1, out
    rows = summary["STATUS_REPORTING"]
    assert any(set(r["unexpected"]) == {"apologise"} for r in rows), out
    for r in rows:
        assert set(r["unexpected"]) <= {"apologise"} and r["missed"] == 0, (r, out)
    assert _check_with_norms_eval(path, tmp_path / "runs", summary,
                                  frozenset({"apologise"})) > 0


def test_cli(tmp_path):
    out = tmp_path / "sim"
    proc = subprocess.run(
        [sys.executable, "-c", "import sys; from cadl.cli import main; sys.exit(main())",
         "sim-gen", str(ROBOT), "-t", "behaviour", "-o", str(out)],
        capture_output=True, text=True, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    assert {p.name for p in out.iterdir()} == {"simulate.py", "scenario.json", "norms_monitor.py"}
    assert "DELIVERY_SLA: 5 norms" in proc.stdout
    proc = subprocess.run(
        [sys.executable, "-c", "import sys; from cadl.cli import main; sys.exit(main())",
         "sim-gen", str(ROBOT), "-t", "behaviour"], capture_output=True, text=True, cwd=ROOT)
    assert proc.returncode == 1 and "--output DIR" in proc.stderr


def test_event_content_and_sum_of_quantities(tmp_path):
    """An obligation whose content is an institutional event is fulfilled
    by one of the messages that create it, and broken by withholding them
    all; the quantities of a sum compared with a literal take values that
    put the sum on either side of it."""
    path = Path(__file__).parent / "data" / "sim_event_and_sum.cadl"
    sc = behaviour_scenario(parse_file(str(path)))["contracts"]["TOKEN_USE"]
    w = sc["quantities"]["PUBLISHER.w_a"]["values"]
    assert 3 * max(w) >= 80 > 3 * min(w), w
    code, summary, out = _simulate(path, tmp_path)
    rows = {r["scenario"]: r for r in summary["TOKEN_USE"]}
    for name in ("answer_ingest", "full_needs_80"):
        r = rows[name]
        assert r["injected"] > 0 and r["detected"] == r["injected"], (name, r, out)
    assert not rows["baseline"]["unexpected"] and code == 0, out
    assert _check_with_norms_eval(path, tmp_path / "runs", summary) == 36
