"""The norms of one contract as plain data, for the norms monitors of the
OPA and Solidity targets (Appendix F, F.5; Appendix D).

`cadl codegen -t opa` and `-t solidity` generate a monitor of the norms,
the counts-as rules and the ``assume:`` / ``guarantee:`` items of each
contract of a file that declares ``norms: 0.1``. Both start from the
description built here: `build_ir` reads a contract the way the engine of
`cadl norms-eval` (cadl/norms_eval.py) reads it, by building that engine
on an empty trace, and writes down what the engine decided at that point
(the kind of every trigger, until, content, when and if, the norms that
are not evaluable, the reparations and the targets of powers) together
with every predicate as a tree of plain dicts.

What a target cannot monitor is reported as `NormsTargetUnsupported`
with the reasons; the generator then leaves the contract without a
monitor (or, for a guarantee item, leaves the item out), and says so.
Where the monitors still differ from norms-eval (arithmetic, times,
the inputs they refuse) is listed in Appendix D, D.5.

The tree of a predicate is a list of nodes; a node refers to its
children by their position in the list:

``{"op": "lit", "v": value}``           a number, boolean or string literal;
                                        a duration is its number of seconds
``{"op": "name", "n": name}``           a bare name (``demand``, ``now``,
                                        ``state``, a binding, an enum literal)
``{"op": "sym", "a": A, "i": index}``   the actor ``A[index]`` as a value
``{"op": "mem", "a": A, "i": index|None, "m": member}``
                                        the quantity ``A.member`` / ``A[index].member``
``{"op": "req", "path": [...]}``        a field of ``request``
``{"op": "not", "x": id}``
``{"op": "ite", "c": id, "t": id, "e": id}``  ``if c then t else e``
``{"op": "and"|"or", "l": id, "r": id}``
``{"op": "bin", "o": op, "l": id, "r": id}``
                                        == != < <= > >= + - * /
``{"op": "in", "l": id, "items": [id, ...]}``
``{"op": "within"|"throughout", "d": seconds, "x": id}``
``{"op": "until", "p": id, "q": id, "d": seconds}``

An index is ``{"lit": text}`` (``A[2]``) or ``{"var": name}`` (``A[i]``, bound
by the bindings of the instance).
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any

from ..ast_nodes import (
    ActorRef,
    BinaryOp,
    BoolLiteral,
    ContractDef,
    DurationLiteral,
    FloatLiteral,
    FunctionCall,
    IntLiteral,
    MemberAccess,
    QuantifiedExpr,
    RangeExpr,
    SoSDefinition,
    StringLiteral,
    UnaryOp,
    Conditional,
)
from ..norms import TEMPORAL_OPERATORS

# Effects of a power, in the order in which the engine applies them.
EFFECT_KINDS = ("activate", "suspend", "resume", "discharge")
_COMPARE = ("==", "!=", "<", "<=", ">", ">=")
_ARITH = ("+", "-", "*", "/")


class NormsTargetUnsupported(ValueError):
    """A contract (or an item of it) uses a construct that the monitor of
    a target cannot evaluate as `cadl norms-eval` does."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = list(dict.fromkeys(reasons))
        super().__init__("; ".join(self.reasons))


class MonitorTooLarge(NormsTargetUnsupported):
    """The monitor of a contract is estimated above a limit of the EVM
    (EIP-170, EIP-3860, EIP-7825); a monitor of a part of its norms may fit
    (cadl 0.3.55, `codegen.norms_split`)."""


def regime_data(sos: SoSDefinition, contract: ContractDef) -> dict | None:
    """The regimes of a file with `regimes:` (Appendix A, A.7.1) for the
    monitor of a contract that some regime does not have in force:
    ``{"regimes": [...], "out": [regimes without the contract in force],
    "initial": regime}``; None when every regime has it in force (the
    monitor is then that of the file without the block) or the file has no
    block. The monitors of the Rego and Solidity targets then follow the
    current regime as `cadl norms-eval` does (F.5, "Contracts not in
    force")."""
    if not sos.transitions:
        return None
    from ..norms_eval import regime_bindings
    b = regime_bindings(sos)
    if b is None:
        return None
    out = [r for r in b.regimes if not b.in_force(contract.id, r)]
    if not out:
        return None
    return {"regimes": list(b.regimes), "out": out, "initial": b.initial}


