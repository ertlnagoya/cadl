"""`cadl sim-gen -t behaviour`: a simulator whose agents act on the norms.

The other sim-gen targets write the configuration of an external
simulator (actors, channels, governance). This target writes a simulator
that runs on its own: for each contract with norms it starts contract
instances, sends the messages that trigger the norms, lets each bearer
discharge its obligations within their deadlines and keep its
prohibitions, and draws the observed quantities. A *fault* named on the
command line makes the bearer of one norm break it instead (omit or delay
the content of an obligation, send the content of a prohibition, make a
forbidden predicate true). Every instance is judged by the norms monitor
generated from the same file, and the simulator reports, per scenario,
how many instances had the fault injected, how many of them the monitor
found violating that norm, and the violations of other norms.

Files written to the output directory:

  norms_monitor.py   the norms monitor of the Python target (F.5)
  scenario.json      what the simulator reads from the model: per contract
                     the message events, norms, lifecycle, index variables
                     and the candidate values of each observed quantity.
                     It may be edited (values, rates, horizon).
  simulate.py        the simulator (standard library only)

Run ``python simulate.py --help``. The behaviour is derived from the norms
alone, so it covers what the norms speak about: the order of the other
messages, the meaning of the quantities and the timing beyond the
deadlines are drawn at random within the candidate values. The traces it
writes are traces of `cadl norms-eval` and can be replayed with it.
"""

from __future__ import annotations

import json
import math
import re
from fractions import Fraction
from pathlib import Path
from typing import Any

from ..ast_nodes import (
    ActorRef,
    BinaryOp,
    BoolLiteral,
    ContractDef,
    FloatLiteral,
    FunctionCall,
    Identifier,
    IntLiteral,
    MemberAccess,
    QuantifiedExpr,
    RangeExpr,
    SoSDefinition,
    StringLiteral,
    UnaryOp,
)

RUNTIME_FILE = Path(__file__).with_name("behaviour_runtime.py")

_MESSAGE_RE = re.compile(r"^(.+?)\s*->\s*(.+?)\s*:\s*(.+)$")
_COMPARE = ("==", "!=", "<", "<=", ">", ">=")
_TEMPORAL = ("within", "throughout", "until")


class BehaviourError(ValueError):
    """The file has nothing the behaviour target can simulate."""


