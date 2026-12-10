"""CADL Code Generator — generates runtime code from CADL definitions.

Public API:
    generate(sos, output_dir, target="python") -> None

Supported targets: python, solidity, opa, unity-csharp, agent-rego,
agent-cedar
"""

from __future__ import annotations

from pathlib import Path

from ..ast_nodes import SoSDefinition

SUPPORTED_TARGETS = {"python", "solidity", "opa", "unity-csharp",
                     "agent-rego", "agent-cedar"}
# Boundary policies of the agent governance extension (Appendix G, G.10)
AGENT_TARGETS = {"agent-rego", "agent-cedar"}


def generate(sos: SoSDefinition, output_dir: Path, target: str = "python",
             versions: list | None = None, split: str = "auto",
             creation_gas_limit: int | None = -1, shared: bool = True) -> None:
    """Generate runtime code from a CADL SoS definition.

    Args:
        sos: Parsed SoS definition.
        output_dir: Directory to write generated files.
        target: Code generation target — "python", "solidity", "opa",
            "unity-csharp" (Unity C# for the SoS-DSL extension,
            Appendix E), or "agent-rego" / "agent-cedar" (boundary policy
            of the agent governance extension, Appendix G; the file must
            declare `agents: 0.1`).
        versions: the other versions of a run (Appendix K, K.11), as parsed
            files that declare `amendment: 0.1` with an `amendment:` block;
            with them the norms monitors of the "opa" and "solidity"
            targets and the lifecycle code of "unity-csharp" follow the
            version in force that the caller names (from cadl 0.3.36).
        split: how the "solidity" target splits a contract whose norms
            monitor is above a limit of the EVM ("auto", "groups" or
            "off"; see `norms_monitors`, from cadl 0.3.55).
        creation_gas_limit: the gas that the creation of a Solidity norms
            monitor may take (default 2**24, EIP-7825; None: no limit).
        shared: Solidity norms monitors with a shared model (see
            `norms_monitors`; the default from cadl 0.3.55); False gives the
            per-instance form, one contract per instance with the model in
            its storage.
    """
    if target not in SUPPORTED_TARGETS:
        raise ValueError(f"Unsupported target: {target!r}. Choose from: {sorted(SUPPORTED_TARGETS)}")

    if target in AGENT_TARGETS:
        from ..agents import agents_active
        if not agents_active(sos):
            raise ValueError(
                f"target {target!r} generates the boundary policy of the agent "
                f"governance extension, but the file does not declare it: add "
                f"'norms: 0.1' and 'agents: 0.1' under extensions: (Appendix G)"
            )

    if target != "unity-csharp":
        from .safety import check_codegen_input
        check_codegen_input(sos)

    # With norms 0.1 declared, assume / guarantee items that contain a
    # temporal operator are left out, with a comment (Appendix F, F.7).
    # The norms monitor monitors them, and the norms: norms_monitor.py of
    # the Python target, and for the OPA and Solidity targets one monitor
    # per contract (`norms_monitors`).
    from ..norms import norms_declared, temporal_items_omitted
    with temporal_items_omitted(norms_declared(sos)):
        _generate_target(sos, output_dir, target, list(versions or []), split,
                         creation_gas_limit, shared)


def omitted_temporal_items(sos: SoSDefinition) -> list[tuple[str, str, str]]:
    """The (contract id, key, text) of each assume / guarantee item that
    `generate` leaves out because it has a temporal operator (norms 0.1)."""
    from ..norms import norms_declared, split_temporal_items
    if not norms_declared(sos):
        return []
    return [
        (contract.id, key, text)
        for contract in sos.contracts
        for key, text in split_temporal_items(contract)[1]
    ]


