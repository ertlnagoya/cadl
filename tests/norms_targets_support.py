"""Differential testing of the norms monitors of the OPA and Solidity
targets against the engine of `cadl norms-eval` (tests/test_norms_monitor_targets.py).

The references, the OPA driver and the EVM conversion are those of
`cadl norms-replay` (cadl/norms_replay.py).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from cadl.norms_replay import (  # noqa: F401  (the names the tests use)
    MAX_STEPS, STATES, STATUS, VERDICTS, ReplayError, _after_periods, _item_mark, _merge,
    _next_deadline,
    _POWER_RE, _round, _vchanges, _vmarks, compare, compile_solidity, evm_python, finishes,
    fixed, opa_binary, opa_driver, opa_step, records, reference, reference_regimes,
    reference_versions, run_evm, run_opa, scalar_values, six_decimals, sol_results, sol_run,
    sol_run_regimes, sol_snapshot, sol_value, solc_binary,
)
from cadl.norms_eval import NormsEvalError, TraceError, declared_actors, select_contract  # noqa: F401

_merge_v = _merge


def compare_versions(refs: list, got: list) -> list:
    """`compare` for runs with versions."""
    return compare(refs, got)


def deployment(tmp: Path) -> dict:
    """{"gas", "initcode"} of the creation of the monitor of the last
    `run_evm` in `tmp`."""
    return json.loads((tmp / "out.json.deploy.json").read_text(encoding="utf-8"))


_CHAIN_SCRIPT = r"""
import json, sys
from eth_abi import encode
from eth_utils import keccak
job = json.load(open(sys.argv[1]))
fns = {x["name"]: x for x in job["abi"] if x.get("type") == "function"}
def types(inputs):
    out = []
    for x in inputs:
        t = x["type"]
        if t.startswith("tuple"):
            t = "(" + ",".join(types(x["components"])) + ")" + t[len("tuple"):]
        out.append(t)
    return out
res = []
for name, args in job["calls"]:
    ts = types(fns[name]["inputs"])
    data = keccak(text=name + "(" + ",".join(ts) + ")")[:4] + encode(ts, args)
    res.append("0x" + keccak(data).hex().removeprefix("0x"))
links = []
for prev, inp, st in job["links"]:
    b = encode(["bytes32", "bytes32", "bytes32"],
               [bytes.fromhex(x.removeprefix("0x")) for x in (prev, inp, st)])
    links.append("0x" + keccak(b).hex().removeprefix("0x"))
json.dump({"inputs": res, "links": links}, open(sys.argv[2], "w"))
"""


def commitment_hashes(abi: list, calls: list, links: list, tmp: Path) -> dict:
    """With the EVM's Python: the hash of the calldata of each call (name,
    args) of the monitor, and keccak256(abi.encode(prev, input, state)) of
    each link, for the commitments of CadlNormsActs.commit."""
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "chain.py").write_text(_CHAIN_SCRIPT, encoding="utf-8")
    (tmp / "chain.json").write_text(json.dumps({"abi": abi, "calls": calls, "links": links}),
                                    encoding="utf-8")
    proc = subprocess.run([evm_python(), "-I", str(tmp / "chain.py"), str(tmp / "chain.json"),
                           str(tmp / "chain.out.json")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads((tmp / "chain.out.json").read_text(encoding="utf-8"))