def switching_contracts(sos: SoSDefinition) -> dict:
    """The contracts whose running instances switch to this version when it
    takes effect (Appendix K, K.4 and K.11), with their rule: empty unless
    the file declares amendment 0.1 and may replace another version: it
    names it (`previous:`), or (from cadl 0.3.35, when `previous:` may be
    left out) it gives an effective time other than period 1, which may
    come after that of another version (K.11). Only then can an instance
    be running under another version."""
    from ..amendment import amendment_declared, analyse, may_replace
    raw = getattr(sos, "amendment", None)
    if not amendment_declared(sos) or raw is None or not raw.has_block:
        return {}
    a = analyse(sos)
    if not may_replace(a):
        return {}
    out = {}
    for c in sos.contracts:
        rule, states = a.transitional.get(c.id, (a.transitional_default, []))
        if rule == "switch":
            out[c.id] = (f"switch in {', '.join(states)}" if states else "switch")
    return out


def check_versions(sos: SoSDefinition, contract: ContractDef, target: str) -> None:
    """Raise `NormsTargetUnsupported` for a contract whose running instances
    switch to this version (Appendix K, K.11): the monitors of the Rego and
    Solidity targets do not apply amendments (F.6), so they could not take
    over an instance that started under the version this one replaces."""
    rule = switching_contracts(sos).get(contract.id)
    if rule is not None:
        raise NormsTargetUnsupported([
            f"this version replaces {_previous(sos)} and its transitional rule for "
            f"{contract.id} is {rule} (Appendix K, K.4): to take over a running instance "
            f"of the old version the norms monitor of the {target} target needs the other "
            f"versions of the run (cadl codegen --version FILE, from cadl 0.3.36; K.11)"])


def _previous(sos: SoSDefinition) -> str:
    """The version this one replaces, in words."""
    from ..amendment import analyse
    a = analyse(sos)
    if a.previous is not None:
        return f"version {a.previous}"
    (form, v), = a.effective.items()
    when = f"period {v}" if form == "period" else f"{v}"
    return (f"the version before it (it gives no previous: and takes effect at {when}, "
            f"so it may be a later version of a run, K.11; if it is the first version, "
            f"declare effective: {{ period: 1 }} or leave effective: out)")


def _number(value: float, what: str) -> float:
    if isinstance(value, float) and not math.isfinite(value):
        raise NormsTargetUnsupported([f"{what}: the number {value!r} is not finite"])
    return value