def norms_monitors(sos: SoSDefinition, target: str, versions: list | None = None,
                   split: str = "auto", creation_gas_limit: int | None = -1,
                   shared: bool = True) -> list[dict]:
    """The norms monitors that the OPA or Solidity target generates for a
    file that declares norms 0.1 (Appendix F, F.5; Appendix D), one entry
    per contract: ``{"contract", "file", "text", "reasons", "left_out"}``.
    ``text`` is None when the contract cannot be monitored (``reasons``
    says why); the monitor of a contract that a regime of `regimes:` does
    not have in force follows the current regime (A.7.1, F.5); ``left_out`` lists the (key, position, text, reason) of the
    items the monitor leaves out. An empty list for other files and
    targets. With `versions` (the other versions of a run, K.11) each
    monitor follows the version in force.

    `split` (Solidity, from cadl 0.3.55): a contract whose monitor is
    estimated above a limit of the EVM (EIP-170, EIP-3860, EIP-7825) gets
    one monitor per part of its norms instead (`codegen.norms_split`):
    "auto" (the default) puts the reference-closed groups of norms
    together in as few parts as fit the limits, "groups" gives every group
    its own monitor (whether or not the contract fits), "off" refuses the
    contract. The entry of a part also has ``"part"`` (1, 2, ...),
    ``"parts"`` (their number) and ``"norms"`` (the ids of its norms).
    `creation_gas_limit` (Solidity): the gas that the creation of a monitor
    may take, by its estimate; the default is the limit of one transaction
    of EIP-7825 (2**24), None checks no gas.
    `shared` (Solidity, from cadl 0.3.55): the monitor of a contract has a
    shared model (data contracts, an implementation and
    CadlNormsMonitorFactory, whose clones are the monitors of the
    instances; docs/design/solidity-shared-model.md), with or without
    regimes and versions; its entry has ``"shared": True``. It is the
    default from cadl 0.3.55; with `shared` False each instance is one
    contract that writes the model into its storage (the per-instance
    form, simpler to deploy for a contract with few instances). A shared
    model is not split by `split` "auto": its creation does not grow with
    the model."""
    from ..norms import norms_declared
    from .norms_ir import NormsTargetUnsupported, check_versions, unsupported_items
    if target not in ("opa", "solidity") or not norms_declared(sos):
        return []
    if split not in ("auto", "groups", "off"):
        raise ValueError(f"split {split!r}: choose auto, groups or off")
    if creation_gas_limit == -1:
        from .solidity.norms_monitor_sol import CREATION_GAS_LIMIT
        creation_gas_limit = CREATION_GAS_LIMIT
    versions = list(versions or [])
    if target == "opa":
        from .opa.norms_monitor_rego import generate_norms_monitor_rego as gen
        from .opa.norms_monitor_rego import (
            generate_norms_monitor_rego, generate_norms_monitor_rego_versions,
        )
        from .opa.norms_monitor_rego import monitor_filename, rego_ir as ir_of
        if versions:

            def gen(sos, contract):
                return generate_norms_monitor_rego_versions(sos, contract, versions)
    else:
        from .solidity.norms_monitor_sol import (
            generate_norms_monitor_sol, generate_norms_monitor_sol_versions,
        )
        from .solidity.norms_monitor_sol import monitor_name, solidity_ir as ir_of

        def gen(sos, contract):
            if shared and _shareable(sos, contract, versions):
                from .solidity.norms_monitor_shared import generate_shared
                return generate_shared(sos, contract)
            return generate_norms_monitor_sol(sos, contract, None, creation_gas_limit)
        if versions:

            def gen(sos, contract):
                if shared and _shareable(sos, contract, versions):
                    from .solidity.norms_monitor_shared_versions import generate_shared_versions
                    return generate_shared_versions(sos, contract, versions)
                return generate_norms_monitor_sol_versions(sos, contract, versions, None,
                                                           creation_gas_limit)

        def monitor_filename(contract_id: str) -> str:
            return f"{monitor_name(contract_id)}.sol"
    out = []
    for contract in sos.contracts:
        entry = {"contract": contract.id, "file": monitor_filename(contract.id),
                 "text": None, "reasons": [], "left_out": []}
        try:
            # a contract whose running instances switch to this version (K.11),
            # unless the monitor is given the other versions of the run
            if not versions:
                check_versions(sos, contract, target)
            ir = ir_of(sos, contract)
            entry["left_out"] = unsupported_items(ir)
            if target == "solidity" and split == "groups":
                parts = _solidity_parts(sos, contract, versions, split, creation_gas_limit, shared)
                if parts:
                    out += parts
                    continue
            entry["text"] = gen(sos, contract)
            if target == "solidity":
                entry["shared"] = "contract CadlNormsMonitorFactory" in entry["text"]
        except NormsTargetUnsupported as e:
            from .norms_ir import MonitorTooLarge
            if isinstance(e, MonitorTooLarge) and split == "auto":
                parts = _solidity_parts(sos, contract, versions, split, creation_gas_limit, shared)
                if parts:
                    out += parts
                    continue
            entry["reasons"] = e.reasons
        out.append(entry)
    for contract_id, own in _added_contracts(sos, versions):
        # a contract that a later version adds (K.11): its instances start
        # under that version or a later one, so its monitor follows the
        # versions from the one that adds it
        contract = next(c for c in own[0].contracts if c.id == contract_id)
        entry = {"contract": contract_id, "file": monitor_filename(contract_id),
                 "text": None, "reasons": [], "left_out": []}
        try:
            ir = ir_of(own[0], contract)
            entry["left_out"] = unsupported_items(ir)
            if len(own) == 1:
                plain = (generate_norms_monitor_rego if target == "opa"
                         else generate_norms_monitor_sol)
                entry["text"] = (plain(own[0], contract) if target == "opa"
                                 else plain(own[0], contract, None, creation_gas_limit))
            else:
                versioned = (generate_norms_monitor_rego_versions if target == "opa"
                             else generate_norms_monitor_sol_versions)
                entry["text"] = (versioned(own[0], contract, own[1:]) if target == "opa"
                                 else versioned(own[0], contract, own[1:], None,
                                                creation_gas_limit))
        except NormsTargetUnsupported as e:
            entry["reasons"] = e.reasons
        out.append(entry)
    return out


