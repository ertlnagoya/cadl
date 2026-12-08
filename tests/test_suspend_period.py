"""A period for the suspension by a power: ``effects: {suspend: [...], for: D}``
(docs/design/suspend-period.md).

The IW3IP case: the review board must review an audit record within 24
hours and may postpone the review for 72 hours. After the 72 hours the
review is due again with the time left of its 24 hours, and an
obligation that is still not met is violated (tests/data/
suspend_period_review.cadl and .jsonl). Without `for:` the deadline would
stop for ever (pattern P3 of the combination study).

The monitors of the Python, OPA and Solidity targets are compared with
norms-eval on random traces of tests/data/norms_monitor_suspend_for.cadl
in tests/test_norms_monitor.py and tests/test_norms_monitor_targets.py.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from cadl.norms_check import build_model
from cadl.norms_eval import evaluate, parse_trace, parse_trace_regimes, regime_bindings
from cadl.parser import parse, parse_file
from cadl.type_checker import type_check

DATA = Path(__file__).parent / "data"
REVIEW = DATA / "suspend_period_review.cadl"
REVIEW_TRACE = DATA / "suspend_period_review.jsonl"
H = 3600

AUDIT = {"from": "Operator", "to": "Board", "name": "audit_record"}
POSTPONE = {"from": "Board", "to": "Operator", "name": "postpone"}
RESUME = {"from": "Board", "to": "Operator", "name": "resume"}
DONE = {"from": "Board", "to": "Operator", "name": "review"}


def _lines(*records) -> list:
    return [json.dumps(r) for r in records]


def _obs(hours, *msgs, **more) -> dict:
    rec = {"t": hours * H, **more}
    if msgs:
        rec["messages"] = list(msgs)
    return rec


def _eval(sos, lines, **kw) -> dict:
    return json.loads(json.dumps(evaluate(sos, parse_trace(lines), **kw)))


def _review(result) -> dict:
    return next(n for n in result["norms"] if n["id"] == "review")


def _resumed_at(norm) -> list:
    return [h["t"] for h in norm["history"]
            if h["reason"].startswith("the period of the suspension ended")]


@pytest.fixture(scope="module")
def sos():
    s = parse_file(REVIEW)
    assert type_check(s).ok
    return s


def _variant(text_edit) -> object:
    return parse(text_edit(REVIEW.read_text(encoding="utf-8")))


# === parser and cadl check ========================================================

class TestSyntax:
    def test_period_is_read(self, sos):
        power = next(n for n in sos.contracts[0].norms if n.id == "postpone")
        assert power.effects.suspend == ["review"]
        assert power.effects.suspend_for_ms == 72 * H * 1000
        assert power.effects.invalid_for is None and power.effects.unknown_keys == []

    @pytest.mark.parametrize("value", ["72h", "4320min", "259200s", "259200000ms", "259200"])
    def test_forms_of_the_duration(self, value):
        s = _variant(lambda t: t.replace("for: 72h", f"for: {value}"))
        power = next(n for n in s.contracts[0].norms if n.id == "postpone")
        assert power.effects.suspend_for_ms == 72 * H * 1000
        assert type_check(s).ok

    @pytest.mark.parametrize("value", ["0s", "0", "-5", "1.5", "soon", "yes", "3 days"])
    def test_not_a_positive_duration(self, value):
        s = _variant(lambda t: t.replace("for: 72h", f"for: {value}"))
        res = type_check(s)
        assert not res.ok
        assert any("effects.for" in str(e) and "not a positive duration" in str(e)
                   and "(N-5)" in str(e) for e in res.errors), res.errors

    def test_period_without_suspend(self):
        s = _variant(lambda t: t.replace("effects: {resume: [review]}",
                                         "effects: {resume: [review], for: 1h}"))
        res = type_check(s)
        assert any("suspends no norm" in str(e) and "(N-5)" in str(e) for e in res.errors)

    def test_unknown_key_of_effects(self):
        """Before, an unknown key of effects: was ignored in silence."""
        s = _variant(lambda t: t.replace("effects: {resume: [review]}",
                                         "effects: {resume: [review], resum: [review]}"))
        res = type_check(s)
        assert any("has the key 'resum'" in str(e) and "(N-5)" in str(e) for e in res.errors)


# === norms-eval: the IW3IP case ===================================================

class TestReviewPostponed:
    def test_trace_file(self, sos):
        """The review is postponed at 2 h for 72 h: it is due again from
        74 h with 23 h left, and is violated at 97 h."""
        r = _eval(sos, REVIEW_TRACE.read_text(encoding="utf-8").splitlines())
        review = _review(r)
        assert review["state"] == "violated" and review["verdict"] == "violated"
        assert [(h["t"], h["state"]) for h in review["history"]] == [
            (1 * H, "active"), (2 * H, "suspended"), (74 * H, "active"), (400000, "violated")]
        assert _resumed_at(review) == [74 * H]
        assert f"passed at t={97 * H}" in review["reason"]
        assert r["violated"] == ["review"]

    def test_review_in_the_time_left_fulfils(self, sos):
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(90, DONE),
                              _obs(200)))
        assert _review(r)["state"] == "fulfilled" and r["ok"]

    def test_review_at_the_deadline_is_in_time(self, sos):
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(97, DONE)))
        assert _review(r)["state"] == "fulfilled"

    def test_review_at_the_end_of_the_period_counts(self, sos):
        """The observation that finds the end of the period judges the
        norm: content there counts."""
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(74, DONE)))
        assert _review(r)["state"] == "fulfilled"

    def test_review_during_the_period_does_not_count(self, sos):
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(50, DONE),
                              _obs(98)))
        assert _review(r)["state"] == "violated"

    def test_without_a_period_the_deadline_stops(self, sos):
        """The gap the period closes (P3): the same trace without `for:`
        never violates the review; the end of the instance discharges it."""
        s = _variant(lambda t: t.replace("            for: 72h\n", ""))
        r = _eval(s, REVIEW_TRACE.read_text(encoding="utf-8").splitlines())
        assert _review(r)["state"] == "discharged" and r["ok"]

    def test_end_within_the_period(self, sos):
        """The settlement of F.5 item 6 is unchanged: a suspended
        obligation whose deadline has not passed is discharged."""
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(50)))
        assert _review(r)["state"] == "discharged"

    def test_end_after_the_period(self, sos):
        """At the last observation the period ends first, then the
        settlement: the deadline passed at 97 h."""
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(98)))
        review = _review(r)
        assert review["state"] == "violated"
        assert _resumed_at(review) == [74 * H]

    def test_resume_cancels_the_period(self, sos):
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(10, RESUME),
                              _obs(34)))
        review = _review(r)
        assert review["state"] == "violated" and f"passed at t={33 * H}" in review["reason"]
        assert _resumed_at(review) == []

    def test_second_postpone_while_suspended_does_not_extend(self, sos):
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(50, POSTPONE),
                              _obs(98)))
        review = _review(r)
        assert _resumed_at(review) == [74 * H] and review["state"] == "violated"

    def test_postpone_again_after_the_period(self, sos):
        """A new suspension after the period has a period of its own; the
        active time before it (1 h + 6 h) is kept."""
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(80, POSTPONE),
                              _obs(168), _obs(170)))
        review = _review(r)
        assert _resumed_at(review) == [74 * H, 152 * H]
        assert review["state"] == "violated" and f"passed at t={169 * H}" in review["reason"]

    def test_same_observation_ends_the_period_and_suspends_again(self, sos):
        r = _eval(sos, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(74, POSTPONE),
                              _obs(200)))
        review = _review(r)
        assert [(h["t"], h["state"]) for h in review["history"]][2:5] == [
            (74 * H, "active"), (74 * H, "suspended"), (146 * H, "active")]
        assert review["state"] == "violated" and f"passed at t={169 * H}" in review["reason"]

    def test_period_ends_in_the_order_of_the_times(self):
        """Two norms suspended with different periods end each at its own
        time; the timeline has them in that order."""
        text = REVIEW.read_text(encoding="utf-8").replace(
            "        - id: postpone\n",
            "        - id: notify\n          kind: obligation\n          bearer: Board\n"
            "          trigger: \"Operator -> Board : audit_record\"\n"
            "          content: \"Board -> Operator : notice\"\n          deadline: 48h\n"
            "        - id: hold_notice\n          kind: power\n          bearer: Board\n"
            "          content: \"Board -> Operator : postpone\"\n"
            "          effects: {suspend: [notify], for: 10h}\n"
            "        - id: postpone\n")
        s = parse(text)
        assert type_check(s).ok
        r = _eval(s, _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(100)))
        ends = [e["t"] for e in r["timeline"] if "period of the suspension" in e["text"]]
        assert ends == [12 * H, 74 * H]


# === regimes and amendments =========================================================

REGIMES = textwrap.dedent("""
      transitions:
        - { from: NORMAL, to: STORM, condition: "wind >= 20" }
        - { from: STORM, to: NORMAL, condition: "wind < 20" }

      regimes:
        STORM:
          contracts: { suspended: [REVIEW] }
    """)


def test_period_runs_on_the_clock_of_the_contract():
    """The contract is out of force from 10 h to 30 h: the period stops too
    (it runs on the clock of the deadlines, F.5), so the review is due
    again at 94 h and violated at 117 h."""
    text = REVIEW.read_text(encoding="utf-8").rstrip("\n") + "\n" + textwrap.indent(REGIMES, "  ")
    s = parse(text)
    assert type_check(s).ok
    lines = _lines(_obs(0, regime="NORMAL"), _obs(1, AUDIT), _obs(2, POSTPONE),
                   _obs(10, regime="STORM"), _obs(30, regime="NORMAL"), _obs(100), _obs(120))
    trace = parse_trace_regimes(lines, bindings=regime_bindings(s))
    r = json.loads(json.dumps(evaluate(s, trace)))
    review = _review(r)
    assert _resumed_at(review) == [94 * H]
    assert review["state"] == "violated" and f"passed at t={117 * H}" in review["reason"]


def test_amendment_keeps_the_running_period(sos):
    """carry_over: the instance keeps its resumption time; a new for: of
    the power applies only to later suspensions."""
    v2 = _variant(lambda t: t.replace("for: 72h", "for: 1h"))
    lines = _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(20, amend="v2"),
                   _obs(98))
    r = _eval(sos, lines, versions={"v2": v2})
    review = _review(r)
    assert _resumed_at(review) == [74 * H] and review["state"] == "violated"


def test_amendment_after_the_period_sees_the_resumed_norm(sos):
    """The period ends before an amendment at the same observation: under
    a version with a deadline of 10 h the active time (1 h + 26 h) is
    already late, and the amendment violates the review."""
    v2 = _variant(lambda t: t.replace("deadline: 24h", "deadline: 10h"))
    lines = _lines(_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE), _obs(100, amend="v2"))
    r = _eval(sos, lines, versions={"v2": v2})
    review = _review(r)
    assert review["state"] == "violated" and "amendment" in review["reason"]


# === the Python monitor and norms-check =============================================

def test_python_monitor_next_deadline(sos, tmp_path):
    """next_deadline() of a suspended review with a period: the end of
    the period plus the time left (74 h + 23 h)."""
    import importlib.util
    from cadl.codegen.norms_monitor_gen import generate_norms_monitor_module
    path = tmp_path / "norms_monitor_review.py"
    path.write_text(generate_norms_monitor_module(sos), encoding="utf-8")
    import sys
    spec = importlib.util.spec_from_file_location("norms_monitor_review", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["norms_monitor_review"] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        del sys.modules["norms_monitor_review"]
    m = mod.NormsMonitor("REVIEW")
    for rec in (_obs(0), _obs(1, AUDIT), _obs(2, POSTPONE)):
        m.observe(rec)
    assert m.next_deadline() == 97 * H
    assert m.next_check() > 97 * H
    changes = m.observe(_obs(80))
    assert [(c["id"], c["previous_state"], c["state"]) for c in changes
            if c["kind"] == "norm"] == [("review", "suspended", "active")]
    assert m.next_deadline() == 97 * H
    m.observe(_obs(98))
    assert m.verdicts()["norms"]["review"]["verdict"] == "violated"


def _choice(tr, *names) -> int:
    """The environment choice of norms-check with exactly these messages."""
    want = tuple(sorted(i for i, a in enumerate(tr.atoms) if a.name in names))
    assert len(want) == len(names)
    return next(c.index for c in tr.choices if tuple(sorted(c.messages)) == want)


@pytest.fixture(scope="module")
def model():
    from cadl.norms_check import PrismModel
    m = build_model(parse_file(REVIEW), "REVIEW")
    return m, PrismModel(m.prism_text(), {"early_end": True})


class TestNormsCheck:
    """norms-check translates a period: a counter of the steps left per
    suspended norm (F.12). The step is a divisor of the periods too."""

    def test_step_and_counter(self, model):
        m, _pm = model
        assert m.tr.step_ms == 24 * H * 1000          # gcd of 24h and 72h
        assert "sp_" in m.prism_text() and m.has("sp_0_review")
        assert m.H >= 2 + 1 + 2 + 3                   # the period is in the horizon

    def _path(self, m, *steps):
        tr = m.tr
        out = [(_choice(tr, *names), False) for names in steps]
        out[-1] = (out[-1][0], True)
        return out

    def test_violated_after_the_period(self, model):
        """Day 0 audit, day 1 postpone (72 h), resumed on day 4 with no
        time left of its 24 h... it has none left after day 1, so the
        first observation after day 4 violates it."""
        from cadl.norms_check import compare_path, evaluate_path, run_path
        m, pm = model
        p = self._path(m, ["audit_record"], ["postpone"], [], [], [], [])
        assert compare_path(m, pm, p) == []
        states = [s["st_0_review"] for s in run_path(pm, p)]
        assert states == [1, 2, 2, 2, 1, 4]           # active, suspended x3, active, violated
        review = next(n for n in evaluate_path(m.tr, p)["norms"] if n["id"] == "review")
        assert review["state"] == "violated"

    def test_review_when_the_period_ends_counts(self, model):
        from cadl.norms_check import compare_path, run_path
        m, pm = model
        p = self._path(m, ["audit_record"], ["postpone"], [], [], ["review"])
        assert compare_path(m, pm, p) == []
        assert run_path(pm, p)[-1]["st_0_review"] == 3      # fulfilled

    def test_resume_cancels_the_period(self, model):
        from cadl.norms_check import compare_path, run_path
        m, pm = model
        p = self._path(m, ["audit_record"], ["postpone"], ["resume"], [])
        assert compare_path(m, pm, p) == []
        s = run_path(pm, p)
        assert s[2]["sp_0_review"] == 0 and s[-1]["st_0_review"] == 4

    def test_violable_after_a_postponement(self, model):
        """Without the period the review could not be violated once
        postponed; the model now finds every verdict."""
        from cadl.norms_check import check
        m, _pm = model
        rows = {r["id"]: r for r in check(m)["norms"]}
        assert rows["review"]["violable"] and rows["review"]["fulfillable"]


def test_norms_check_with_versions():
    """Version 2 shortens the period of `hold` and the deadline of
    `review` and discharges `report`; the model of amendments keeps a
    running period (carry_over), as norms-eval does."""
    import yaml

    from cadl.norms_check import PrismModel, compare_path, evaluate_path, random_paths
    from tests import versions_targets_support as V
    base = yaml.safe_load((DATA / "norms_check_suspend_for.cadl").read_text(encoding="utf-8"))
    new = yaml.safe_load((DATA / "norms_check_suspend_for.cadl").read_text(encoding="utf-8"))
    for n in new["sos"]["contracts"][0]["norms"]:
        if n["id"] == "hold":
            n["effects"]["for"] = "1s"
        elif n["id"] == "review":
            n["deadline"] = "2s"
        elif n["id"] == "report":
            n["on_amendment"] = "discharge"
    v1, v2 = (parse(V._text(base, 1, None)),
              parse(V._text(new, 2, {"contract": "C", "rule": "switch"})))
    assert type_check(v1).ok and type_check(v2).ok
    m = build_model(v1, "C", versions=[("v2.cadl", v2)])
    pm = PrismModel(m.prism_text(), {"early_end": True})
    paths = (random_paths(m.tr, 60, seed=21, p_amend=0.25, p_message=0.3)
             + random_paths(m.tr, 60, seed=22, p_amend=0.15, p_message=0.15, p_end=0.05))
    ended = 0
    for p in paths:
        assert compare_path(m, pm, p) == [], p
        ended += "period of the suspension ended" in json.dumps(evaluate_path(m.tr, p))
    assert ended >= 10


# === the monitors of the OPA and Solidity targets with versions =====================

def _version_run() -> list:
    """Two versions of tests/data/norms_monitor_suspend_for.cadl: version 2
    shortens the period of `hold` and the deadline of `review`, and
    discharges `report` on amendment."""
    import copy

    import yaml

    from tests import versions_targets_support as V
    from tests.test_norms_monitor import SUSPEND_FOR
    base = yaml.safe_load(SUSPEND_FOR.read_text(encoding="utf-8"))
    new = copy.deepcopy(base)
    for n in new["sos"]["contracts"][0]["norms"]:
        if n["id"] == "hold":
            n["effects"]["for"] = "1s"
        elif n["id"] == "review":
            n["deadline"] = "3s"
        elif n["id"] == "report":
            n["on_amendment"] = "discharge"
    texts = [V._text(base, 1, None), V._text(new, 2, {"contract": "C", "rule": "switch"})]
    soses = [parse(t) for t in texts]
    assert all(type_check(s).ok for s in soses)
    return soses


def _version_traces(count: int, seed: int, sol: bool = False) -> list:
    import random

    from tests import norms_targets_support as S
    from tests import versions_targets_support as V
    from tests.test_norms_monitor import _SUSPEND_FOR, _random_trace
    rng = random.Random(seed)
    out = []
    while len(out) < count:
        lines = [l for l in _random_trace(rng, _SUSPEND_FOR) if l.strip()][:S.MAX_STEPS]
        lines = V.with_versions(rng, lines, 2)
        if not sol or (S.scalar_values(lines) and S.six_decimals(lines)):
            out.append(lines)
    return out


def _periods_seen(refs: list) -> bool:
    """Enough of the traces are amended to version 2."""
    return sum(1 for c in refs if c.get("effects")) >= len(refs) // 5


def test_rego_with_versions(tmp_path):
    from cadl.codegen.opa.norms_monitor_rego import (
        generate_norms_monitor_rego_versions, monitor_package,
    )
    from tests import norms_targets_support as S
    if S.opa_binary() is None:
        pytest.skip("the opa binary is not on PATH")
    soses = _version_run()
    c = soses[0].contracts[0]
    text = generate_norms_monitor_rego_versions(soses[0], c, soses[1:])
    traces = _version_traces(80, 20261209)
    refs = [S.reference_versions(soses, t) for t in traces]
    got = S.run_opa(text, monitor_package(c.id), traces, refs, tmp_path)
    bad = S.compare_versions(refs, got)
    assert bad == [], (traces[bad[0][0]], bad[0])
    assert _periods_seen(refs)


def test_solidity_with_versions(tmp_path):
    import os

    from cadl.codegen.solidity.norms_monitor_sol import (
        generate_norms_monitor_sol_versions, monitor_name,
    )
    from tests import norms_targets_support as S
    from tests import versions_targets_support as V
    if os.environ.get("CADL_REQUIRE_EVM") != "1" and (
            S.solc_binary() is None or S.evm_python() is None):
        pytest.skip("no solc, or no EVM (CADL_EVM_PYTHON: a Python with eth-tester[py-evm])")
    soses = _version_run()
    c = soses[0].contracts[0]
    traces = _version_traces(int(os.environ.get("CADL_NORMS_TARGET_TRACES", 6)), 20261210,
                             sol=True)
    compiled = S.compile_solidity(generate_norms_monitor_sol_versions(soses[0], c, soses[1:]),
                                  monitor_name(c.id), tmp_path)
    refs = [S.reference_versions(soses, t) for t in traces]
    runs = [V.sol_run_versions(t, r.get("quantities", [])) for t, r in zip(traces, refs)]
    raw = S.run_evm(compiled, f"Monitor.sol:{monitor_name(c.id)}", runs, tmp_path, ctor_args=2,
                    ids=True)
    bad = S.compare_versions(refs, V.sol_results_versions(raw, runs))
    assert bad == [], (traces[bad[0][0]], bad[0])


def test_shared_model_refuses_a_period(sos):
    """The shared model (--shared-model) does not encode effects.for: it
    refuses the contract with the reason; the per-instance monitor has it."""
    from cadl.codegen.norms_ir import NormsTargetUnsupported
    from cadl.codegen.solidity.norms_monitor_shared import generate_shared
    with pytest.raises(NormsTargetUnsupported, match=r"effects\.for of postpone"):
        generate_shared(sos, sos.contracts[0])


def test_shared_model_with_versions_refuses_a_period():
    """With versions, the shared model refuses the contract when a power of
    any version has a period, here only version 2."""
    import yaml

    from cadl.codegen.norms_ir import NormsTargetUnsupported
    from cadl.codegen.solidity.norms_monitor_shared_versions import generate_shared_versions
    from tests import versions_targets_support as V
    base = yaml.safe_load((DATA / "norms_check_suspend_for.cadl").read_text(encoding="utf-8"))
    for n in base["sos"]["contracts"][0]["norms"]:
        n.get("effects", {}).pop("for", None)
    new = yaml.safe_load((DATA / "norms_check_suspend_for.cadl").read_text(encoding="utf-8"))
    new["sos"]["contracts"][0]["norms"] = [
        n for n in new["sos"]["contracts"][0]["norms"] if n["id"] not in ("hold", "bounce")]
    v1, v2 = (parse(V._text(base, 1, None)),
              parse(V._text(new, 2, {"contract": "C", "rule": "switch"})))
    with pytest.raises(NormsTargetUnsupported, match=r"effects\.for of freeze\)"):
        generate_shared_versions(v1, v1.contracts[0], [v2])


def test_shared_base_has_no_period_code():
    """A contract without a period: the per-instance monitor leaves the end
    of a period out of its state hash, so the commitments of both forms
    stay those of cadl 0.3.54."""
    from cadl.codegen.solidity.norms_monitor_shared import shared_base
    from cadl.codegen.solidity import norms_monitor_sol as M
    base = shared_base(M._base(None))
    assert "hasRu" not in base and "HAS_PERIODS = false" in base
