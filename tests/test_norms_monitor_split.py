"""Splitting the Solidity norms monitor of a contract into parts
(cadl 0.3.55, `cadl.codegen.norms_split`; `cadl codegen -t solidity
--split-norms`)."""

from __future__ import annotations

import random

import pytest

from cadl.codegen import norms_monitors
from cadl.codegen.norms_split import norm_groups, norm_links, part_of, sos_with
from cadl.norms_eval import _Engine, declared_actors, parse_trace
from cadl.parser import parse, parse_file

from tests.test_norms_monitor import _ROBOT, _random_trace, EXAMPLE

_HEAD = ("sos:\n  name: Q\n  extensions:\n    - sos-dsl: 0.1\n    - norms: 0.1\n"
         "  actors:\n    - {id: A, role: a}\n    - {id: B, role: b}\n"
         "  contracts:\n    - id: C\n      parties: [A, B]\n")

LINKED = _HEAD + """      assume:
        - "B.up == true"
      guarantee:
        - "A.x >= 0"
      counts_as:
        - {when: "B -> A : revoke", creates: revoked}
        - {when: "B -> A : ping", creates: pinged}
        - {when: "B -> A : noise", creates: unused}
      norms:
        - {id: free, kind: prohibition, bearer: A, content: "A.x > 9"}
        - {id: may, kind: permission, bearer: A, content: "A.x > 5"}
        - {id: cut, kind: power, bearer: B, content: revoked,
           effects: {suspend: [may], activate: [never]}}
        - {id: never, kind: prohibition, bearer: A, content: "A.x > 5"}
        - {id: ack, kind: obligation, bearer: A, trigger: "B -> A : req",
           content: "A -> B : ok", deadline: 5s, on_violation: {reparation: sorry}}
        - {id: sorry, kind: obligation, bearer: A, content: "A -> B : sorry"}
        - {id: p1, kind: power, bearer: A, content: "A -> B : order"}
        - {id: p2, kind: power, bearer: B, content: "A -> B : order"}
        - {id: w1, kind: obligation, bearer: A, trigger: pinged, content: "A -> B : pong",
           deadline: 3s}
        - {id: w2, kind: prohibition, bearer: A, trigger: pinged, content: "A.x > 7"}
"""


def test_groups_follow_effects_reparation_acts_and_facts():
    sos = parse(LINKED)
    c = sos.contracts[0]
    assert norm_groups([c]) == [["free"], ["may", "cut", "never"], ["ack", "sorry"],
                                ["p1", "p2"], ["w1", "w2"]]
    assert ("cut", "may") in norm_links([c]) and ("ack", "sorry") in norm_links([c])


def test_a_part_takes_the_rules_it_reads_every_assumption_and_the_guarantees_once():
    c = parse(LINKED).contracts[0]
    first = part_of(c, ["free"], True)
    assert [r.creates for r in first.counts_as] == ["unused"]     # read by no norm
    assert len(first.assume) == 1 and len(first.guarantee) == 1
    consent = part_of(c, ["may", "cut", "never"], False)
    assert [n.id for n in consent.norms] == ["may", "cut", "never"]
    assert [r.creates for r in consent.counts_as] == ["revoked"]
    assert len(consent.assume) == 1 and consent.guarantee == []
    assert [r.creates for r in part_of(c, ["w1", "w2"], False).counts_as] == ["pinged"]
    assert c.norms[0].id == "free" and len(c.counts_as) == 3       # the original is unchanged


def test_groups_across_versions():
    """A link in any version joins the norms (they keep their ids)."""
    v1 = parse(_HEAD + "      norms:\n"
               "        - {id: a, kind: prohibition, bearer: A, content: \"A.x > 1\"}\n"
               "        - {id: b, kind: prohibition, bearer: A, content: \"A.x > 2\"}\n").contracts[0]
    v2 = parse(_HEAD + "      norms:\n"
               "        - {id: a, kind: obligation, bearer: A, content: \"A -> B : m\",\n"
               "           on_violation: {reparation: b}}\n"
               "        - {id: b, kind: obligation, bearer: A, content: \"A -> B : n\"}\n"
               "        - {id: c, kind: prohibition, bearer: A, content: \"A.x > 3\"}\n"
               ).contracts[0]
    assert norm_groups([v1]) == [["a"], ["b"]]
    assert norm_groups([v1, v2]) == [["a", "b"], ["c"]]