def _shareable(sos: SoSDefinition, contract, versions: list) -> bool:
    """Whether the shared model covers the monitor of the contract (cadl
    0.3.55: every monitor, with or without regimes and versions)."""
    return True


def _solidity_parts(sos: SoSDefinition, contract, versions: list, split: str,
                    creation_gas_limit: int | None, shared: bool = False) -> list[dict]:
    """The Solidity monitors of the parts of the norms of `contract` (see
    `norms_monitors`); empty when the norms form one group, so that the
    contract keeps the refusal of its monitor."""
    from .norms_ir import NormsTargetUnsupported, unsupported_items
    from .norms_split import norm_groups, part_of, sos_with
    from .solidity.norms_monitor_sol import (
        generate_norms_monitor_sol, generate_norms_monitor_sol_versions, solidity_ir,
    )
    from .emitter import sanitize_id
    others = [next((c for c in v.contracts if c.id == contract.id), None) for v in versions]
    groups = norm_groups([contract] + [c for c in others if c is not None])
    if len(groups) < 2:
        return []

    def make(ids: list[str], first: bool, name: str | None) -> tuple[str, dict]:
        part = part_of(contract, ids, first)
        psos = sos_with(sos, part)
        if shared and _shareable(psos, part, versions):
            from .solidity.norms_monitor_shared import generate_shared
            return generate_shared(psos, part, name), solidity_ir(psos, part)
        if not versions:
            return (generate_norms_monitor_sol(psos, part, name, creation_gas_limit),
                    solidity_ir(psos, part))
        pvers = [v if c is None else sos_with(v, part_of(c, ids, first))
                 for v, c in zip(versions, others)]
        if shared and _shareable(psos, part, pvers):
            from .solidity.norms_monitor_shared_versions import generate_shared_versions
            return generate_shared_versions(psos, part, pvers, name), solidity_ir(psos, part)
        return (generate_norms_monitor_sol_versions(psos, part, pvers, name, creation_gas_limit),
                solidity_ir(psos, part))

    parts: list[list[str]] = []
    if split == "groups":
        parts = [list(g) for g in groups]
    else:
        current: list[str] = []
        for g in groups:
            trial = current + g
            try:
                make(trial, not parts, None)
                current = trial
            except NormsTargetUnsupported:
                # too large, mostly; the part is then reported below
                if current:
                    parts.append(current)
                current = list(g)
        parts.append(current)
    out = []
    for k, ids in enumerate(parts, start=1):
        name = f"{sanitize_id(contract.id)}Part{k}NormsMonitor"
        entry = {"contract": contract.id, "file": f"{name}.sol", "text": None,
                 "reasons": [], "left_out": [], "part": k, "parts": len(parts), "norms": ids}
        try:
            text, ir = make(ids, k == 1, name)
            entry["left_out"] = unsupported_items(ir)
            entry["text"] = text
            entry["shared"] = "contract CadlNormsMonitorFactory" in text
        except NormsTargetUnsupported as e:
            entry["reasons"] = e.reasons
        out.append(entry)
    return out