def generate_behaviour(sos: SoSDefinition, output_dir: Path,
                       contracts: list[str] | None = None) -> dict:
    """Write norms_monitor.py, scenario.json and simulate.py. Returns the
    scenario."""
    from ..codegen.norms_monitor_gen import generate_norms_monitor_module
    scenario = behaviour_scenario(sos, contracts)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "norms_monitor.py").write_text(
        generate_norms_monitor_module(sos), encoding="utf-8")
    (output_dir / "scenario.json").write_text(
        json.dumps(scenario, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "simulate.py").write_text(
        RUNTIME_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    return scenario


def behaviour_scenario(sos: SoSDefinition, contracts: list[str] | None = None) -> dict:
    """The scenario of the simulator: what it reads from the model."""
    from ..norms import norms_declared
    if not norms_declared(sos):
        raise BehaviourError(
            "the behaviour target needs norms (extensions: - norms: 0.1); the agents act "
            "on the norms of the contracts")
    ranges = _actor_ranges(sos)
    from ..regimes import checked
    bindings = checked(sos)
    out: dict = {"sos": sos.name, "contracts": {}}
    if bindings:
        from ..regimes import initial_regime
        out["regimes"] = {"initial": initial_regime(sos),
                          "names": [b.name for b in bindings]}
    chosen = [c for c in sos.contracts if c.norms or c.counts_as]
    if contracts:
        known = {c.id for c in chosen}
        missing = [c for c in contracts if c not in known]
        if missing:
            raise BehaviourError(f"no contract with norms named {', '.join(missing)}")
        chosen = [c for c in chosen if c.id in contracts]
    if not chosen:
        raise BehaviourError("no contract has norms: or counts_as:")
    for contract in chosen:
        spec = _contract_scenario(contract, ranges)
        if bindings:
            spec["in_force"] = [b.name for b in bindings if contract.id in b.active]
        out["contracts"][contract.id] = spec
    return out


# --- one contract --------------------------------------------------------------

def _contract_scenario(contract: ContractDef, ranges: dict) -> dict:
    events = {r.creates for r in contract.counts_as if r.creates}
    messages: list[dict] = []
    keyed: dict = {}

    def message(text: str | None, role: str) -> int | None:
        parsed = _message(text, events)
        if parsed is None:
            return None
        key = (parsed["from"], parsed["to"], parsed["name"], json.dumps(parsed["args"]))
        if key not in keyed:
            keyed[key] = len(messages)
            parsed["roles"] = []
            messages.append(parsed)
        idx = keyed[key]
        if role not in messages[idx]["roles"]:
            messages[idx]["roles"].append(role)
        return idx

    predicates: list = []
    norms = []
    for n in contract.norms:
        entry: dict = {"id": n.id, "kind": n.kind, "bearer": n.bearer,
                       "deadline": None if n.deadline_ms is None else n.deadline_ms / 1000,
                       "triggered": n.trigger is not None}
        if n.on_violation is not None and n.on_violation.reparation:
            entry["reparation"] = n.on_violation.reparation
        if n.effects is not None:
            entry["effects"] = {k: list(getattr(n.effects, k))
                                for k in ("activate", "suspend", "resume", "discharge")
                                if getattr(n.effects, k)}
        for key in ("trigger", "until"):
            text = getattr(n, key)
            if text is None:
                continue
            idx = message(text, f"{key}:{n.id}")
            if idx is None:
                _collect(text, predicates, events)
        idx = message(n.content, f"content:{n.id}")
        if idx is not None:
            entry["content"] = {"message": idx}
        elif n.content.strip() in events:
            entry["content"] = {"event": n.content.strip()}
        else:
            entry["content"] = {"predicate": n.content.strip(),
                                "temporal": _is_temporal(n.content)}
            _collect(n.content, predicates, events)
        norms.append(entry)
    for r in contract.counts_as:
        if message(r.when, f"counts_as:{r.creates}") is None:
            _collect(r.when, predicates, events)
        if r.if_:
            _collect(r.if_, predicates, events)
    for key in ("assume", "guarantee"):
        for item in getattr(contract, key) or []:
            _collect_expr(item, predicates)
    lifecycle = None
    lc = contract.lifecycle
    if lc is not None:
        trs = []
        for t in lc.transitions:
            idx = message(t.on, f"transition:{t.id}")
            if idx is None and t.on:
                _collect(t.on, predicates, events)
            if t.when:
                _collect(t.when, predicates, events)
            trs.append({"id": t.id, "from": list(t.from_states), "to": t.to_state,
                        "message": idx, "on": None if idx is not None else t.on,
                        "condition": None if idx is not None else _condition(t.on),
                        "when": _condition(t.when) if t.when else None})
        lifecycle = {"initial": lc.initial, "terminal": list(lc.terminal),
                     "states": list(lc.states), "transitions": trs}
    variables = {}
    for p in contract.parties:
        if isinstance(p.index, str) and p.index not in ("*",) and not p.index.isdigit():
            if p.name in ranges:
                variables.setdefault(p.index, list(ranges[p.name]))
    for m in messages:
        for side in ("from", "to"):
            name, index = _split(m[side])
            if index and re.fullmatch(r"[A-Za-z_]\w*", index) and name in ranges:
                variables.setdefault(index, list(ranges[name]))
    deadlines = [n["deadline"] for n in norms if n["deadline"]]
    return {
        "variables": variables,
        "actors": {name: list(r) for name, r in ranges.items()},
        "messages": messages,
        "norms": norms,
        "lifecycle": lifecycle,
        "quantities": _quantities(predicates),
        "timing": {
            # a random step every `gap` seconds on average; an obligation
            # is met at a random fraction of its deadline
            "gap": _gap(deadlines),
            "horizon": _horizon(deadlines),
        },
    }


# random steps per instance on average; the responses of the bearers and the
# checks of the deadlines come at their own times in between
STEPS = 40


def _gap(deadlines: list) -> float:
    return _horizon(deadlines) / STEPS


def _horizon(deadlines: list) -> float:
    if not deadlines:
        return 60.0
    return float(max(deadlines) * 3)


# the members of a set whose bound is symbolic (`ROBOT[1..N]`); scenario.json
# may give another range
SYMBOLIC_MEMBERS = 3


def _actor_ranges(sos: SoSDefinition) -> dict:
    out = {}
    for a in sos.actors:
        idx = a.id.index
        if isinstance(idx, RangeExpr):
            lo = idx.start if isinstance(idx.start, int) else 1
            hi = idx.end if isinstance(idx.end, int) else lo + SYMBOLIC_MEMBERS - 1
            out[a.id.name] = (lo, hi)
    return out


def _condition(text: str | None) -> list | None:
    """A predicate of a lifecycle transition as a conjunction of
    [key, op, value] that the simulator can test on the values it draws,
    or None when it is not of that form."""
    if not text:
        return None
    from ..parser import parse_rule
    try:
        expr = parse_rule(text.strip())
    except Exception:
        return None
    out: list = []

    def walk(e: Any) -> bool:
        if isinstance(e, BinaryOp) and e.op == "AND":
            return walk(e.left) and walk(e.right)
        if isinstance(e, BinaryOp) and e.op in _COMPARE:
            k = _key(e.left)
            if k is None:
                return False
            v = _value(e.right)
            if v is None and isinstance(e.right, (ActorRef, Identifier)) and _symbol(e.right):
                v = e.right.name
            if v is None:
                return False
            out.append([k, e.op, _num(v) if isinstance(v, Fraction) else v])
            return True
        k = _key(e)
        if k is not None:
            out.append([k, "==", True])
            return True
        return False

    return out if walk(expr) else None


def _split(ref: str) -> tuple:
    m = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*(?:\[\s*(.*?)\s*\])?\s*", ref)
    if not m:
        return ref, None
    return m.group(1), m.group(2)


def _message(text: str | None, events: set) -> dict | None:
    if text is None:
        return None
    t = text.strip()
    if t in events:
        return None
    m = _MESSAGE_RE.match(t)
    if not m or "->" not in t:
        return None
    from ..parser import parse_expr
    body = m.group(3).strip()
    try:
        call = parse_expr(body)
    except Exception:
        return None
    if isinstance(call, FunctionCall):
        name = call.name
        args = [_literal(a) for a in call.args]
    elif isinstance(call, ActorRef) and call.index is None:
        name, args = call.name, []
    else:
        return None
    return {"from": " ".join(m.group(1).split()), "to": " ".join(m.group(2).split()),
            "name": name, "args": args}


def _literal(expr: Any) -> Any:
    """An argument of a message: a literal as its value; anything else as
    {"expr": text}, which the simulator cannot give (no message of it
    matches)."""
    if isinstance(expr, BoolLiteral):
        return expr.value
    if isinstance(expr, IntLiteral):
        return expr.value
    if isinstance(expr, FloatLiteral):
        return expr.value
    if isinstance(expr, StringLiteral):
        return expr.value
    if isinstance(expr, (ActorRef, Identifier)) and getattr(expr, "index", None) is None:
        return expr.name              # `ack(accepted)`: the symbol accepted
    from ..unparse import expr_to_source
    return {"expr": expr_to_source(expr)}


def _is_temporal(text: str) -> bool:
    return bool(re.search(r"(?<![\w.])(within|throughout|until)\s*\(", text))


# --- quantities ----------------------------------------------------------------

def _collect(text: str, out: list, events: set) -> None:
    t = text.strip()
    if t in events or _MESSAGE_RE.match(t) and "->" in t:
        return
    from ..parser import parse_rule
    try:
        out.append(parse_rule(t))
    except Exception:
        pass


def _collect_expr(item: Any, out: list) -> None:
    if isinstance(item, str):
        _collect(item, out, set())
    elif item is not None:
        out.append(item)


def _key(expr: Any) -> str | None:
    """The trace key of a quantity: ``EDGE.level``, ``ROBOT[i].battery``
    (with the index variable as written), or a bare state name."""
    from ..unparse import expr_to_source
    if isinstance(expr, MemberAccess):
        return expr_to_source(expr)
    if isinstance(expr, (ActorRef, Identifier)) and getattr(expr, "index", None) is None:
        if _symbol(expr) or expr.name.isupper():
            return None              # `Delivered`, or an actor
        return expr.name
    return None


def _value(expr: Any) -> Any:
    if isinstance(expr, BoolLiteral):
        return expr.value
    if isinstance(expr, IntLiteral):
        return Fraction(expr.value)
    if isinstance(expr, FloatLiteral):
        return Fraction(str(expr.value))
    if isinstance(expr, StringLiteral):
        return expr.value
    if isinstance(expr, UnaryOp) and expr.op == "-":
        v = _value(expr.operand)
        if isinstance(v, Fraction):
            return -v
    return None


def _quantities(predicates: list) -> dict:
    info: dict = {}

    def q(key: str) -> dict:
        return info.setdefault(key, {"bool": False, "nums": set(), "texts": set(),
                                     "peers": set(), "arith": False, "shares": set()})

    def walk(e: Any, truth: bool = False) -> None:
        if e is None:
            return
        if isinstance(e, FunctionCall) and e.name in _TEMPORAL:
            for a in e.args:
                walk(a, truth=True)
            return
        if isinstance(e, BinaryOp):
            if e.op in ("AND", "OR"):
                walk(e.left, True)
                walk(e.right, True)
                return
            if e.op in _COMPARE:
                lk, rk = _key(e.left), _key(e.right)
                lv, rv = _value(e.right), _value(e.left)
                for k, other, v, oexpr in ((lk, rk, lv, e.right), (rk, lk, rv, e.left)):
                    if k is None:
                        continue
                    entry = q(k)
                    if isinstance(v, bool):
                        entry["bool"] = True
                    elif isinstance(v, Fraction):
                        entry["nums"].add(v)
                    elif isinstance(v, str):
                        entry["texts"].add(v)
                    elif isinstance(oexpr, (ActorRef, Identifier)) and _symbol(oexpr):
                        # `status == Delivered`: a symbol
                        entry["texts"].add(oexpr.name)
                    elif other is not None:
                        entry["peers"].add(other)
                    else:
                        _arith(oexpr, q, entry)
                if lk is None and rk is None:
                    _shares(e, q)
                if lk is None:
                    walk(e.left)
                if rk is None:
                    walk(e.right)
                return
            if e.op in ("+", "-", "*", "/"):
                for side in (e.left, e.right):
                    k = _key(side)
                    if k is not None:
                        q(k)["arith"] = True
                    else:
                        walk(side)
                return
        if isinstance(e, UnaryOp):
            walk(e.operand, e.op == "NOT")
            return
        if isinstance(e, QuantifiedExpr):
            walk(e.predicate, True)
            return
        k = _key(e)
        if k is not None:
            if truth:
                q(k)["bool"] = True
            return
        if hasattr(e, "__dict__"):
            for v in vars(e).values():
                for x in (v if isinstance(v, list) else [v]):
                    if hasattr(x, "__dict__"):
                        walk(x)

    for p in predicates:
        walk(p, truth=True)
    # quantities compared with each other share their numbers
    changed = True
    while changed:
        changed = False
        for k, entry in info.items():
            for peer in entry["peers"]:
                if peer in info:
                    extra = info[peer]["nums"] - entry["nums"]
                    if extra:
                        entry["nums"] |= extra
                        changed = True
    out = {}
    for k in sorted(info):
        entry = info[k]
        values: list = []
        if entry["bool"]:
            values += [True, False]
        if entry["texts"]:
            values += sorted(entry["texts"]) + ["other"]
        if entry["nums"] or entry["arith"] or entry["peers"] or not values:
            nums = set()
            for n in entry["nums"] or {Fraction(0)}:
                nums |= {n - 1, n, n + 1}
            if entry["arith"]:
                lo, hi = min(nums), max(nums)
                nums |= {Fraction(x) for x in range(int(lo), int(hi) + 1)}
            nums |= entry["shares"]
            values += [_num(n) for n in sorted(nums)]
        out[k] = {"values": values}
    return out


def _shares(cmp: Any, q) -> None:
    """A sum of quantities compared with a literal (`a + b + c >= 80`):
    each quantity also takes its share of the literal and the values next
    to it, so that the sum can lie on either side of it."""
    for side, other in ((cmp.left, cmp.right), (cmp.right, cmp.left)):
        lit = _value(other)
        if not isinstance(lit, Fraction):
            continue
        terms: list = []

        def walk(e: Any) -> bool:
            k = _key(e)
            if k is not None:
                terms.append(k)
                return True
            if isinstance(e, BinaryOp) and e.op in ("+", "-"):
                return walk(e.left) and walk(e.right)
            return isinstance(_value(e), Fraction)

        if isinstance(side, BinaryOp) and side.op in ("+", "-") and walk(side) and terms:
            share = lit / len(terms)
            lo, hi = math.floor(share), math.ceil(share)
            for k in terms:
                q(k)["shares"] |= {Fraction(lo - 1), Fraction(lo), Fraction(hi),
                                   Fraction(hi + 1)}


def _arith(expr: Any, q, entry: dict) -> None:
    """A quantity compared with arithmetic: it and the quantities in the
    arithmetic take integer values around the literals."""
    entry["arith"] = True

    def walk(e: Any) -> None:
        k = _key(e)
        if k is not None:
            q(k)["arith"] = True
            return
        v = _value(e)
        if isinstance(v, Fraction):
            entry["nums"].add(v)
            return
        if hasattr(e, "__dict__"):
            for x in vars(e).values():
                for y in (x if isinstance(x, list) else [x]):
                    if hasattr(y, "__dict__"):
                        walk(y)

    walk(expr)


def _symbol(expr: Any) -> bool:
    """A capitalised bare name such as `Delivered`: read as a symbol."""
    name = getattr(expr, "name", "")
    return bool(name) and name[0].isupper() and not name.isupper()


def _num(f: Fraction) -> Any:
    return int(f) if f.denominator == 1 else float(f)
