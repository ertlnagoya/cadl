"""The per-contract Solidity contracts (`<Contract>.sol`), the regime
controller and the orchestrator compile with solc for every example.

They used to read actor attributes as `actors_<x>.<attr>` and call the
functions of the file (`len(queue)`), neither of which they declare, and an
SoS named like one of its contracts made the orchestrator overwrite that
contract's file and create itself with `new` (a circular reference).
The norms monitors are compiled by tests/test_norms_monitor_targets.py.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cadl.codegen.solidity.solidity_gen import generate_solidity, orchestrator_name
from cadl.parser import parse

from .norms_targets_support import solc_binary

EXAMPLES = Path(__file__).parent.parent / "examples"


def _generate(source: str, out: Path) -> list[Path]:
    sos = parse(source)
    generate_solidity(sos, out)
    return sorted(p for p in out.glob("*.sol") if not p.name.endswith("NormsMonitor.sol"))


def test_orchestrator_name_differs_from_contracts(tmp_path):
    src = (EXAMPLES / "agents_change_control.cadl").read_text(encoding="utf-8")
    sos = parse(src)
    assert sos.name == "ChangeControl"
    assert any(c.id == "CHANGE_CONTROL" for c in sos.contracts)
    assert orchestrator_name(sos) == "ChangeControlOrchestrator"
    files = {p.name for p in _generate(src, tmp_path)}
    assert {"ChangeControl.sol", "ChangeControlOrchestrator.sol"} <= files
    contract = (tmp_path / "ChangeControl.sol").read_text(encoding="utf-8")
    assert "contract ChangeControl {" in contract
    assert "new ChangeControl()" not in contract


def test_actor_attribute_is_an_observed_value(tmp_path):
    src = (EXAMPLES / "a_sos_robot_delivery.cadl").read_text(encoding="utf-8")
    _generate(src, tmp_path)
    code = (tmp_path / "DeliverySla.sol").read_text(encoding="utf-8")
    assert "actors_" not in code
    assert 'stateBool["DISPATCHER.is_operational"]' in code
    assert 'stateUint["ROBOT[i].battery"]' in code


@pytest.mark.skipif(solc_binary() is None, reason="solc is not installed")
@pytest.mark.parametrize("example", sorted(p.name for p in EXAMPLES.glob("*.cadl")))
def test_skeletons_compile(example, tmp_path):
    files = _generate((EXAMPLES / example).read_text(encoding="utf-8"), tmp_path)
    assert files
    proc = subprocess.run([solc_binary(), "--bin", *[p.name for p in files]],
                          cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-3000:]