def _added_contracts(sos: SoSDefinition, versions: list) -> list:
    """(contract id, the versions from the one that adds it to the last) for
    each contract with norms that `sos` does not have and a later version of
    the run adds (Appendix K, K.11), in the order of the sequence. A
    contract that a version adds and a later one removes again is left out
    (the monitors follow a contract to the last version of the run)."""
    if not versions:
        return []
    from ..norms_eval import NormsEvalError, VersionChain, version_info
    try:
        order = [i.sos for i in VersionChain([version_info(s) for s in [sos, *versions]]).infos]
    except NormsEvalError:
        return []           # the monitors of `sos` report the error
    have = {c.id for c in sos.contracts}
    out, seen = [], set()
    for k, vs in enumerate(order):
        for c in vs.contracts:
            if c.id in have or c.id in seen or not c.norms:
                continue
            seen.add(c.id)
            own = order[k:]
            if all(any(x.id == c.id for x in v.contracts) for v in own):
                out.append((c.id, own))
    return out


def _generate_target(sos: SoSDefinition, output_dir: Path, target: str,
                     versions: list | None = None, split: str = "auto",
                     creation_gas_limit: int | None = -1, shared: bool = True) -> None:
    versions = list(versions or [])
    if versions and target not in ("solidity", "opa", "unity-csharp"):
        raise ValueError(f"target {target!r} does not take the other versions of a run "
                         f"(--version): the python target applies them at run time "
                         f"(run_versions of its norms monitor)")
    if target == "python":
        _generate_python(sos, output_dir)
    elif target == "solidity":
        from .solidity import generate_solidity
        monitors = norms_monitors(sos, target, versions, split, creation_gas_limit, shared)
        generate_solidity(sos, output_dir)
        _write_monitors(output_dir, monitors)
    elif target == "opa":
        from .opa import generate_rego
        monitors = norms_monitors(sos, target, versions)
        generate_rego(sos, output_dir)
        _write_monitors(output_dir, monitors)
    elif target == "unity-csharp":
        from .unity_csharp import generate_unity_csharp
        if not versions:
            _check_unity_versions(sos)
        generate_unity_csharp(sos, output_dir, versions=versions)
    elif target == "agent-rego":
        from .agent_policy import generate_agent_rego
        generate_agent_rego(sos, output_dir)
    elif target == "agent-cedar":
        from .agent_policy import generate_agent_cedar
        generate_agent_cedar(sos, output_dir)


def _check_unity_versions(sos: SoSDefinition) -> None:
    """The Unity C# target keeps lifecycle instances with their deadlines; it
    cannot move one that started under the version this one replaces
    (Appendix K, K.11). Refuse such a version."""
    from .norms_ir import switching_contracts
    switching = switching_contracts(sos)
    moved = [c.id for c in sos.contracts if c.lifecycle is not None and c.id in switching]
    if moved:
        raise ValueError(
            f"target 'unity-csharp': this version replaces another (amendment.previous, or "
            f"from cadl 0.3.35 an effective time other than period 1 without previous:, "
            f"which may come after another version) and "
            f"the running instances of {', '.join(moved)} switch to it (Appendix K, K.4); the "
            f"generated lifecycle instances cannot be moved to a new version, so the file is "
            f"refused (K.11); declare 'keep' for these contracts in amendment.transitional")