class _Exprs:
    """Converts predicates into the node list."""

    def __init__(self, contract_id: str) -> None:
        self.nodes: list[dict] = []
        self.contract_id = contract_id

    def add(self, node: dict) -> int:
        self.nodes.append(node)
        return len(self.nodes) - 1

    def index(self, idx: Any, where: str) -> dict:
        if isinstance(idx, ActorRef) and idx.index is None:
            return {"var": idx.name}
        if isinstance(idx, str):
            if idx.isdigit():
                return {"lit": idx}
            return {"var": idx}
        if isinstance(idx, (IntLiteral, FloatLiteral, BoolLiteral, StringLiteral)):
            v = idx.value
            if isinstance(v, float):
                _number(v, where)
                if v.is_integer():
                    v = int(v)
            return {"lit": f"{v}"}
        raise NormsTargetUnsupported([
            f"{where}: the index of an actor reference must be a literal or a name "
            f"bound by the instance (an expression such as A[i+1] is not supported)"])

    def convert(self, expr: Any, where: str) -> int:
        if isinstance(expr, BoolLiteral):
            return self.add({"op": "lit", "v": bool(expr.value)})
        if isinstance(expr, IntLiteral):
            return self.add({"op": "lit", "v": expr.value})
        if isinstance(expr, FloatLiteral):
            from ..norms_eval import _literal_number
            _number(expr.value, where)
            return self.add({"op": "lit", "v": _literal_number(expr)})
        if isinstance(expr, StringLiteral):
            return self.add({"op": "lit", "v": str(expr.value)})
        if isinstance(expr, DurationLiteral):
            return self.add({"op": "lit", "v": duration_seconds(expr)})
        if isinstance(expr, ActorRef):
            if expr.index is None:
                return self.add({"op": "name", "n": expr.name})
            if expr.index == "*" or isinstance(expr.index, RangeExpr):
                raise NormsTargetUnsupported([f"{where}: a wildcard or range reference ([*], [lo..hi]) is not supported"])
            return self.add({"op": "sym", "a": expr.name, "i": self.index(expr.index, where)})
        if isinstance(expr, MemberAccess):
            obj = expr.obj
            if obj.index is None and obj.name == "request":
                return self.add({"op": "req", "path": expr.member.split(".")})
            if obj.index == "*" or isinstance(obj.index, RangeExpr):
                raise NormsTargetUnsupported([f"{where}: a wildcard or range reference ([*], [lo..hi]) is not supported"])
            idx = None if obj.index is None else self.index(obj.index, where)
            return self.add({"op": "mem", "a": obj.name, "i": idx, "m": expr.member})
        if isinstance(expr, UnaryOp):
            if expr.op != "NOT":
                raise NormsTargetUnsupported([f"{where}: the operator {expr.op}"])
            return self.add({"op": "not", "x": self.convert(expr.operand, where)})
        if isinstance(expr, Conditional):
            return self.add({"op": "ite", "c": self.convert(expr.cond, where),
                             "t": self.convert(expr.then, where),
                             "e": self.convert(expr.else_, where)})
        if isinstance(expr, BinaryOp):
            if expr.op in ("AND", "OR"):
                return self.add({"op": expr.op.lower(), "l": self.convert(expr.left, where),
                                 "r": self.convert(expr.right, where)})
            if (expr.op == "==" and isinstance(expr.right, FunctionCall)
                    and expr.right.name == "__in__"):
                left = self.convert(expr.left, where)
                items = [self.convert(a, where) for a in expr.right.args]
                return self.add({"op": "in", "l": left, "items": items})
            if expr.op in _COMPARE or expr.op in _ARITH:
                return self.add({"op": "bin", "o": expr.op, "l": self.convert(expr.left, where),
                                 "r": self.convert(expr.right, where)})
            raise NormsTargetUnsupported([f"{where}: the operator {expr.op}"])
        if isinstance(expr, FunctionCall) and expr.name in TEMPORAL_OPERATORS:
            nargs, dpos = TEMPORAL_OPERATORS[expr.name]
            d = duration_seconds(expr.args[dpos])
            if expr.name == "until":
                return self.add({"op": "until", "p": self.convert(expr.args[0], where),
                                 "q": self.convert(expr.args[1], where), "d": d})
            return self.add({"op": expr.name, "d": d, "x": self.convert(expr.args[1], where)})
        if isinstance(expr, FunctionCall):
            raise NormsTargetUnsupported([
                f"{where}: the aggregate or function {expr.name}() is not supported"])
        if isinstance(expr, QuantifiedExpr) and expr.variable.startswith("*"):
            raise NormsTargetUnsupported([
                f"{where}: a wildcard or range reference ([*], [lo..hi]) is not supported"])
        if isinstance(expr, QuantifiedExpr):
            raise NormsTargetUnsupported([
                f"{where}: a quantifier ({expr.quantifier} {expr.variable} in ...) is not "
                f"supported"])
        raise NormsTargetUnsupported([f"{where}: {type(expr).__name__} is not supported"])


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def check_contract_id(contract_id: str) -> None:
    """The id of a contract names the generated package or contract; the
    input check of `cadl codegen` (codegen/safety.py) already requires an
    identifier, and the generators check it again."""
    from .safety import UnsafeCodegenInput
    if not _IDENTIFIER.match(contract_id or ""):
        raise UnsafeCodegenInput(f"contract id {contract_id!r}: must be an identifier")


def decimal_parts(value: Any) -> tuple[int, int]:
    """An exact decimal number as (n, k) with value n / 10^k."""
    fr = Fraction(value)
    k, den = 0, fr.denominator
    for p in (2, 5):
        e = 0
        while den % p == 0:
            den //= p
            e += 1
        k = max(k, e)
    if den != 1:
        raise ValueError(f"{value} is not a decimal number")
    return fr.numerator * 10 ** k // fr.denominator, k


