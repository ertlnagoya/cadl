"""Norms monitors of the OPA and Solidity targets for a contract that a later
version of the run adds (Appendix K, K.11). Before, `cadl codegen -t
opa|solidity FILE --version LATER` wrote monitors only for the contracts of
FILE. The monitor of an added contract follows the versions from the one
that adds it: the plain monitor of that version when it is the last, else
the monitor with versions of the rest of the run. The generators
themselves are compared with norms-eval in tests/test_version_targets.py.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cadl.codegen import generate, norms_monitors
from cadl.codegen.opa.norms_monitor_rego import (
    generate_norms_monitor_rego, generate_norms_monitor_rego_versions,
)
from cadl.codegen.solidity.norms_monitor_sol import (
    generate_norms_monitor_sol, generate_norms_monitor_sol_versions, monitor_name,
)
from cadl.parser import parse

from tests import norms_targets_support as S

EXAMPLES = Path(__file__).parent.parent / "examples"

_ADDED = '''    - id: PICKUP_NOTICE
      parties: [TOWN_STEWARD, "ROBOT[*]"]
      norms:
        - id: notify
          kind: obligation
          bearer: "ROBOT[i]"
          counterparty: TOWN_STEWARD
          trigger: "ROBOT[i].status == PickedUp"
          content: "ROBOT[i] -> TOWN_STEWARD : picked_up"
          deadline: 30s

  amendment:'''


def _run(n: int) -> list:
    """Versions 1..n of amendment_norms; version 2 adds PICKUP_NOTICE and
    version 3 (a copy of 2) shortens its deadline."""
    v1 = (EXAMPLES / "amendment_norms_v1.cadl").read_text(encoding="utf-8")
    v2 = (EXAMPLES / "amendment_norms_v2.cadl").read_text(encoding="utf-8")
    v2 = v2.replace("\n  amendment:", "\n" + _ADDED, 1)
    v3 = (v2.replace('version: "2"', 'version: "3"').replace('previous: "1"', 'previous: "2"')
          .replace("effective: { period: 2 }", "effective: { period: 3 }")
          .replace("deadline: 30s", "deadline: 20s"))
    return [parse(t) for t in (v1, v2, v3)[:n]]


def _contract(sos, cid):
    return next(c for c in sos.contracts if c.id == cid)


@pytest.mark.parametrize("target", ["opa", "solidity"])
def test_added_in_the_last_version(target):
    v1, v2 = _run(2)
    got = {m["contract"]: m for m in norms_monitors(v1, target, [v2])}
    assert set(got) == {"DELIVERY_SLA", "PICKUP_NOTICE"}
    m = got["PICKUP_NOTICE"]
    assert m["reasons"] == [] and m["text"] is not None
    plain = generate_norms_monitor_rego if target == "opa" else generate_norms_monitor_sol
    assert m["text"] == plain(v2, _contract(v2, "PICKUP_NOTICE"))


@pytest.mark.parametrize("target", ["opa", "solidity"])
def test_added_in_a_middle_version(target):
    v1, v2, v3 = _run(3)
    got = {m["contract"]: m for m in norms_monitors(v1, target, [v2, v3])}
    m = got["PICKUP_NOTICE"]
    assert m["text"] is not None, m["reasons"]
    versioned = (generate_norms_monitor_rego_versions if target == "opa"
                 else generate_norms_monitor_sol_versions)
    assert m["text"] == versioned(v2, _contract(v2, "PICKUP_NOTICE"), [v3])


def test_removed_again_is_left_out():
    v1, v2, v3 = _run(3)
    v3.contracts = [c for c in v3.contracts if c.id != "PICKUP_NOTICE"]
    got = {m["contract"] for m in norms_monitors(v1, "opa", [v2, v3])}
    assert got == {"DELIVERY_SLA"}


def test_files_are_written(tmp_path):
    v1, v2 = _run(2)
    generate(v1, tmp_path / "sol", target="solidity", versions=[v2])
    assert (tmp_path / "sol" / f"{monitor_name('PICKUP_NOTICE')}.sol").exists()
    generate(v1, tmp_path / "opa", target="opa", versions=[v2])
    assert (tmp_path / "opa" / "norms_monitor_pickup_notice.rego").exists()


@pytest.mark.skipif(S.solc_binary() is None, reason="solc is not installed")
def test_added_monitor_compiles(tmp_path):
    v1, v2, v3 = _run(3)
    m = {m["contract"]: m for m in norms_monitors(v1, "solidity", [v2, v3])}["PICKUP_NOTICE"]
    compiled = S.compile_solidity(m["text"], monitor_name("PICKUP_NOTICE"), tmp_path)
    assert f"Monitor.sol:{monitor_name('PICKUP_NOTICE')}" in compiled


@pytest.mark.skipif(S.opa_binary() is None, reason="the opa binary is not on PATH")
def test_added_rego_checks(tmp_path):
    v1, v2 = _run(2)
    generate(v1, tmp_path, target="opa", versions=[v2])
    proc = subprocess.run([S.opa_binary(), "check", str(tmp_path)], capture_output=True,
                          text=True)
    assert proc.returncode == 0, proc.stderr