def _write_monitors(output_dir: Path, monitors: list[dict]) -> None:
    for m in monitors:
        if m["text"] is not None:
            _write(output_dir / m["file"], m["text"])


def _generate_python(sos: SoSDefinition, output_dir: Path) -> None:
    """Generate Python runtime code from a CADL SoS definition.

    Creates a Python package in output_dir with:
      - actors.py          Actor base classes
      - contracts.py       Contract monitor classes
      - protocols.py       Protocol state machine classes
      - transitions.py     Regime controller
      - metrics.py         Metrics collector
      - runtime.py         Top-level orchestrator
      - norms_monitor.py   Monitor of the norms extension (Appendix F), for
                           a file that declares norms 0.1; it does not
                           import cadl
      - version.py         The version of the model (Appendix K, K.11), for
                           a file that declares amendment 0.1 with an
                           amendment: block
      - __init__.py        Package exports
    """
    from .actor_gen import generate_actors_module
    from .expr_compiler import declared_actors
    from .contract_gen import generate_contracts_module
    from .metric_gen import generate_metrics_module
    from .norms_monitor_gen import (
        MODULE_NAME, generate_norms_monitor_module, has_norms_monitor,
    )
    from .protocol_gen import generate_protocols_module
    from .runtime_gen import generate_runtime_module
    from .transition_gen import generate_transitions_module

    # Before anything is written: it fails for a contract that cannot be read.
    monitor = generate_norms_monitor_module(sos) if has_norms_monitor(sos) else None

    output_dir.mkdir(parents=True, exist_ok=True)

    # Generate each module
    with declared_actors(a.id.name for a in sos.actors):
        if sos.actors:
            _write(output_dir / "actors.py", generate_actors_module(sos.actors))

        if sos.contracts:
            _write(output_dir / "contracts.py", generate_contracts_module(sos.contracts))

        if sos.protocols:
            _write(output_dir / "protocols.py", generate_protocols_module(sos.protocols))

        from ..regimes import checked as checked_regimes, declared_value, initial_regime
        bindings = checked_regimes(sos)
        declared_params = {
            key: declared_value(sos, key)
            for b in (bindings or []) for key in b.parameters
        }
        _write(output_dir / "transitions.py",
               generate_transitions_module(sos.transitions, bindings, declared_params,
                                           initial_regime(sos)))
        _write(output_dir / "metrics.py",
               generate_metrics_module(sos.metrics, _metric_schedules(sos), _metric_run(sos)))
        _write(output_dir / "runtime.py", generate_runtime_module(sos))

    if monitor is not None:
        _write(output_dir / f"{MODULE_NAME}.py", monitor)

    from .version_gen import generate_version_module, has_version_module
    if has_version_module(sos):
        # the version of the model, for the host (Appendix K, K.11)
        _write(output_dir / "version.py", generate_version_module(sos))

    # Generate __init__.py
    _write(output_dir / "__init__.py", _generate_init(sos, norms_monitor=monitor is not None))


def _metric_schedules(sos: SoSDefinition) -> dict:
    """The schedules of the metrics of a file that declares amendment 0.1
    (Appendix K, K.5), for the target checks of metrics.py (K.11)."""
    from ..amendment import amendment_declared, analyse
    if not amendment_declared(sos) or getattr(sos, "amendment", None) is None:
        return {}
    a = analyse(sos)
    out = {}
    for m in a.metrics:
        if not m.get("schedule"):
            continue
        entries = []
        for e in m["schedule"]:
            (form, v), = e["from"].items()
            if form == "version":
                when = {"effective": a.effective} if v == a.version else None
            else:
                when = dict(e["from"])
            entries.append((when, e["target"]))
        out[m["id"]] = entries
    return out