def apply_limits(ir: dict, problem) -> dict:
    """What a target cannot evaluate on top of `build_ir`: `problem(nodes,
    root)` gives the reason for a predicate, or None. A guarantee item is
    then marked unsupported (left out); anything else refuses the
    contract."""
    nodes = ir["exprs"]
    reasons = []

    def roots_of(term: dict | None) -> list[int]:
        if not term or term.get("error"):
            return []
        if term["kind"] == "predicate":
            return [term["expr"]]
        if term["kind"] == "message":
            return list(term["args"] or [])
        return []

    for nd in ir["norms"]:
        for key in ("trigger", "until", "content"):
            for r in roots_of(nd.get(key)):
                why = problem(nodes, r)
                if why:
                    reasons.append(f"norm '{nd['id']}', {key}: {why}")
    for rule in ir["rules"]:
        for key in ("when", "if"):
            for r in roots_of(rule.get(key)):
                why = problem(nodes, r)
                if why:
                    reasons.append(f"counts_as rule creating '{rule['creates']}', {key}: {why}")
    for key in ("assume", "guarantee"):
        for pos, it in enumerate(ir["items"][key], start=1):
            if it["expr"] is None or it.get("unsupported"):
                continue
            why = problem(nodes, it["expr"])
            if why and key == "assume":
                reasons.append(f"assume item {pos}: {why}")
            elif why:
                it["unsupported"] = why
    if reasons:
        raise NormsTargetUnsupported(reasons)
    return ir


def subtree(nodes: list[dict], root: int) -> list[int]:
    out, todo = [], [root]
    while todo:
        k = todo.pop()
        out.append(k)
        todo.extend(children(nodes[k]))
    return out


def children(node: dict) -> list[int]:
    op = node["op"]
    if op in ("not", "within", "throughout"):
        return [node["x"]]
    if op in ("and", "or", "bin"):
        return [node["l"], node["r"]]
    if op == "in":
        return [node["l"], *node["items"]]
    if op == "until":
        return [node["p"], node["q"]]
    if op == "ite":
        return [node["c"], node["t"], node["e"]]
    return []


def duration_seconds(expr: DurationLiteral) -> Fraction:
    from ..norms_eval import _duration
    return Fraction(_duration(expr))


def _pattern(ref: ActorRef, ranges: dict, where: str, exprs: _Exprs) -> dict:
    """An actor of a message event, as the engine matches it."""
    if ref.index is None:
        return {"name": ref.name, "index": None}
    if ref.index == "*":
        bounds = ranges.get(id(ref))
        return {"name": ref.name, "index": {"any": True,
                                            "range": list(bounds) if bounds else None}}
    return {"name": ref.name, "index": exprs.index(ref.index, where)}


def _term(term: Any, where: str, exprs: _Exprs) -> dict | None:
    """A trigger, until, content, when or if of the engine (`_Term`)."""
    if term is None:
        return None
    out: dict = {"kind": term.kind, "text": term.text}
    if term.error:
        out["error"] = term.error
        return out
    if term.kind == "message":
        ranges = getattr(term, "_ranges", {})
        out["sender"] = _pattern(term.sender, ranges, where, exprs)
        out["receiver"] = _pattern(term.receiver, ranges, where, exprs)
        out["name"] = term.msg_name
        kwargs = getattr(term, "msg_kwargs", None)
        if kwargs:
            # named arguments (F.3): the values in `args`, their names in
            # `arg_names`; the message has them in an object
            out["args"] = [exprs.convert(a, where) for a in kwargs.values()]
            out["arg_names"] = list(kwargs)
        else:
            out["args"] = (None if term.msg_args is None
                           else [exprs.convert(a, where) for a in term.msg_args])
            out["arg_names"] = None
    elif term.kind == "predicate":
        out["expr"] = exprs.convert(term.expr, where)
    return out