def _histories(sos, lines: list, ids: list) -> dict:
    trace = parse_trace(lines)
    eng = _Engine(sos.contracts[0], trace, None, declared_actors(sos))
    eng.run()
    out = {}
    for x in eng.norms:
        if x.d.id in ids:
            out[x.d.id] = ([(h["t"], h["state"]) for h in x.history], x.state, x.verdict)
    return out


@pytest.mark.parametrize("path,vocab", [(EXAMPLE, _ROBOT)])
def test_every_part_decides_its_norms_as_the_whole_contract(path, vocab):
    """`cadl norms-eval` on each part gives every norm of the part the same
    states, at the same times, and the same verdict as on the contract."""
    sos = parse_file(path)
    c = sos.contracts[0]
    groups = norm_groups([c])
    assert len(groups) > 1
    rng = random.Random(20261207)
    ids = [n.id for n in c.norms]
    for _ in range(150):
        lines = _random_trace(rng, vocab)
        try:
            whole = _histories(sos, lines, ids)
        except Exception:
            continue
        for k, g in enumerate(groups):
            part = part_of(c, g, k == 0)
            assert _histories(sos_with(sos, part), lines, g) == {i: whole[i] for i in g}


def _many(n: int):
    norms = "".join(
        f"        - {{id: o{i}, kind: obligation, bearer: A, trigger: \"B -> A : req{i}\", "
        f"content: \"A.x{i} >= {i} AND A.y{i} == true\", deadline: 5s}}\n"
        for i in range(n))
    return parse(_HEAD + "      norms:\n" + norms)


def test_auto_splits_a_monitor_above_a_limit_into_few_parts():
    sos = _many(40)
    [refused] = norms_monitors(sos, "solidity", split="off", shared=False)
    assert refused["text"] is None and "too large" in refused["reasons"][0]
    parts = norms_monitors(sos, "solidity", shared=False)
    assert 2 <= len(parts) < 40
    assert [m["part"] for m in parts] == list(range(1, len(parts) + 1))
    assert all(m["parts"] == len(parts) and m["text"] is not None for m in parts)
    assert [i for m in parts for i in m["norms"]] == [f"o{i}" for i in range(40)]
    assert [m["file"] for m in parts] == [f"CPart{k}NormsMonitor.sol"
                                          for k in range(1, len(parts) + 1)]
    for m in parts:
        assert f"contract CPart{m['part']}NormsMonitor is" in m["text"]


def test_a_contract_that_fits_is_not_split_unless_asked():
    sos = parse(LINKED)
    [m] = norms_monitors(sos, "solidity")
    assert "part" not in m and m["text"] is not None
    parts = norms_monitors(sos, "solidity", split="groups")
    assert [m["norms"] for m in parts] == norm_groups([sos.contracts[0]])
    assert norms_monitors(sos, "opa", split="groups")[0]["file"].endswith(".rego")
    with pytest.raises(ValueError):
        norms_monitors(sos, "solidity", split="some")


def test_one_group_too_large_keeps_the_refusal():
    """Norms that all refer to each other cannot be split."""
    effects = ", ".join(f"o{i}" for i in range(1, 40))
    sos = _many(40)
    text = (_HEAD + "      norms:\n"
            f"        - {{id: boss, kind: power, bearer: B, content: \"B -> A : go\", "
            f"effects: {{discharge: [{effects}]}}}}\n"
            + "".join(
                f"        - {{id: o{i}, kind: obligation, bearer: A, trigger: \"B -> A : req{i}\", "
                f"content: \"A.x{i} >= {i} AND A.y{i} == true\", deadline: 5s}}\n"
                for i in range(1, 40)))
    sos = parse(text)
    [m] = norms_monitors(sos, "solidity", shared=False)
    assert m["text"] is None and "part" not in m and "too large" in m["reasons"][0]
