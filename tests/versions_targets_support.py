"""Random versions of a run (Appendix K, K.11) and traces that name them,
for the differential tests of the norms monitors of the OPA and Solidity
targets with versions (tests/test_version_targets.py). Not a test module.

A run is made from norms_robot_delivery.cadl: version 1 (sometimes
mutated), version 2 and sometimes version 3, each the one before with
random mutations of its norms (tests/norms_amend_diff.py) and random
`on_amendment:` policies, and an amendment: block with a random
transitional rule for the contract (keep, switch, or switch with
in_states). A trace is a random trace of the example
(tests/test_norms_monitor.py) whose observations name the version in force
from random observations on."""

from __future__ import annotations

import copy
import json
import random
from pathlib import Path
from typing import Any

import yaml

from cadl.parser import parse
from cadl.type_checker import type_check

from tests.norms_amend_diff import _contract, _mutate_new, _policies

EXAMPLE = Path(__file__).parent.parent / "examples" / "norms_robot_delivery.cadl"
STATES = ["Proposed", "Assigned", "Delivering"]


def _rule(rng: random.Random) -> dict:
    x = rng.random()
    if x < .3:
        return {"contract": "DELIVERY_SLA", "rule": "keep"}
    if x < .55:
        return {"contract": "DELIVERY_SLA", "rule": "switch"}
    states = sorted(rng.sample(STATES, rng.choice([1, 1, 2])), key=STATES.index)
    return {"contract": "DELIVERY_SLA", "rule": "switch", "in_states": states}


def _regimes(sos: dict, suspends) -> None:
    """Two regimes, NORMAL and STORM; `suspends` names the one that does not
    have DELIVERY_SLA in force (None: both have it)."""
    sos["transitions"] = [{"from": "NORMAL", "to": "STORM", "condition": "wind >= 20"},
                          {"from": "STORM", "to": "NORMAL", "condition": "wind < 20"}]
    sos["regimes"] = ({suspends: {"contracts": {"suspended": ["DELIVERY_SLA"]}}}
                      if suspends else {"NORMAL": {}})


def _text(doc: dict, version: int, rule: dict | None, suspends: Any = False) -> str:
    doc = copy.deepcopy(doc)
    sos = doc["sos"]
    if suspends is not False:
        _regimes(sos, suspends)
    sos["version"] = str(version)
    exts = sos.setdefault("extensions", [])
    if {"amendment": 0.1} not in exts:
        exts.append({"amendment": 0.1})
    block: dict = {}
    if version > 1:
        block["previous"] = str(version - 1)
        block["effective"] = {"period": version}
        block["transitional"] = {"default": "switch", "contracts": [rule]}
    else:
        block["transitional"] = {"default": "switch"}
    sos["amendment"] = block
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def _valid(text: str):
    try:
        sos = parse(text)
    except Exception:
        return None
    return sos if type_check(sos).ok else None


# assume: and guarantee: items that a version may have instead of those of
# the example (make_run with items=True)
ITEMS = ["throughout(300s, DISPATCHER.is_operational == true)",
         "within(300s, ROBOT[i].status == Delivered)",
         "within(2s, ROBOT[i].status == Delivered)",
         "throughout(3s, DISPATCHER.is_operational == true)",
         "ROBOT[i].battery > 10", "DISPATCHER.is_operational == true"]


def _mutate_items(rng: random.Random, c: dict) -> None:
    for key in ("assume", "guarantee"):
        if rng.random() < .6:
            c[key] = [rng.choice(ITEMS) for _ in range(rng.choice([0, 1, 2, 2, 3]))]
            if not c[key]:
                del c[key]


def make_run(rng: random.Random, tries: int = 200, check=None, items: bool = False,
             regimes: bool = False, mixed: bool = False) -> tuple:
    """(the versions as parsed files, their texts, the rules): two or
    three versions; `check(soses)` may refuse a run (for a target);
    `items`: the versions also change their assume: and guarantee: items;
    `regimes`: every version has the regimes NORMAL and STORM, with a random
    one of them (or none) that does not have the contract in force;
    `mixed` (with `regimes`): a version may also have no regimes: (a run that
    uses it and one with regimes is refused, K.11)."""
    base = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    for _ in range(tries):
        log: list = []
        docs = [copy.deepcopy(base)]
        for _ in range(rng.choice([0, 0, 1])):
            _mutate_new(rng, _contract(docs[0]), log)
        if items:
            _mutate_items(rng, _contract(docs[0]))
        for _ in range(rng.choice([1, 1, 2])):
            new = copy.deepcopy(docs[-1])
            for _ in range(rng.randint(1, 3)):
                _mutate_new(rng, _contract(new), log)
            if items:
                _mutate_items(rng, _contract(new))
            _policies(rng, docs[-1], new, log)
            docs.append(new)
        rules = [None] + [_rule(rng) for _ in docs[1:]]
        susp = [rng.choice(["STORM", "STORM", None, "NORMAL"] + ([False] if mixed else []))
                if regimes else False for _ in docs]
        if mixed and susp[0] is not False and rng.random() < 0.5:
            susp[rng.randrange(len(susp))] = False
        texts = [_text(d, v + 1, r, x) for v, (d, r, x) in enumerate(zip(docs, rules, susp))]
        soses = [_valid(t) for t in texts]
        if any(s is None for s in soses):
            continue
        if check is not None and not check(soses):
            continue
        return soses, texts, rules
    raise AssertionError("no valid run")


def with_versions(rng: random.Random, lines: list, count: int) -> list:
    """The trace with the key `version` from random observations on."""
    recs = [json.loads(line) for line in lines if line.strip()]
    marks = sorted(rng.sample(range(len(recs) + 2), min(count - 1, len(recs) + 2)))
    v = 0
    out = []
    for k, rec in enumerate(recs):
        while v < count - 1 and v < len(marks) and marks[v] <= k:
            v += 1
        if v > 0 or rng.random() < 0.3:
            rec["version"] = str(v + 1)
        out.append(json.dumps(rec))
    return out


# --- the Solidity monitor with versions ------------------------------------------------

from cadl.norms_replay import (  # noqa: E402,F401  (moved to cadl norms-replay)
    _change, _sol_snapshot_versions as _sol_snapshot, compare_never, python_monitor,
    reference_monitor, sol_results_versions, sol_run_versions,
)


def with_regimes(rng: random.Random, lines: list) -> list:
    """The trace with the key `regime` (NORMAL or STORM) at random observations."""
    out = []
    for line in lines:
        rec = json.loads(line)
        if rng.random() < 0.35:
            rec["regime"] = rng.choice(["NORMAL", "STORM"])
        out.append(json.dumps(rec))
    return out


def with_states(rng: random.Random, lines: list, p: float = 0.3) -> list:
    """The trace with the key `state` (a state of the lifecycle of the
    example) at more observations, so that the lifecycle state changes also
    while the contract is not in force."""
    from tests.test_norms_monitor import _ROBOT
    out = []
    for line in lines:
        rec = json.loads(line)
        if "state" not in rec and rng.random() < p:
            rec["state"] = rng.choice(_ROBOT["states"])
        out.append(json.dumps(rec))
    return out