def build_ir(sos: SoSDefinition, contract: ContractDef) -> dict:
    """The monitor description of one contract. Raises
    `NormsTargetUnsupported` with every reason that keeps the contract
    from being monitored; an unsupported guarantee item is not a reason
    (it is marked ``"unsupported"`` and left out by the generators)."""
    from ..norms_eval import Trace, _Engine, declared_actors

    actors = declared_actors(sos)
    eng = _Engine(contract, Trace(observations=[]), None, actors)
    exprs = _Exprs(contract.id)
    reasons: list[str] = []
    ids = [n.d.id for n in eng.norms]
    by_id = {}
    for i, n in enumerate(eng.norms):
        by_id.setdefault(n.d.id, i)

    norms = []
    for x in eng.norms:
        d = x.d
        where = f"norm '{d.id}'"
        entry: dict = {
            "id": d.id, "kind": d.kind,
            "deadline": x.deadline,
            "limit": d.limit,
            "target": d.id in eng.targets,
        }
        try:
            # the engine refuses a norm it could not judge (N-16), so every
            # norm here has its terms
            entry["trigger"] = _term(x.trigger, f"{where}, trigger", exprs)
            entry["until"] = _term(x.until, f"{where}, until", exprs)
            entry["content"] = _term(x.content, f"{where}, content", exprs)
            ref = x.bearer_ref
            if ref is None:
                entry["bearer"] = None
            elif isinstance(ref.index, RangeExpr):
                raise NormsTargetUnsupported([f"{where}: a bearer with a range of actors"])
            elif ref.index is None:
                entry["bearer"] = {"name": ref.name, "index": None}
            else:
                entry["bearer"] = {"name": ref.name, "index": exprs.index(ref.index, where)}
        except NormsTargetUnsupported as e:
            reasons.extend(e.reasons)
            continue
        ov = d.on_violation
        entry["severity"] = ov.severity if ov else "Major"
        entry["sanction"] = ov.sanction if ov else None
        entry["reparation"] = (by_id.get(ov.reparation)
                               if ov and ov.reparation else None)
        entry["reparation_id"] = ov.reparation if ov else None
        entry["transition"] = ov.transition if ov else None
        eff = d.effects
        entry["effects"] = {k: ([by_id[name] for name in getattr(eff, k) if name in by_id]
                                if eff else []) for k in EFFECT_KINDS}
        # the period of the suspensions this power makes, in seconds (exact),
        # or None (docs/design/suspend-period.md)
        period = getattr(eff, "suspend_for_ms", None) if eff else None
        entry["suspend_for"] = None if period is None else Fraction(period, 1000)
        norms.append(entry)
    if len(set(ids)) != len(ids):
        reasons.append("two norms have the same id")

    rules = []
    for rule, when, cond in eng.rules:
        where = f"counts_as rule creating '{rule.creates}'"
        error = bool(when.error or (cond is not None and cond.error))
        entry = {"creates": rule.creates, "error": error}
        try:
            entry["when"] = None if error else _term(when, where + ", when", exprs)
            entry["if"] = None if error or cond is None else _term(cond, where + ", if", exprs)
        except NormsTargetUnsupported as e:
            reasons.extend(e.reasons)
            continue
        rules.append(entry)

    items: dict = {}
    for key in ("assume", "guarantee"):
        items[key] = []
        for pos, item in enumerate(eng.items[key], start=1):
            where = f"{key} item {pos}"
            entry = {"text": item["text"], "temporal": item["temporal"],
                     "error": item["error"], "expr": None}
            if not item["error"]:
                try:
                    entry["expr"] = exprs.convert(item["expr"], where)
                except NormsTargetUnsupported as e:
                    if key == "assume":
                        reasons.extend(e.reasons)
                    else:
                        entry["unsupported"] = "; ".join(e.reasons)
            items[key].append(entry)

    if reasons:
        raise NormsTargetUnsupported(reasons)
    lc = contract.lifecycle
    return {
        "contract": contract.id,
        "actors": {name: [decl[0], decl[1], decl[2]] for name, decl in actors.items()},
        "lifecycle": None if lc is None else {
            "states": list(lc.states), "initial": lc.initial, "terminal": list(lc.terminal)},
        "events": sorted(eng.events),
        "exprs": exprs.nodes,
        "norms": norms,
        "rules": rules,
        "items": items,
    }


def unsupported_items(ir: dict) -> list[tuple[str, int, str, str]]:
    """The (key, position from 1, text, reason) of the items a generator
    leaves out."""
    return [(key, pos, item["text"], item["unsupported"])
            for key in ("assume", "guarantee")
            for pos, item in enumerate(ir["items"][key], start=1)
            if item.get("unsupported")]
