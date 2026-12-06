"""Differential testing of the norms monitors of the OPA and Solidity
targets against the engine of `cadl norms-eval` (tests/test_norms_monitor_targets.py).

The references, the OPA driver and the EVM conversion are those of
`cadl norms-replay` (cadl/norms_replay.py).
"""

from __future__ import annotations

from cadl.norms_replay import (  # noqa: F401  (the names the tests use)
    MAX_STEPS, STATES, STATUS, VERDICTS, ReplayError, _item_mark, _merge, _next_deadline,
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