def _metric_run(sos: SoSDefinition) -> dict | None:
    """For a file that declares amendment 0.1 with an amendment: block, what
    the target checks of metrics.py need to judge in a run with versions
    (Appendix K, K.11, from cadl 0.3.35); None otherwise."""
    from .version_gen import has_version_module
    if not has_version_module(sos):
        return None
    from ..amendment import analyse
    a = analyse(sos)
    windows, schedules = {}, {}
    for m in a.metrics:
        window = (m.get("measure") or {}).get("window")
        if window is not None:
            from fractions import Fraction
            v = Fraction(window.value) / 1000
            windows[m["id"]] = int(v) if v.denominator == 1 else float(v)
        if m.get("schedule"):
            schedules[m["id"]] = [(dict(e["from"]), e["target"]) for e in m["schedule"]]
    return {"version": a.version, "windows": windows, "schedules": schedules}


def _write(path: Path, content: str) -> None:
    """Write content to a file."""
    path.write_text(content, encoding="utf-8")


def _generate_init(sos: SoSDefinition, norms_monitor: bool = False) -> str:
    """Generate the __init__.py that exports all generated classes.

    With `norms_monitor`, the package also exports `NormsMonitor`, and it
    can be imported where cadl is not installed: the norms monitor needs
    only the standard library, while the other modules import
    `cadl.codegen.runtime_support`. Their names then raise the import
    error when they are used."""
    from .emitter import sanitize_id, snake_case

    lines = []
    lines.append(f'"""Generated CADL runtime package for {sos.name}."""')
    lines.append("")

    # Re-export key classes
    exports = []

    if sos.actors:
        actor_classes = [sanitize_id(a.id.name) + "Actor" for a in sos.actors]
        lines.append(f"from .actors import {', '.join(actor_classes)}")
        exports.extend(actor_classes)

    if sos.contracts:
        monitor_classes = [sanitize_id(c.id) + "Monitor" for c in sos.contracts]
        lines.append(f"from .contracts import {', '.join(monitor_classes)}")
        exports.extend(monitor_classes)

    if sos.protocols:
        proto_classes = [sanitize_id(p.id) + "Protocol" for p in sos.protocols]
        lines.append(f"from .protocols import {', '.join(proto_classes)}")
        exports.extend(proto_classes)

    if sos.transitions:
        lines.append("from .transitions import RegimeController")
        exports.append("RegimeController")

    if sos.metrics:
        lines.append("from .metrics import MetricsCollector")
        exports.append("MetricsCollector")

    clean_name = sos.name.replace(" ", "")
    if "_" in sos.name:
        clean_name = sanitize_id(sos.name)
    runtime_class = clean_name + "Runtime"
    lines.append(f"from .runtime import {runtime_class}")
    exports.append(runtime_class)

    lines.append("")
    if norms_monitor:
        head, imports = lines[:2], [l for l in lines[2:] if l]
        lines = head + [
            "# The modules below need cadl (cadl.codegen.runtime_support). The norms",
            "# monitor (norms_monitor.py) does not: where cadl is not installed the",
            "# package can still be imported for it, and the other names raise the",
            "# import error when they are used.",
            "_import_error = None",
            "try:",
            *("    " + l for l in imports),
            "except ModuleNotFoundError as _e:",
            "    if (_e.name or \"\").split(\".\")[0] != \"cadl\":",
            "        raise",
            "    _import_error = _e",
            "",
        ]
        exports.append("NormsMonitor")
    lines.append(f"__all__ = {exports!r}")
    lines.append("")
    if norms_monitor:
        lines += [
            "",
            "def __getattr__(name):",
            "    if name == \"NormsMonitor\":",
            "        from .norms_monitor import NormsMonitor",
            "        return NormsMonitor",
            "    if _import_error is not None and name in __all__:",
            "        raise _import_error",
            "    raise AttributeError(f\"module {__name__!r} has no attribute {name!r}\")",
            "",
        ]

    return "\n".join(lines)
