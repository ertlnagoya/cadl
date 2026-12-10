"""`cadl assurance-gsn`: an assurance case in GSN assembled from the results
of verify, norms-check, the behaviour simulator and a decision record."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from cadl.assurance import (AssuranceError, build, read_norms_check, read_simulations,
                            to_dot, to_yaml)
from cadl.parser import parse_file
from cadl.verifier import VerificationResult

ROOT = Path(__file__).parent.parent
EXAMPLES = ROOT / "examples"
ROBOT = EXAMPLES / "norms_robot_delivery.cadl"


def _yes(answer=True):
    return {"answer": answer}


def _nc(tmp_path, norms, conflicts=(), name="nc.json", contract="DELIVERY_SLA"):
    p = tmp_path / name
    p.write_text(json.dumps({
        "contract": contract, "norms": norms, "findings": [],
        "conflicts": [{"norms": list(c), "confirmed": True} for c in conflicts]}))
    return p


ROBOT_NC = [
    {"id": "acknowledge", "kind": "obligation", "status": "model", "reason": "",
     "activatable": _yes(), "violable": _yes(), "fulfillable": _yes(),
     "keepable": _yes(), "reparation": _yes()},
    {"id": "report_failure", "kind": "obligation", "status": "model", "reason": "",
     "activatable": _yes(), "violable": _yes(), "fulfillable": _yes(), "keepable": _yes()},
    {"id": "no_low_battery_driving", "kind": "prohibition", "status": "model", "reason": "",
     "activatable": _yes(), "violable": _yes(), "fulfillable": _yes(), "keepable": _yes()},
    {"id": "may_return_to_charge", "kind": "permission", "status": "model", "reason": "",
     "activatable": _yes()},
    {"id": "reassign", "kind": "power", "status": "model", "reason": "",
     "activatable": _yes(), "exercisable": _yes()},
]


def _sim(tmp_path, rows, name="summary.json"):
    p = tmp_path / name
    p.write_text(json.dumps({"DELIVERY_SLA": rows}))
    return p


def _row(faults, injected=10, detected=10, missed=0, cancelled=0, unexpected=None):
    return {"scenario": "+".join(faults) or "baseline", "faults": faults, "instances": 10,
            "injected": injected, "detected": detected, "cancelled": cancelled,
            "missed": missed, "unexpected": unexpected or {}}


def _texts(case, kind):
    return [n["text"] for n in case["nodes"] if n["type"] == kind]


def test_robot_case_without_counter_evidence(tmp_path):
    sos = parse_file(str(ROBOT))
    nc = read_norms_check([_nc(tmp_path, ROBOT_NC)])
    sim = read_simulations([_sim(tmp_path, [
        _row([], 0, 0), _row(["acknowledge"]), _row(["no_low_battery_driving"], 10, 9,
                                                    cancelled=1)])])
    case = build(sos, ROBOT, [VerificationResult("x", "passed", "")], nc, sim)
    assert case["summary"]["counters"] == 0
    assert case["summary"]["with_design_evidence"] == 5
    assert case["summary"]["with_run_evidence"] == 2
    goals = _texts(case, "goal")
    assert goals[0] == f"The norms of {sos.name} hold"
    assert any(g.startswith("DELIVERY_SLA.acknowledge (obligation of ROBOT[i])") for g in goals)
    sols = _texts(case, "solution")
    assert "norms-check: acknowledge can be violated, can be fulfilled, its reparation can be " \
           "activated; no conflict" in sols
    assert any(s.startswith("simulation: the monitor reported the violation in 10 of 10 "
                            "instances in which acknowledge was broken") for s in sols)
    assert "cadl verify: 1 of 1 checks passed" in sols
    assert any("discharged or the instance ended" in c for c in _texts(case, "context"))
    # every reference resolves, and every node but the top goal has a parent
    ids = {n["id"] for n in case["nodes"]}
    children = [c for n in case["nodes"] for k in ("supported_by", "in_context_of")
                for c in n.get(k, [])]
    assert set(children) <= ids and ids - set(children) == {"G1"}
    assert all(n["by"] == "tool" for n in case["nodes"])


def test_counter_evidence(tmp_path):
    sos = parse_file(str(ROBOT))
    rows = [dict(r) for r in ROBOT_NC]
    rows[1] = {**rows[1], "keepable": _yes(False)}
    rows[4] = {**rows[4], "exercisable": _yes(False)}
    nc = read_norms_check([_nc(tmp_path, rows, [("acknowledge", "no_low_battery_driving")])])
    sim = read_simulations([_sim(tmp_path, [
        _row(["acknowledge"], 10, 8, missed=2, unexpected={"report_failure": 3})])])
    case = build(sos, ROBOT, [VerificationResult("Deadlock", "failed", "stuck")], nc, sim)
    counters = _texts(case, "counter")
    assert "norms-check: report_failure: it can be activated in a state from which every " \
           "continuation violates it" in counters
    assert "norms-check: reassign: it is never exercised" in counters
    assert "norms-check: acknowledge: it is in conflict with no_low_battery_driving" in counters
    assert "norms-check: no_low_battery_driving: it is in conflict with acknowledge" in counters
    assert "simulation: 2 of 10 instances in which acknowledge was broken ended with it " \
           "fulfilled" in counters
    assert "simulation: report_failure was violated in 3 instances in which it was not " \
           "broken" in counters
    assert "verify: Deadlock: stuck" in counters
    assert case["summary"]["counters"] == len(counters) == 7


def test_norm_without_evidence_is_undeveloped(tmp_path):
    sos = parse_file(str(ROBOT))
    nc = read_norms_check([_nc(tmp_path, ROBOT_NC[:2])])
    case = build(sos, ROBOT, None, nc, None)
    undeveloped = [n["text"] for n in case["nodes"] if n.get("undeveloped")]
    assert len(undeveloped) == 3 and case["summary"]["without_evidence"] == [
        "DELIVERY_SLA.no_low_battery_driving", "DELIVERY_SLA.may_return_to_charge",
        "DELIVERY_SLA.reassign"]
    # no verify results: no goal on the contracts
    assert not any("assumptions and guarantees" in g for g in _texts(case, "goal"))


def test_decision_record_errors_are_counter_evidence():
    sos = parse_file(str(ROBOT))
    dec = {"entries": 10, "errors": [
        {"rule": "L-11", "line": 8, "entry": "D1",
         "what": "anchoring_period is decided by OPERATORS"}],
        "findings": [{"finding": "open_follow_up", "text": "F1 is open"}],
        "predictions": {"total": 4, "checked": 4, "missed": 0}}
    case = build(sos, ROBOT, None, None, None, dec, "decisions.jsonl")
    assert "decisions-verify L-11 (line 8, D1): anchoring_period is decided by OPERATORS" \
        in _texts(case, "counter")
    assert "cadl decisions-verify: 10 entries, 1 errors; predictions checked 4 of 4 " \
           "(missed 0)" in _texts(case, "solution")
    assert "decisions-verify finding open_follow_up: F1 is open" in _texts(case, "context")


def test_purpose_model_is_argued_over_interests(tmp_path):
    path = EXAMPLES / "purpose_av_responder_v2.cadl"
    sos = parse_file(str(path))
    case = build(sos, path)
    goals = _texts(case, "goal")
    assert any(g.startswith("The norms that serve ") for g in goals)
    # one goal per norm, even for a norm that serves several interests
    norm_goals = [n for n in case["nodes"] if n["type"] == "goal" and n.get("ref", "").count(".") == 1]
    assert norm_goals and len({n["text"] for n in norm_goals}) == len(norm_goals)


def test_a_model_without_norms_is_refused():
    with pytest.raises(AssuranceError, match="norms: 0.1"):
        build(parse_file(str(EXAMPLES / "a_sos_robot_delivery.cadl")))


def test_bad_inputs_are_refused(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("[1, 2]")
    with pytest.raises(AssuranceError, match="norms-check"):
        read_norms_check([p])
    with pytest.raises(AssuranceError, match="summary.json"):
        read_simulations([p])
    p.write_text("{")
    with pytest.raises(AssuranceError, match="cannot read"):
        read_norms_check([p])


def test_yaml_and_dot(tmp_path):
    sos = parse_file(str(ROBOT))
    case = build(sos, ROBOT, None, read_norms_check([_nc(tmp_path, ROBOT_NC)]))
    data = yaml.safe_load(to_yaml(case))
    assert data["format"] == "cadl-assurance-gsn/1"
    assert data["nodes"][0] == {"id": "G1", "type": "goal",
                                "text": "The norms of " + sos.name + " hold",
                                "supported_by": ["S1"], "in_context_of": ["C1"], "by": "tool"}
    dot = to_dot(case)
    assert dot.startswith("digraph GSN {") and "G1 -> S1;" in dot
    assert "G1 -> C1 [arrowhead=empty, style=dashed];" in dot


def _cli(*args):
    return subprocess.run(
        [sys.executable, "-c", "import sys; from cadl.cli import main; sys.exit(main())",
         "assurance-gsn", *map(str, args)], capture_output=True, text=True, cwd=ROOT)


def test_cli(tmp_path):
    nc = _nc(tmp_path, ROBOT_NC)
    out = tmp_path / "case.yaml"
    proc = _cli(ROBOT, "--norms-check", nc, "--no-verify", "-o", out)
    assert proc.returncode == 0, proc.stderr
    assert "with design-time evidence 5" in proc.stdout
    assert yaml.safe_load(out.read_text())["nodes"]
    rows = [dict(r) for r in ROBOT_NC]
    rows[4] = {**rows[4], "exercisable": _yes(False)}
    proc = _cli(ROBOT, "--norms-check", _nc(tmp_path, rows, name="bad.json"), "--no-verify",
                "--format", "json")
    assert proc.returncode == 1, proc.stderr
    assert json.loads(proc.stdout)["summary"]["counters"] == 1
    assert _cli(ROBOT, "--norms-check", tmp_path / "missing.json").returncode == 2
    assert _cli(EXAMPLES / "a_sos_robot_delivery.cadl").returncode == 2
