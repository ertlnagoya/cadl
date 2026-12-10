"""CADL Type Checker - validates semantic constraints on the AST.

Checks performed (per spec §6.2.2):
1. Actor reference existence - all referenced actors are defined
2. Contract party validation - no duplicates, all parties exist
3. Protocol step sender/receiver match actor definitions
4. Information sharing declarations name declared actors (comparing
   them with the actual message exchanges is planned, not implemented)
5. Institutional parameter range constraints (0 <= alpha, beta, lambda <= 1)
6. SoS-DSL static semantics, rules L-1 to M-3 (Appendix E §E.4)
7. Norms static semantics, rules N-1 to N-14 (Appendix F §F.7), when the
   file declares `norms: 0.1`
8. Agent governance static semantics, rules G-1 to G-19 (Appendix G §G.9),
   when the file declares `agents: 0.1` (which requires `norms: 0.1`)
9. Stochastic model static semantics, rules S-1 to S-15 (Appendix H §H.10),
   when the file declares `stochastic: 0.1`
10. Grounding static semantics, rules J-1 to J-9 (Appendix J §J.8), when the
   file declares `grounding: 0.1` (which requires `norms: 0.1`)
11. Amendment static semantics, rules K-1 to K-13 (Appendix K §K.6), when
   the file declares `amendment: 0.1`
12. Purpose static semantics, rules M-0 to M-13 (Appendix M §M.5), when the
   file declares `purpose: 0.1` (which requires `norms: 0.1`)
"""

from __future__ import annotations

import re

from dataclasses import dataclass, field

from .ast_nodes import (
    ActorDef,
    ActorRef,
    AuthorityBlock,
    BarrierStep,
    BinaryOp,
    Comprehension,
    ComputeStep,
    Conditional,
    ConditionalStep,
    ContractDef,
    DurationLiteral,
    Expression,
    FunctionCall,
    IncentivesBlock,
    InformationBlock,
    MemberAccess,
    MessageStep,
    NormDef,
    ParallelStep,
    QuantifiedExpr,
    ProtocolDef,
    RangeExpr,
    ResponsibilityGroup,
    SharingDef,
    SoSDefinition,
    SourceLocation,
    Step,
    UnaryOp,
    ViewDef,
)


# Appendix A §A.1: identifier = ( letter | "_" ) , { letter | digit | "_" }
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Appendix A §A.11 and Appendix E §E.3 (the same set as the expression grammar)
RESERVED_WORDS = frozenset({"AND", "OR", "NOT", "IN", "true", "false", "in", "exists"})
# Targets `cadl codegen` emits, and the simulator configs of `cadl sim-gen`
CODEGEN_TARGETS = ("python", "solidity", "opa", "unity-csharp",
                   "agent-rego", "agent-cedar")
SIM_TARGETS = ("unity", "go")
# Extensions this processor implements, with the versions it knows
KNOWN_EXTENSIONS = {"sos-dsl": ("0.1",), "norms": ("0.1",), "agents": ("0.1",),
                    "stochastic": ("0.1",), "games": ("0.1",),
                    "grounding": ("0.1",), "amendment": ("0.1",),
                    "purpose": ("0.1",)}


@dataclass
class TypeError:
    """A type checking error."""
    message: str
    loc: SourceLocation | None = None
    severity: str = "error"  # "error" or "warning"

    def __str__(self) -> str:
        loc_str = ""
        if self.loc:
            loc_str = f" at line {self.loc.line}, col {self.loc.column}"
        return f"[{self.severity.upper()}]{loc_str}: {self.message}"


@dataclass
class TypeCheckResult:
    """Result of type checking."""
    errors: list[TypeError] = field(default_factory=list)
    warnings: list[TypeError] = field(default_factory=list)
    # Informational diagnostics: they never make a file invalid.
    infos: list[TypeError] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0

    def add_error(self, message: str, loc: SourceLocation | None = None) -> None:
        self.errors.append(TypeError(message=message, loc=loc, severity="error"))

    def add_warning(self, message: str, loc: SourceLocation | None = None) -> None:
        self.warnings.append(TypeError(message=message, loc=loc, severity="warning"))

    def add_info(self, message: str, loc: SourceLocation | None = None) -> None:
        self.infos.append(TypeError(message=message, loc=loc, severity="info"))


def _content_kind(contract: ContractDef, norm) -> str:
    """The kind of the content of a norm as F.3 reads it: "event",
    "message" or "predicate"."""
    from .norms_eval import _IDENTIFIER_RE, _MESSAGE_EVENT_RE
    text = (norm.content or "").strip()
    events = {r.creates for r in contract.counts_as if r.creates}
    if text in events and _IDENTIFIER_RE.fullmatch(text):
        return "event"
    if "->" in text and _MESSAGE_EVENT_RE.match(text):
        return "message"
    return "predicate"


def _trigger_is_content(contract: ContractDef, norm, actors: dict | None = None) -> bool:
    """N-13 (best effort): whether every occurrence of the message-event
    trigger of a norm is also an occurrence of its content: a message
    event with the same name, arguments equal by value when the content
    has any, and actor references that match every actor those of the
    trigger match; or an institutional event that a `counts_as:` rule
    without `if:` creates from such a message. `actors` maps a set name to
    its integer bounds (lo, hi), or None for a symbolic bound."""
    from .agents import parse_message_event
    events = {r.creates for r in contract.counts_as if r.creates}
    if not norm.trigger or norm.trigger.strip() in events:
        return False
    try:
        trig = parse_message_event(norm.trigger)
    except Exception:
        return False
    if trig is None or trig.name is None:
        return False
    content = norm.content.strip()
    if content in events:
        whens = [r.when for r in contract.counts_as
                 if r.creates == content and not r.if_ and r.when]
    else:
        whens = [content]
    for text in whens:
        try:
            cont = parse_message_event(text)
        except Exception:
            continue
        if cont is not None and _covers(trig, cont, actors or {}):
            return True
    return False


def _covers(trig, cont, actors: dict) -> bool:
    if cont.name is None or trig.name != cont.name:
        return False
    if cont.has_args and _message_args(cont.text) != _message_args(trig.text):
        return False
    for t, c in ((trig.sender, cont.sender), (trig.receiver, cont.receiver)):
        if not _ref_covers(c, t, actors):
            return False
    return True


def _ref_covers(c: dict, t: dict, actors: dict) -> bool:
    """Whether the reference `c` matches every actor that `t` matches."""
    if c["name"] != t["name"]:
        return False
    if c["kind"] == "plain" or t["kind"] == "plain":
        return c["kind"] == t["kind"]
    if c["kind"] == "all":
        return True
    if c["kind"] == "var":
        return t["kind"] == "var" and c["var"] == t["var"]
    bounds = actors.get(t["name"])
    if t["kind"] == "index":
        lo = hi = t["index"]
    elif t["kind"] == "range":
        lo, hi = t["lo"], t["hi"]
    elif bounds is not None:            # A[i] or A[*]: the whole declared set
        lo, hi = bounds
    else:
        return False
    if c["kind"] == "index":
        return lo == hi == c["index"]
    return c["lo"] <= lo and hi <= c["hi"]


def _message_args(text: str):
    """The arguments of a message event: their values when they are
    literals (so `go(1)` equals `go(1.0)`), else their text."""
    raw = text.split(":", 1)[1] if ":" in text else ""
    try:
        from .parser import parse_expr
        call = parse_expr(raw.strip())
        if isinstance(call, FunctionCall) and call.kwargs:
            raise ValueError            # named arguments: compared as text
        if isinstance(call, FunctionCall):
            vals = []
            for a in call.args:
                v = getattr(a, "value", None)
                if v is None or isinstance(a, DurationLiteral):
                    raise ValueError
                vals.append(("b", v) if isinstance(v, bool) else ("v", v))
            return tuple(vals)
    except Exception:
        pass
    return re.sub(r"\s+", "", raw)


def _contract_predicates(contract: ContractDef) -> list:
    """(where, position, parsed predicate) of the predicates of a contract that the
    norms engine evaluates: the trigger:, until: and content: of the norms
    that are not message events, the when: and if: of the counts-as rules,
    and the assume: and guarantee: items (`where` "assume: item" with the
    position from 1; None for the others). Texts that are not predicates
    are left out."""
    from .ast_nodes import StringLiteral
    from .parser import parse_rule
    exprs = []
    for d in contract.norms:
        for key in ("trigger", "until", "content"):
            text = getattr(d, key)
            if text and "->" not in text:
                exprs.append((f"{key}: of norm '{d.id}'", None, text))
    for r in contract.counts_as:
        for key, text in (("when", r.when), ("if", r.if_)):
            if text and "->" not in text:
                exprs.append((f"{key}: of the counts_as rule creating '{r.creates}'",
                              None, text))
    for key in ("assume", "guarantee"):
        for pos, e in enumerate(getattr(contract, key), start=1):
            exprs.append((f"{key}: item", pos, e))
    out = []
    for where, pos, e in exprs:
        if isinstance(e, str):
            try:
                e = parse_rule(e)
            except Exception:
                continue
        elif isinstance(e, StringLiteral):
            try:
                e = parse_rule(e.value)
            except Exception:
                continue
        out.append((where, pos, e))
    return out


def _symbolic_bound_shadows(sos: SoSDefinition, contract: ContractDef) -> list:
    """(variable, where) of the quantifiers and comprehensions of a
    contract whose variable has the name of a symbolic bound of a
    declared set (N-14)."""
    names = set()
    for a in sos.actors:
        if isinstance(a.id.index, RangeExpr):
            for b in (a.id.index.start, a.id.index.end):
                if isinstance(b, str):
                    names.add(b)
    if not names:
        return []
    out = []

    def walk(node, where):
        if isinstance(node, (QuantifiedExpr, Comprehension)) and node.variable in names:
            out.append((node.variable, where))
        if isinstance(node, list):
            for x in node:
                walk(x, where)
        elif hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                if f != "loc":
                    walk(getattr(node, f), where)

    for where, _, e in _contract_predicates(contract):
        walk(e, where)
    return out


def _wildcard_notes(contract: ContractDef) -> list:
    """(where, note) of the wildcard and range references of the
    predicates of a contract whose reading may surprise (N-15)."""
    from .norms_eval import desugar_wildcards
    out = []
    for where, pos, e in _contract_predicates(contract):
        notes: list = []
        desugar_wildcards(e, notes)
        place = where if pos is None else f"{where} {pos}"
        # An aggregate argument with two groups is an error (N-16) in the
        # predicates of norms and counts_as rules; it is noted in the items.
        out += [(place, text) for kind, text in notes
                if not (kind == "aggregate" and pos is None)]
    return out


class TypeChecker:
    """Performs semantic validation on a CADL AST."""

    def __init__(self) -> None:
        self.result = TypeCheckResult()
        self.actor_names: set[str] = set()
        self.sos_actors: list = []
        self.contract_ids: set[str] = set()
        self.protocol_ids: set[str] = set()
        self.norms_declared = False
        # Agent governance extension: interpreted only when `agents: 0.1`
        # is declared together with `norms: 0.1` (G-1).
        self.agents_active = False
        self.tool_servers: dict[str, list[str]] = {}
        self.agent_kinds: dict[str, str] = {}

    def check(self, sos: SoSDefinition) -> TypeCheckResult:
        """Run all type checks on the SoS definition."""
        from .norms import norms_declared
        self.result = TypeCheckResult()
        self.norms_declared = norms_declared(sos)
        self._norms_sos = sos
        self._check_agents_declaration(sos)
        self._collect_definitions(sos)
        self._check_actors(sos)
        if self.agents_active:
            self._check_agent_actors(sos)
        self._check_contracts(sos)
        self._check_protocols(sos)
        self._check_transitions(sos)
        self._check_regime_bindings(sos)
        if self.norms_declared:
            self._check_duties_triggered_by_the_end(sos)
        self._check_algorithms(sos)
        self._check_metrics(sos)
        self._check_codegen(sos)
        self._check_extensions(sos)
        if self.norms_declared:
            self._check_temporal_elsewhere(sos)
            self._check_cross_conflicts(sos)
        if self.agents_active:
            self._check_ungoverned_tool_servers(sos)
        self._check_stochastic_model(sos)
        self._check_grounding(sos)
        self._check_amendment(sos)
        self._check_purpose(sos)
        return self.result

    # --- Purpose extension (Appendix M, M.5) ---

    def _check_purpose(self, sos: SoSDefinition) -> None:
        """Rules M-1 to M-13, when the file declares `purpose: 0.1` with
        `norms: 0.1`; one warning for an undeclared use of the keys (M-0)."""
        from .purpose import check
        add = {"error": self.result.add_error, "warning": self.result.add_warning,
               "info": self.result.add_info}
        for level, message in check(sos):
            add[level](message, sos.loc)

    # --- Amendment extension (Appendix K, K.6) ---

    def _check_amendment(self, sos: SoSDefinition) -> None:
        """Rules K-1 to K-12, when the file declares `amendment: 0.1`; one
        warning for an undeclared use of the keys (K-13)."""
        from .amendment import check
        add = {"error": self.result.add_error, "warning": self.result.add_warning,
               "info": self.result.add_info}
        for level, message in check(sos):
            add[level](message, sos.loc)

    # --- Grounding extension (Appendix J, J.8) ---

    def _check_grounding(self, sos: SoSDefinition) -> None:
        """Rules J-1 to J-9, when the file declares `grounding: 0.1` with
        `norms: 0.1`; one warning for an undeclared use of the keys (J.12)."""
        from .grounding import check
        add = {"error": self.result.add_error, "warning": self.result.add_warning,
               "info": self.result.add_info}
        for level, message in check(sos):
            add[level](message, sos.loc)

    # --- Stochastic model extension (Appendix H, H.10) ---

    def _check_stochastic_model(self, sos: SoSDefinition) -> None:
        """Rules S-1 to S-15 for `model:`, when the file declares
        `stochastic: 0.1`; otherwise one warning (H.15)."""
        from .stochastic import analyse, stochastic_declared
        from .games import games_declared
        if games_declared(sos) and not stochastic_declared(sos):
            self.result.add_error(
                "The file declares 'games: 0.1' without 'stochastic: 0.1'; the strategic "
                "model extension requires the stochastic model extension, and its keys "
                "are not interpreted (Appendix I, I-1)",
                sos.loc,
            )
        if sos.model is None:
            return
        if not stochastic_declared(sos):
            self.result.add_warning(
                "The file uses model:, which belongs to the stochastic extension, "
                "but does not declare 'stochastic: 0.1' under extensions:; it is an "
                "undeclared extension key, and is neither checked, lowered to the IR "
                "nor exported (Appendix H, H.15)",
                sos.loc,
            )
            return
        analysis = analyse(sos)
        for message in analysis.infos:
            self.result.add_info(message, sos.loc)
        for message in analysis.warnings:
            self.result.add_warning(message, sos.loc)
        for message in analysis.errors:
            self.result.add_error(message, sos.loc)

    def _collect_definitions(self, sos: SoSDefinition) -> None:
        """Collect all defined names for reference checking."""
        for actor in sos.actors:
            self.actor_names.add(actor.id.name)
            self._check_identifier(actor.id.name, "Actor ID", actor.loc)
        for contract in sos.contracts:
            self._check_identifier(contract.id, "Contract ID", contract.loc)
            if contract.id in self.contract_ids:
                self.result.add_error(
                    f"Duplicate contract ID: '{contract.id}'",
                    contract.loc,
                )
            self.contract_ids.add(contract.id)
        for protocol in sos.protocols:
            self._check_identifier(protocol.id, "Protocol ID", protocol.loc)
            if protocol.id in self.protocol_ids:
                self.result.add_error(
                    f"Duplicate protocol ID: '{protocol.id}'",
                    protocol.loc,
                )
            self.protocol_ids.add(protocol.id)

    def _check_actors(self, sos: SoSDefinition) -> None:
        """Check actor definitions for validity."""
        seen_names: set[str] = set()
        for actor in sos.actors:
            name = actor.id.name
            if name in seen_names:
                self.result.add_error(
                    f"Duplicate actor ID: '{name}'",
                    actor.loc,
                )
            seen_names.add(name)

            if actor.invalid_autonomy is not None:
                self.result.add_error(
                    f"Unknown autonomy '{actor.invalid_autonomy}' for actor "
                    f"'{name}'; expected one of low, medium, high",
                    actor.loc,
                )

            if not actor.role:
                self.result.add_warning(
                    f"Actor '{name}' has no role defined",
                    actor.loc,
                )

    # --- SoS-DSL extension (Appendix E, E.4) ---

    _MESSAGE_EVENT_RE = re.compile(r"^(.+?)\s*->\s*(.+?)\s*:\s*(.+)$")

    def _check_rule(self, text: str, where: str, loc) -> None:
        """A rule that is not a predicate of Appendix A / E.3 is kept as
        text by the generators; say so instead of passing it silently."""
        from .parser import parse_rule
        try:
            parse_rule(text)
        except Exception:
            self.result.add_warning(
                f"{where} is not a valid rule (Appendix E.3) and is kept as "
                f"text: {text}",
                loc,
            )

    def _check_event(self, text: str, where: str, loc) -> None:
        """`on:` holds a message event (A -> B : msg) or a rule."""
        from .parser import _parse_actor_ref_str, parse_expr
        m = self._MESSAGE_EVENT_RE.match(text.strip())
        if "->" in text and m:
            for part, role in ((m.group(1), "sender"), (m.group(2), "receiver")):
                self._check_actor_ref(
                    _parse_actor_ref_str(part.strip()), f"{where} ({role})"
                )
            try:
                parse_expr(m.group(3).strip())
            except Exception:
                self.result.add_warning(
                    f"{where} names a message that is not a function call or "
                    f"an identifier: {m.group(3).strip()}",
                    loc,
                )
        else:
            self._check_rule(text, where, loc)

    def _check_lifecycle(self, contract: ContractDef, ctx: str) -> None:
        lc = contract.lifecycle
        if lc is None:
            return
        states = set(lc.states)
        for state in lc.states:
            self._check_identifier(state, f"Lifecycle state of {ctx}", lc.loc)

        # L-1: initial and terminal states are declared states.
        if lc.initial is None:
            self.result.add_error(f"Lifecycle of {ctx} has no initial state", lc.loc)
        elif lc.initial not in states:
            self.result.add_error(
                f"Lifecycle initial state '{lc.initial}' of {ctx} is not listed "
                f"in states (L-1)", lc.loc,
            )
        for state in lc.terminal:
            if state not in states:
                self.result.add_error(
                    f"Lifecycle terminal state '{state}' of {ctx} is not listed "
                    f"in states (L-1)", lc.loc,
                )

        seen_ids: set[str] = set()
        for tr in lc.transitions:
            where = f"lifecycle transition '{tr.id}' of {ctx}"
            self._check_identifier(tr.id, f"Lifecycle transition ID of {ctx}", tr.loc)
            if tr.id and tr.id in seen_ids:
                self.result.add_error(f"Duplicate {where}", tr.loc)
            seen_ids.add(tr.id)

            # L-2: from and to are declared states.
            if not tr.from_states:
                self.result.add_error(f"The {where} has no 'from' state (L-2)", tr.loc)
            for state in tr.from_states:
                if state not in states:
                    self.result.add_error(
                        f"The {where} leaves '{state}', which is not listed in "
                        f"states (L-2)", tr.loc,
                    )
            if tr.to_state not in states:
                self.result.add_error(
                    f"The {where} enters '{tr.to_state}', which is not listed in "
                    f"states (L-2)", tr.loc,
                )

            # E.3: a deadline is a duration literal (an integer with ms, s,
            # min, h or d). One that cannot be read would be lost from the IR.
            if tr.invalid_deadline is not None:
                self.result.add_error(
                    f"The {where} has deadline '{tr.invalid_deadline}', which is "
                    f"not a duration: {self._how_to_write(tr.invalid_deadline)}",
                    tr.loc,
                )

            # L-4: a deadline should say what happens when it is missed.
            if tr.deadline_ms is not None and tr.on_violation is None:
                self.result.add_warning(
                    f"The {where} has a deadline but no on_violation block (L-4)",
                    tr.loc,
                )

            # L-5: on_violation.transition names a declared state.
            target = tr.on_violation.transition if tr.on_violation else None
            if target is not None and target not in states:
                self.result.add_error(
                    f"on_violation.transition '{target}' of the {where} is not a "
                    f"state listed in states (L-5); it names the target state, "
                    f"not a transition id", tr.loc,
                )

            if tr.on:
                self._check_event(tr.on, f"'on' of the {where}", tr.loc)
            if tr.when:
                self._check_rule(tr.when, f"'when' of the {where}", tr.loc)

        # L-3: a terminal state exists and one can be reached.
        if not lc.terminal:
            self.result.add_error(
                f"Lifecycle of {ctx} lists no terminal state (L-3)", lc.loc
            )
        elif lc.initial in states and not (
            self._reachable_states(contract) & set(lc.terminal)
        ):
            self.result.add_error(
                f"No terminal state of the lifecycle of {ctx} is reachable from "
                f"the initial state '{lc.initial}' (L-3)", lc.loc,
            )

    @staticmethod
    def _reachable_states(contract: ContractDef) -> set[str]:
        """States an instance can be in: those reached by transitions and
        deadline violations, and the targets of monitors, which force a
        move from whatever state the instance is in."""
        lc = contract.lifecycle
        edges: dict[str, set[str]] = {}
        for tr in lc.transitions:
            targets = {tr.to_state}
            if tr.on_violation and tr.on_violation.transition:
                targets.add(tr.on_violation.transition)
            for state in tr.from_states:
                edges.setdefault(state, set()).update(targets)
        forced = {
            mon.on_match.transition for mon in contract.monitors
            if mon.on_match and mon.on_match.transition
        }
        reached = {lc.initial} | forced
        frontier = list(reached)
        while frontier:
            for nxt in edges.get(frontier.pop(), ()):
                if nxt not in reached:
                    reached.add(nxt)
                    frontier.append(nxt)
        return reached

    _OBSERVE_RESERVED = ("time", "state")

    def _check_monitors(self, contract: ContractDef, ctx: str) -> None:
        from .parser import parse_expr
        states = set(contract.lifecycle.states) if contract.lifecycle else set()
        seen_ids: set[str] = set()
        for mon in contract.monitors:
            where = f"monitor '{mon.id}' of {ctx}"
            self._check_identifier(mon.id, f"Monitor ID of {ctx}", mon.loc)
            if mon.id and mon.id in seen_ids:
                self.result.add_error(f"Duplicate {where}", mon.loc)
            seen_ids.add(mon.id)

            # E.3: sampling is `event` or `periodic(<duration>)`.
            if mon.sampling is not None and mon.sampling.invalid is not None:
                self.result.add_error(
                    f"The {where} has sampling '{mon.sampling.invalid}', which is "
                    f"neither 'event' nor 'periodic(<duration>)' (for example "
                    f"periodic(500ms)){self._deadline_hint(mon.sampling.invalid)}; the "
                    f"mapping form needs {{kind: periodic, period_ms: <non-negative "
                    f"integer>}}",
                    mon.loc,
                )

            # M-1: an observation is an attribute of a declared actor, a
            # message name, or one of the reserved identifiers. A bare
            # identifier cannot be told from a message name and is accepted.
            for entry in mon.observe:
                if entry in self._OBSERVE_RESERVED:
                    continue
                try:
                    expr = parse_expr(entry)
                except Exception:
                    expr = None
                if isinstance(expr, MemberAccess):
                    if expr.obj.name not in self.actor_names:
                        self.result.add_error(
                            f"The {where} observes '{entry}', but "
                            f"'{expr.obj.name}' is not a declared actor (M-1)",
                            mon.loc,
                        )
                elif not (isinstance(expr, ActorRef) and expr.index is None):
                    self.result.add_error(
                        f"The {where} observes '{entry}', which is neither an "
                        f"attribute of an actor nor a name (M-1)",
                        mon.loc,
                    )

            if mon.rule:
                self._check_rule(mon.rule, f"'rule' of the {where}", mon.loc)
            else:
                self.result.add_error(f"The {where} has no rule", mon.loc)

            if mon.on_match:
                # M-2: the label is an identifier; it need not be declared.
                if mon.on_match.violation:
                    self._check_identifier(
                        str(mon.on_match.violation),
                        f"Violation label of the {where}", mon.loc,
                    )
                # M-3: on_match.transition names a state of this contract.
                target = mon.on_match.transition
                if target is not None and target not in states:
                    self.result.add_error(
                        f"on_match.transition '{target}' of the {where} is not a "
                        f"state of the lifecycle of this contract (M-3); it names "
                        f"the target state, not a transition id", mon.loc,
                    )

    # --- Norms extension (Appendix F, F.7) ---

    _TEMPORAL_SIGNATURES = {
        "within": "within(d, p)",
        "throughout": "throughout(d, p)",
        "until": "until(p, q, d)",
    }

    def _check_temporal_call(self, call: FunctionCall, where: str, loc) -> None:
        """N-10: the arguments of F.4, with a duration literal greater than zero."""
        from .norms import TEMPORAL_OPERATORS
        arity, dpos = TEMPORAL_OPERATORS[call.name]
        sig = self._TEMPORAL_SIGNATURES[call.name]
        if len(call.args) != arity:
            self.result.add_error(
                f"{where}: '{call.name}' takes {arity} arguments, {sig}, but is "
                f"given {len(call.args)} (N-10)", loc,
            )
            return
        duration = call.args[dpos]
        if not isinstance(duration, DurationLiteral):
            self.result.add_error(
                f"{where}: the duration of '{call.name}' must be a duration "
                f"literal such as 300s, as in {sig} (N-10)", loc,
            )
        elif duration.value <= 0:
            self.result.add_error(
                f"{where}: the duration of '{call.name}' must be greater than "
                f"zero, got {duration.value}{duration.unit} (N-10)", loc,
            )
        for i, arg in enumerate(call.args):
            if i != dpos and isinstance(arg, Comprehension):
                self.result.add_error(
                    f"{where}: argument {i + 1} of '{call.name}' must be a "
                    f"predicate, as in {sig} (N-10)", loc,
                )

    def _check_tpredicate(self, text: str, where: str, loc) -> None:
        """A predicate in which the temporal operators of F.4 may appear
        (the content of a norm). As in a rule, `x IN [a, b]` is allowed (F.3)."""
        from .norms import has_temporal_text, temporal_calls
        from .norms_eval import syntax_hint
        from .parser import parse_rule
        try:
            expr = parse_rule(text)
        except Exception:
            hint = syntax_hint(text)
            hint = f" ({hint})" if hint else ""
            if has_temporal_text(text):
                self.result.add_error(
                    f"{where} uses a temporal operator but is not a predicate "
                    f"(Appendix A.10){hint}; write within(d, p), throughout(d, p) or "
                    f"until(p, q, d) with a duration literal d (N-10, N-16): {text}",
                    loc,
                )
            else:
                self._not_a_predicate(text, where, loc)
            return
        before = len(self.result.errors)
        for call in temporal_calls(expr):
            self._check_temporal_call(call, where, loc)
        if len(self.result.errors) == before:
            self._check_evaluable(expr, text, where, loc, temporal=True)

    def _declared_actors(self) -> dict | None:
        from .norms_eval import declared_actors
        sos = getattr(self, "_norms_sos", None)
        return declared_actors(sos) if sos is not None else None

    @staticmethod
    def _how_to_write(text) -> str:
        """The advice for a duration field that is not a duration: the same
        for every field (deadlines, timeouts, periods)."""
        from .norms_eval import duration_hint
        return duration_hint(str(text)) or (
            "write an integer followed by ms, s, min, h or d (for example 5s)")

    @staticmethod
    def _deadline_hint(text) -> str:
        from .norms_eval import duration_hint
        hint = duration_hint(str(text))
        return f"; {hint}" if hint else ""

    def _not_a_predicate(self, text: str, where: str, loc) -> None:
        """N-16: a trigger, until, content, when or if that is neither a
        message event nor an institutional event must be a predicate."""
        from .norms_eval import syntax_hint
        hint = syntax_hint(text)
        hint = f" ({hint})" if hint else ""
        self.result.add_error(
            f"{where} is not a message event, an institutional event or a "
            f"predicate of Appendix A.10{hint}, so the norm or rule could never "
            f"be evaluated (N-16): {text}", loc,
        )

    def _check_evaluable(self, expr, text: str, where: str, loc, temporal: bool) -> None:
        """N-16: a predicate of a norm, a counts_as rule or a delegation
        uses only what F.4 and F.5 give a meaning: no other function, a
        quantifier or comprehension over a set or a range, an aggregate
        argument that refers to one set, numbers in the exact range."""
        from .norms_eval import _Evaluator, desugar_wildcards
        try:
            reason = _Evaluator.unsupported(desugar_wildcards(expr), temporal, None,
                                            self._declared_actors())
        except Exception as e:     # pragma: no cover - an error of the checker
            reason = f"{type(e).__name__}: {e}"
        if reason:
            self.result.add_error(
                f"{where} cannot be evaluated: {reason} (N-16): {text}", loc,
            )

    def _check_no_temporal(self, text, where: str, loc, as_rule: bool = True) -> None:
        """N-10: no temporal operator outside the places F.4 allows (the
        assume / guarantee items of a contract and the content of a norm).
        `text` is a predicate as written or an already parsed expression."""
        from .ast_nodes import StringLiteral
        from .norms import has_temporal_text, temporal_calls
        from .parser import parse_expr, parse_rule
        if not isinstance(text, str):
            expr = text
            text = expr.value if isinstance(expr, StringLiteral) else None
            if text is None:
                from .unparse import expr_to_source
                text = expr_to_source(expr)
                found = next(temporal_calls(expr), None) is not None
            else:
                found = has_temporal_text(text)
        else:
            try:
                expr = (parse_rule if as_rule else parse_expr)(text)
                found = next(temporal_calls(expr), None) is not None
            except Exception:
                found = has_temporal_text(text)
        if found:
            self.result.add_error(
                f"{where} uses a temporal operator (within, throughout, until), "
                f"which norms 0.1 allows only in assume:, guarantee: and the "
                f"content: of a norm (N-10): {text}", loc,
            )

    def _check_temporal_placement(self, contract: ContractDef, ctx: str) -> None:
        """N-10 for the predicates of the core contract and of Appendix E."""
        for key, items in (("assume", contract.assume), ("guarantee", contract.guarantee)):
            for expr in items:
                self._check_contract_item_temporal(expr, f"An item of {key} of {ctx}", contract.loc)
        if contract.lifecycle:
            for tr in contract.lifecycle.transitions:
                where = f"lifecycle transition '{tr.id}' of {ctx}"
                if tr.on and not ("->" in tr.on and self._MESSAGE_EVENT_RE.match(tr.on.strip())):
                    self._check_no_temporal(tr.on, f"'on' of the {where}", tr.loc, True)
                if tr.when:
                    self._check_no_temporal(tr.when, f"'when' of the {where}", tr.loc, True)
        for mon in contract.monitors:
            if mon.rule:
                self._check_no_temporal(
                    mon.rule, f"'rule' of the monitor '{mon.id}' of {ctx}", mon.loc, True
                )

    def _check_temporal_elsewhere(self, sos: SoSDefinition) -> None:
        """N-10 for the predicates outside contracts: transition conditions
        and safety invariants, metric formulas, verification expressions and
        protocol conditions (F.4)."""
        for t in sos.transitions:
            where = f"transition {t.from_regime}->{t.to_regime}"
            for key in ("condition", "safety_invariant"):
                text = getattr(t, key)
                if isinstance(text, str) and text:
                    self._check_no_temporal(text, f"'{key}' of the {where}", t.loc, False)
        for m in sos.metrics:
            if isinstance(m.formula, str) and m.formula:
                self._check_no_temporal(m.formula, f"'formula' of metric '{m.id}'", m.loc, False)
        for v in sos.verifications:
            if v.expr:
                self._check_no_temporal(v.expr, f"'expr' of verification '{v.id}'", v.loc, False)
        for proto in sos.protocols:
            ctx = f"protocol '{proto.id}'"
            for key in ("precondition", "postcondition", "safety_invariant"):
                text = getattr(proto, key)
                if isinstance(text, str) and text:
                    self._check_no_temporal(text, f"'{key}' of {ctx}", proto.loc, False)
            if proto.rollback and isinstance(proto.rollback.condition, str) and proto.rollback.condition:
                self._check_no_temporal(
                    proto.rollback.condition, f"'rollback.condition' of {ctx}", proto.loc, False
                )
            self._check_steps_no_temporal(proto.steps, ctx, proto.loc)

    def _check_steps_no_temporal(self, steps, ctx: str, loc) -> None:
        for step in steps:
            if isinstance(step, ConditionalStep):
                self._check_no_temporal(step.condition, f"a step condition of {ctx}", loc)
                self._check_steps_no_temporal(step.then_steps, ctx, loc)
                self._check_steps_no_temporal(step.else_steps, ctx, loc)
            elif isinstance(step, BarrierStep):
                self._check_no_temporal(step.condition, f"a barrier condition of {ctx}", loc)
            elif isinstance(step, ParallelStep):
                self._check_steps_no_temporal(step.steps, ctx, loc)

    def _check_contract_item_temporal(self, expr: Expression, where: str, loc) -> None:
        from .ast_nodes import StringLiteral
        from .norms import has_temporal_text, temporal_calls
        if isinstance(expr, StringLiteral):
            # Not a predicate of A.10: kept as an opaque item.
            if has_temporal_text(expr.value):
                from .norms_eval import syntax_hint
                hint = syntax_hint(expr.value)
                self.result.add_error(
                    f"{where} uses a temporal operator but is not a predicate "
                    f"(Appendix A.10){f' ({hint})' if hint else ''}; write within(d, p), "
                    f"throughout(d, p) or until(p, q, d) with a duration literal d "
                    f"(N-10): {expr.value}",
                    loc,
                )
            return
        for call in temporal_calls(expr):
            self._check_temporal_call(call, where, loc)

    def _norm_term_kind(self, text: str, events: set[str]) -> str:
        """How a trigger, until, content or when is read (F.3, N-8):
        "event", "message" or "predicate"."""
        t = text.strip()
        if t in events and _IDENTIFIER_RE.fullmatch(t) and t not in RESERVED_WORDS:
            return "event"
        if "->" in t and self._MESSAGE_EVENT_RE.match(t):
            return "message"
        return "predicate"

    def _check_norm_message(self, text: str, where: str, loc) -> str:
        """N-9: the sender and the receiver of a message event are declared
        actors. Returns the sender as written in canonical form."""
        from .parser import _parse_actor_ref_str, parse_expr
        from .unparse import actor_ref_to_source
        m = self._MESSAGE_EVENT_RE.match(text.strip())
        sender = _parse_actor_ref_str(m.group(1).strip())
        receiver = _parse_actor_ref_str(m.group(2).strip())
        for ref, role in ((sender, "sender"), (receiver, "receiver")):
            if ref.name not in self.actor_names:
                self.result.add_error(
                    f"The {role} '{actor_ref_to_source(ref)}' of the message event "
                    f"in {where} is not a declared actor (N-9)", loc,
                )
        from .ast_nodes import FunctionCall
        from .norms_eval import _Evaluator, syntax_hint
        message = m.group(3).strip()
        try:
            msg = parse_expr(message)
        except Exception:
            msg = None
        if not isinstance(msg, (FunctionCall, ActorRef)) or (
                isinstance(msg, ActorRef) and msg.index is not None):
            hint = syntax_hint(message)
            self.result.add_error(
                f"{where} names a message that is not a name or a call "
                f"name(args) (E.3){f' ({hint})' if hint else ''}, so it never "
                f"occurs (N-16): {message}", loc,
            )
        else:
            for arg in list(getattr(msg, "args", None) or []) + list(
                    (getattr(msg, "kwargs", None) or {}).values()):
                reason = _Evaluator.unsupported(arg, False, None, self._declared_actors())
                if reason:
                    self.result.add_error(
                        f"An argument of the message of {where} cannot be "
                        f"evaluated: {reason} (N-16): {message}", loc,
                    )
                    break
        return actor_ref_to_source(sender)

    def _check_norm_term(
        self, text: str, where: str, loc, events: set[str], norm_ids: set[str],
        temporal: bool = False,
    ) -> tuple[str, str | None]:
        """Check a trigger, until, content or when. Returns its kind and,
        for a message event, the sender. Temporal operators are allowed only
        when `temporal` is set (the content of a norm, F.4)."""
        kind = self._norm_term_kind(text, events)
        if kind == "message":
            return kind, self._check_norm_message(text, where, loc)
        if kind == "predicate":
            t = text.strip()
            # N-8: a whole identifier that is not an institutional event but
            # the id of a norm is probably a mistake.
            if t in norm_ids:
                self.result.add_warning(
                    f"{where} is '{t}', the id of a norm; it is read as a state "
                    f"variable, since it is not an institutional event of a "
                    f"counts_as: rule (N-8)", loc,
                )
            if temporal:
                self._check_tpredicate(text, where, loc)
            else:
                self._check_predicate_text(text, where, loc)
        return kind, None

    def _check_predicate_text(self, text: str, where: str, loc) -> None:
        """A predicate of a norm event or a counts_as rule: no temporal
        operator (N-10), and a predicate that can be evaluated (N-16)."""
        from .parser import parse_rule
        before = len(self.result.errors)
        self._check_no_temporal(text, where, loc)
        try:
            expr = parse_rule(text)
        except Exception:
            if len(self.result.errors) == before:
                self._not_a_predicate(text, where, loc)
            return
        if len(self.result.errors) == before:
            self._check_evaluable(expr, text, where, loc, temporal=False)

    def _check_norms(self, contract: ContractDef, ctx: str) -> None:
        from .norms import NORM_KINDS
        from .parser import _parse_actor_ref_str
        from .unparse import actor_ref_to_source

        norms_by_id: dict[str, NormDef] = {}
        norm_ids = {n.id for n in contract.norms if n.id}
        events = {r.creates for r in contract.counts_as if r.creates}
        # Events that some rule creates from a predicate rather than a message
        message_events_only = {
            r.creates for r in contract.counts_as
            if r.creates and self._norm_term_kind(r.when, set()) == "message"
        } - {
            r.creates for r in contract.counts_as
            if r.creates and self._norm_term_kind(r.when, set()) != "message"
        }
        states = set(contract.lifecycle.states) if contract.lifecycle else set()
        party_names = {p.name for p in contract.parties}

        # N-1: norm ids are identifiers, unique within the contract.
        for norm in contract.norms:
            if not norm.id:
                self.result.add_error(f"A norm of {ctx} has no id (N-1)", norm.loc)
                continue
            self._check_identifier(norm.id, f"Norm ID of {ctx}", norm.loc, rule="N-1")
            if norm.id in norms_by_id:
                self.result.add_error(f"Duplicate norm '{norm.id}' of {ctx} (N-1)", norm.loc)
            else:
                norms_by_id[norm.id] = norm

        # counts_as: rules; N-1 for the institutional event names.
        for rule in contract.counts_as:
            name = rule.creates
            where = f"the counts_as rule for '{name}' of {ctx}" if name else f"a counts_as rule of {ctx}"
            if not name:
                self.result.add_error(
                    f"A counts_as rule of {ctx} names no institutional event "
                    f"(creates:) (N-1)", rule.loc,
                )
            else:
                self._check_identifier(
                    name, f"Institutional event of {ctx}", rule.loc, rule="N-1"
                )
                if name in norm_ids:
                    self.result.add_error(
                        f"Institutional event '{name}' of {ctx} has the same name as "
                        f"a norm of the contract (N-1)", rule.loc,
                    )
            if not rule.when:
                self.result.add_error(f"{where[0].upper()}{where[1:]} has no 'when' (F.3)", rule.loc)
            else:
                # `when:` is a message event or a predicate, never an event name;
                # N-8 concerns trigger, until and content only.
                self._check_norm_term(rule.when, f"'when' of {where}", rule.loc, set(), set())
            if rule.if_:
                self._check_predicate_text(rule.if_, f"'if' of {where}", rule.loc)

        for norm in contract.norms:
            where = f"norm '{norm.id}' of {ctx}"
            kind = norm.kind
            # N-2: the kind is one of the four.
            if kind not in NORM_KINDS:
                self.result.add_error(
                    f"The {where} has kind '{kind}'; expected one of "
                    f"{', '.join(NORM_KINDS)} (N-2)" if kind else
                    f"The {where} has no kind; expected one of "
                    f"{', '.join(NORM_KINDS)} (N-2)", norm.loc,
                )

            # N-3: bearer and counterparty are declared actors, and should
            # be parties of the contract.
            if not norm.bearer:
                self.result.add_error(f"The {where} has no bearer (N-3)", norm.loc)
            for role, text in (("bearer", norm.bearer), ("counterparty", norm.counterparty)):
                if not text:
                    continue
                ref = _parse_actor_ref_str(text)
                if ref.name not in self.actor_names:
                    self.result.add_error(
                        f"The {role} '{text}' of the {where} is not a declared "
                        f"actor (N-3)", norm.loc,
                    )
                elif ref.index == "*" or isinstance(ref.index, RangeExpr):
                    # One actor per norm instance: no wildcard, no range.
                    self.result.add_error(
                        f"The {role} '{text}' of the {where} is a wildcard or a "
                        f"range; name one actor, without an index or with an "
                        f"index the contract instance binds, such as "
                        f"{ref.name}[i] (N-3)", norm.loc,
                    )
                elif ref.name not in party_names:
                    self.result.add_warning(
                        f"The {role} '{text}' of the {where} is not a party of "
                        f"the contract (N-3)", norm.loc,
                    )

            # N-4: a deadline is a duration; a deadline belongs to obligations,
            # prohibitions and permissions, on_violation to obligations and
            # prohibitions.
            if norm.invalid_deadline is not None:
                self.result.add_error(
                    f"The {where} has deadline '{norm.invalid_deadline}', which is "
                    f"not a duration: {self._how_to_write(norm.invalid_deadline)} (N-4)",
                    norm.loc,
                )
            if kind in ("permission", "power"):
                if kind == "power" and (norm.deadline_ms is not None
                                        or norm.invalid_deadline is not None):
                    self.result.add_error(
                        f"The {where} is a {kind} and cannot have a deadline (N-4)",
                        norm.loc,
                    )
                if norm.on_violation is not None:
                    self.result.add_error(
                        f"The {where} is a {kind} and cannot have on_violation (N-4)",
                        norm.loc,
                    )

            # N-20: `limit:` is an integer of at least 1, of a permission or
            # a prohibition whose content is a message or institutional event.
            if norm.invalid_limit is not None:
                self.result.add_error(
                    f"The {where} has limit '{norm.invalid_limit}', which is not an "
                    f"integer of at least 1 (N-20)", norm.loc)
            elif norm.limit is not None:
                if kind not in ("permission", "prohibition"):
                    self.result.add_error(
                        f"The {where} is a {kind} and cannot have a limit (N-20)", norm.loc)
                elif _content_kind(contract, norm) == "predicate":
                    self.result.add_error(
                        f"The {where} has a limit, so its content must be a message "
                        f"event or an institutional event, not a predicate (N-20)", norm.loc)

            # N-5: effects belong to powers; a power has at least one.
            if norm.effects is not None and kind in NORM_KINDS and kind != "power":
                self.result.add_error(
                    f"The {where} is a {kind}; only a power can have effects (N-5)",
                    norm.loc,
                )
            if kind == "power":
                eff = norm.effects
                targets = (
                    eff.activate + eff.suspend + eff.resume + eff.discharge
                    if eff else []
                )
                if not targets:
                    self.result.add_error(
                        f"The {where} is a power without effects; give at least one "
                        f"of activate, suspend, resume, discharge (N-5)", norm.loc,
                    )
            if norm.effects is not None:
                eff = norm.effects
                # N-5: the period of a suspension (docs/design/suspend-period.md)
                # and the keys of effects:.
                for key in eff.unknown_keys:
                    self.result.add_error(
                        f"effects of the {where} has the key '{key}'; the keys are "
                        f"activate, suspend, resume, discharge and for (N-5)", norm.loc,
                    )
                if eff.invalid_for is not None:
                    self.result.add_error(
                        f"effects.for of the {where} is '{eff.invalid_for}', which is not "
                        f"a positive duration; write it as 500ms, 30s, 15min or 72h, or "
                        f"as a positive whole number of seconds (N-5)", norm.loc,
                    )
                if ((eff.suspend_for_ms is not None or eff.invalid_for is not None)
                        and not eff.suspend):
                    self.result.add_error(
                        f"effects.for of the {where} gives the period of a suspension, "
                        f"but the power suspends no norm (effects.suspend) (N-5)", norm.loc,
                    )
                for effect, names in (("activate", eff.activate), ("suspend", eff.suspend),
                                      ("resume", eff.resume), ("discharge", eff.discharge)):
                    for name in names:
                        if name == norm.id:
                            self.result.add_error(
                                f"effects.{effect} of the {where} names the power "
                                f"itself (N-5)", norm.loc,
                            )
                        elif name not in norm_ids:
                            self.result.add_error(
                                f"effects.{effect} of the {where} names '{name}', "
                                f"which is not a norm of {ctx} (N-5)", norm.loc,
                            )

            if norm.on_violation is not None:
                ov = norm.on_violation
                # N-6: a reparation is an obligation or prohibition without
                # a trigger of its own.
                if ov.reparation is not None:
                    rep = norms_by_id.get(ov.reparation)
                    if rep is None:
                        self.result.add_error(
                            f"on_violation.reparation '{ov.reparation}' of the {where} "
                            f"is not a norm of {ctx} (N-6)", norm.loc,
                        )
                    else:
                        if rep.kind not in ("obligation", "prohibition"):
                            self.result.add_error(
                                f"on_violation.reparation '{ov.reparation}' of the "
                                f"{where} is a {rep.kind or 'norm without kind'}; it must "
                                f"be an obligation or a prohibition (N-6)", norm.loc,
                            )
                        if rep.trigger is not None:
                            self.result.add_error(
                                f"on_violation.reparation '{ov.reparation}' of the "
                                f"{where} has a trigger; a reparation is activated "
                                f"only by the violation (N-6)", norm.loc,
                            )
                # N-7: the transition names a lifecycle state.
                if ov.transition is not None:
                    if contract.lifecycle is None:
                        self.result.add_error(
                            f"on_violation.transition '{ov.transition}' of the {where} "
                            f"needs a lifecycle: in {ctx} (N-7)", norm.loc,
                        )
                    elif ov.transition not in states:
                        self.result.add_error(
                            f"on_violation.transition '{ov.transition}' of the {where} "
                            f"is not a state listed in lifecycle.states (N-7)", norm.loc,
                        )

            # Events and content (N-8, N-9, N-10).
            for key in ("trigger", "until"):
                text = getattr(norm, key)
                if text is not None:
                    self._check_norm_term(text, f"'{key}' of the {where}", norm.loc,
                                          events, norm_ids)
            if not norm.content:
                self.result.add_error(f"The {where} has no content (F.3)", norm.loc)
            else:
                term, sender = self._check_norm_term(
                    norm.content, f"'content' of the {where}", norm.loc, events,
                    norm_ids, temporal=True,
                )
                bearer = (
                    actor_ref_to_source(_parse_actor_ref_str(norm.bearer))
                    if norm.bearer else ""
                )
                # N-9: a power is exercised by an institutional event created
                # from a message event, or by a message its bearer sends.
                if kind == "power":
                    if term == "predicate":
                        self.result.add_error(
                            f"The content of the {where} must be an institutional "
                            f"event of {ctx} or a message event sent by its bearer, "
                            f"not '{norm.content}' (N-9)", norm.loc,
                        )
                    elif term == "event" and norm.content.strip() not in message_events_only:
                        self.result.add_error(
                            f"The content of the {where} is the institutional event "
                            f"'{norm.content.strip()}', which a counts_as rule creates "
                            f"from a predicate; a power is exercised by an event "
                            f"created from a message event (N-9)", norm.loc,
                        )
                    elif term == "message" and sender != bearer:
                        self.result.add_error(
                            f"The content of the {where} is a message sent by "
                            f"'{sender}', not by its bearer '{norm.bearer}' (N-9)",
                            norm.loc,
                        )
                # N-9 (SHOULD): the bearer sends the message it is bound to send
                # or not to send.
                elif (kind in ("obligation", "prohibition") and term == "message"
                      and bearer and sender != bearer):
                    self.result.add_warning(
                        f"The content of the {where} is a message sent by "
                        f"'{sender}', not by its bearer '{norm.bearer}' (N-9)",
                        norm.loc,
                    )

            # N-11: transform names an identifier; other values are not of F.3.
            if norm.invalid_on_amendment is not None:
                self.result.add_error(
                    f"The {where} has on_amendment '{norm.invalid_on_amendment}'; "
                    f"expected carry_over, discharge or {{transform: <norm id>}} (F.3)",
                    norm.loc,
                )
            elif norm.on_amendment == "transform":
                if norm.transform_to is None:
                    self.result.add_error(
                        f"on_amendment.transform of the {where} names no norm (N-11)",
                        norm.loc,
                    )
                else:
                    self._check_identifier(
                        norm.transform_to, f"on_amendment.transform of the {where}",
                        norm.loc, rule="N-11",
                    )

        # N-6: following reparation from a norm never leads back to it.
        reported: set[frozenset] = set()
        for start in norms_by_id:
            path = [start]
            cur = start
            while True:
                ov = norms_by_id[cur].on_violation
                nxt = ov.reparation if ov else None
                if nxt is None or nxt not in norms_by_id:
                    break
                if nxt == start:
                    cycle = frozenset(path)
                    if cycle not in reported:
                        reported.add(cycle)
                        self.result.add_error(
                            f"The reparations of {ctx} form a cycle: "
                            f"{' -> '.join(path + [start])} (N-6)",
                            norms_by_id[start].loc,
                        )
                    break
                if nxt in path:
                    break  # a cycle that does not pass through start
                path.append(nxt)
                cur = nxt

        # N-12: a permission and a prohibition of the same bearer and content
        # (not one with limit:, which counts the acts the permission allows).
        for perm in contract.norms:
            if perm.kind != "permission":
                continue
            for proh in contract.norms:
                # a prohibition with limit: bounds the permission on purpose
                if (proh.kind == "prohibition" and proh.limit is None
                        and perm.bearer == proh.bearer
                        and perm.content.strip() == proh.content.strip()):
                    self.result.add_warning(
                        f"The permission '{perm.id}' and the prohibition "
                        f"'{proh.id}' of {ctx} have the same bearer and content, so "
                        f"the two conflict (N-12)",
                        perm.loc,
                    )

        # N-13: a prohibition that its own trigger violates.
        sos = getattr(self, "_norms_sos", None)
        bounds = {}
        for a in (sos.actors if sos is not None else []):
            idx = a.id.index
            if isinstance(idx, RangeExpr) and isinstance(idx.start, int) \
                    and isinstance(idx.end, int):
                bounds[a.id.name] = (idx.start, idx.end)
        for proh in contract.norms:
            if (proh.kind == "prohibition" and proh.limit is None
                    and _trigger_is_content(contract, proh, bounds)):
                self.result.add_warning(
                    f"The trigger: of the prohibition '{proh.id}' of {ctx} is also an "
                    f"occurrence of its content:, so the prohibition is violated at the "
                    f"observation that activates it (N-13)",
                    proh.loc,
                )

        # N-14: a variable that has the name of a symbolic bound.
        if sos is not None:
            for var, where in _symbolic_bound_shadows(sos, contract):
                self.result.add_warning(
                    f"The variable '{var}' of a quantifier or comprehension in the {where} "
                    f"of {ctx} has the name of a symbolic bound of a declared set; the "
                    f"bound keeps its own value inside the quantifier (N-14)",
                    contract.loc,
                )

        # N-15: wildcard and range references whose reading may surprise.
        for where, note in _wildcard_notes(contract):
            self.result.add_warning(
                f"The {where} of {ctx} has {note} (N-15)", contract.loc,
            )

        self._check_norm_reach(contract, ctx, sos, events)

    def _check_cross_conflicts(self, sos: SoSDefinition) -> None:
        """N-12 across contracts: a permission of one contract and a
        prohibition of another with the same bearer and content, in
        contracts that some regime has in force together (every pair, in
        a file without regimes)."""
        from .regimes import checked, co_active
        bindings = checked(sos)
        contracts = [c for c in sos.contracts if c.norms]
        for a in contracts:
            for b in contracts:
                if a is b:
                    continue
                if bindings is not None and not co_active(bindings, a.id, b.id):
                    continue
                for perm in a.norms:
                    if perm.kind != "permission" or not perm.content:
                        continue
                    for proh in b.norms:
                        if (proh.kind == "prohibition" and proh.content
                                and " ".join(perm.bearer.split()) == " ".join(proh.bearer.split())
                                and " ".join(perm.content.split()) == " ".join(proh.content.split())):
                            self.result.add_warning(
                                f"The permission '{perm.id}' of contract '{a.id}' and the "
                                f"prohibition '{proh.id}' of contract '{b.id}' have the same "
                                f"bearer and content, and the two contracts can be in force "
                                f"together, so the two may conflict (N-12)", perm.loc,
                            )

    def _check_norm_reach(self, contract: ContractDef, ctx: str, sos, events: set) -> None:
        """N-17 to N-19 (warnings): norms that a run may leave without the
        verdict their author expects.

        N-17: an obligation or a prohibition with `deadline:` in a contract
        that some regime does not have in force; its deadline stops while
        the contract is out of force (F.5, "Contracts not in force").
        Also N-17: such a norm that a power suspends and no power resumes.
        N-18: an obligation with `deadline:` in a contract whose lifecycle
        reaches a terminal state, from the initial state, without the
        message of its content, when another obligation with a shorter
        deadline has as content the `on:` of a transition into a terminal
        state: the instance is expected to end before the longer deadline,
        and its end settles the obligation as `discharged` (F.5, item 6).
        Also N-18: an obligation with `deadline:` in a contract where the
        violation of another norm moves the instance to a terminal state
        (`on_violation.transition`), which settles it in the same way.
        N-19: a power whose content is an institutional event that only
        counts_as rules with a message from another actor create; the act
        is performed by that sender, not by the bearer, so the power is
        never exercised (F.5, item 7)."""
        from .parser import _parse_actor_ref_str
        from .regimes import checked, suspended_somewhere

        timed = [n for n in contract.norms
                 if n.kind in ("obligation", "prohibition") and n.deadline_ms is not None]
        if sos is not None and timed:
            out = suspended_somewhere(checked(sos), contract.id)
            for n in timed:
                if out:
                    self.result.add_warning(
                        f"The {n.kind} '{n.id}' of {ctx} has a deadline, and {ctx} is "
                        f"not in force in the regime{'s' if len(out) > 1 else ''} "
                        f"{', '.join(out)}: its deadline stops while the contract is "
                        f"out of force, so a duty left undone there is not violated "
                        f"until the contract is in force again (N-17)", n.loc,
                    )

        # Also N-17: a power suspends a norm with a deadline and no power
        # resumes it; its deadline stops for good (F.5, item 7). Not for a
        # norm that `until:` or a power can end, nor for a suspension with a
        # period (`for:`), which ends by itself.
        ended = {x for m in contract.norms if m.kind == "power" and m.effects
                 for x in m.effects.resume + m.effects.discharge}
        for n in timed:
            if n.id in ended or n.until:
                continue
            by = [m.id for m in contract.norms
                  if m.kind == "power" and m.effects and n.id in m.effects.suspend
                  and getattr(m.effects, "suspend_for_ms", None) is None]
            if by:
                self.result.add_warning(
                    f"The {n.kind} '{n.id}' of {ctx} has a deadline, and the power"
                    f"{'s' if len(by) > 1 else ''} {', '.join(repr(x) for x in by)} "
                    f"suspend{'' if len(by) > 1 else 's'} it, but no power resumes it: "
                    f"its deadline stops while it is suspended, so a duty left undone "
                    f"is never violated, and the end of the instance settles it as "
                    f"discharged (N-17). Add a power that resumes it", n.loc,
                )

        lc = contract.lifecycle
        if lc is not None and lc.terminal:
            def flat(t) -> str:
                return " ".join(str(t).split())
            # obligations whose content ends the instance: the on: of a
            # transition into a terminal state; the instance is expected to
            # end within their deadline
            ending = {flat(t.on) for t in lc.transitions or []
                      if t.to_state in lc.terminal and t.on is not None}
            enders = [p for p in timed if p.kind == "obligation" and p.content
                      and flat(p.content) in ending]
            for n in timed:
                if n.kind != "obligation" or not n.content:
                    continue
                content = n.content.strip()
                if self._norm_term_kind(content, events) != "message":
                    continue
                shorter = [p for p in enders if p is not n and p.deadline_ms < n.deadline_ms
                           and flat(p.content) != flat(content)]
                if not shorter:
                    continue
                reached = self._terminal_without(lc, content)
                if reached:
                    p = min(shorter, key=lambda x: x.deadline_ms)
                    self.result.add_warning(
                        f"The obligation '{n.id}' of {ctx} has a deadline longer than "
                        f"that of '{p.id}', whose content ends the instance (terminal "
                        f"state {reached}): an instance that ends before the deadline "
                        f"of '{n.id}' settles it as discharged, even when its content "
                        f"never came (N-18). If the duty must outlive the instance, "
                        f"put it in a contract whose instance lasts until its "
                        f"deadline", n.loc,
                    )

            # a violation of another norm that moves the instance to a
            # terminal state (on_violation.transition) ends it as well
            by_id = {x.id: x for x in contract.norms}

            def repairs(x) -> set:
                """The reparations of x, transitively: active only once x
                is violated, when x is already settled."""
                out, cur = set(), x
                while cur is not None and cur.on_violation and cur.on_violation.reparation \
                        and cur.on_violation.reparation not in out:
                    out.add(cur.on_violation.reparation)
                    cur = by_id.get(cur.on_violation.reparation)
                return out

            for n in timed:
                if n.kind != "obligation":
                    continue
                later = repairs(n)
                for m in contract.norms:
                    to = getattr(m.on_violation, "transition", None) if m.on_violation else None
                    if m is n or m.id in later or to not in lc.terminal:
                        continue
                    self.result.add_warning(
                        f"The obligation '{n.id}' of {ctx} has a deadline, and a "
                        f"violation of '{m.id}' moves the instance to the terminal state "
                        f"{to} (on_violation.transition): an instance that ends there "
                        f"before the deadline of '{n.id}' settles it as discharged, even "
                        f"when its content never came (N-18). If the duty must outlive "
                        f"the violation, move to a state that is not terminal, or put "
                        f"the duty in a contract whose instance lasts until its "
                        f"deadline", n.loc,
                    )

        def actor_name(text: str) -> str | None:
            m = self._MESSAGE_EVENT_RE.match(text.strip())
            if not m:
                return None
            try:
                return _parse_actor_ref_str(m.group(1).strip()).name
            except Exception:
                return None

        for n in contract.norms:
            if n.kind != "power" or not n.content or not n.bearer:
                continue
            event = n.content.strip()
            if self._norm_term_kind(event, events) != "event":
                continue
            try:
                bearer = _parse_actor_ref_str(n.bearer).name
            except Exception:
                continue
            rules = [r for r in contract.counts_as if r.creates == event and r.when]
            senders = [actor_name(r.when) for r in rules]
            if rules and bearer not in senders:
                others = sorted({s for s in senders if s})
                self.result.add_warning(
                    f"The power '{n.id}' of {ctx} is held by '{n.bearer}', but its "
                    f"content '{event}' is created only by "
                    + (f"a message from {', '.join(others)}" if others
                       else "a predicate, which has no performer")
                    + f": that act is performed by "
                    + ("its sender" if others else "no one")
                    + f", not by the holder, so the power is never exercised and its "
                    f"effects never apply (N-19)", n.loc,
                )

    def _terminal_without(self, lc, message: str) -> str | None:
        """A terminal state that the transitions of the lifecycle reach from
        the initial state without a transition on `message`, or None."""
        def norm(t: str) -> str:
            return " ".join(t.split())
        skip = norm(message)
        edges: dict = {}
        for t in lc.transitions or []:
            if t.on is not None and norm(str(t.on)) == skip:
                continue
            for src in t.from_states:
                edges.setdefault(src, []).append(t.to_state)
        seen, todo = {lc.initial}, [lc.initial]
        while todo:
            s = todo.pop()
            for nxt in edges.get(s, []):
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        for t in lc.terminal:
            if t in seen:
                return t
        return None

    # --- Agent governance extension (Appendix G, G.9) ---

    _YAML_NAME_NOTE = (
        "a YAML 1.1 loader reads an unquoted yes, no, on, off, true, false "
        "or null as a value, not as a name"
    )

    def _check_agents_declaration(self, sos: SoSDefinition) -> None:
        """G-1, and the undeclared use of the keys (G.14)."""
        from .agents import agent_keys_used, agents_declared
        declared = agents_declared(sos)
        self.agents_active = declared and self.norms_declared
        self.tool_servers = {}
        if declared and not self.norms_declared:
            self.result.add_error(
                "The file declares 'agents: 0.1' without 'norms: 0.1', which the "
                "agent governance extension requires; agent:, enforcement:, "
                "delegations: and on_denied: are not interpreted (G-1)",
                sos.loc,
            )
        elif not declared:
            keys = agent_keys_used(sos)
            if keys:
                self.result.add_warning(
                    f"The file uses {', '.join(keys)}, which belong{'s' if len(keys) == 1 else ''} "
                    f"to the agent governance extension, but does not declare "
                    f"'agents: 0.1' under extensions:; they are undeclared extension "
                    f"keys, and are neither checked nor lowered to the IR "
                    f"(Appendix G, G.14)",
                    sos.loc,
                )
        if self.agents_active:
            self.tool_servers = {
                a.id.name: list(a.agent.tools) for a in sos.actors
                if a.agent is not None and a.agent.kind == "tool_server"
            }

    def _check_agent_actors(self, sos: SoSDefinition) -> None:
        """G-2 and G-3: the `agent:` binding of an actor."""
        from .agents import AGENT_KINDS, is_hyphen_name
        self.sos_actors = list(sos.actors)
        self.agent_kinds = {
            a.id.name: a.agent.kind for a in sos.actors if a.agent is not None
        }
        for actor in sos.actors:
            ag = actor.agent
            if ag is None:
                continue
            where = f"agent: of actor '{actor.id.name}'"
            if ag.invalid is not None:
                self.result.add_error(
                    f"The {where} is '{ag.invalid}'; expected a mapping with "
                    f"kind: (G-2)", actor.loc,
                )
                continue
            if ag.kind not in AGENT_KINDS:
                self.result.add_error(
                    (f"The {where} has kind '{ag.kind}'; expected one of "
                     if ag.kind else f"The {where} has no kind; expected one of ")
                    + f"{', '.join(AGENT_KINDS)} (G-2)", actor.loc,
                )
            if ag.protocol is not None and not is_hyphen_name(ag.protocol):
                self.result.add_error(
                    f"The {where} has protocol '{ag.protocol}', which is not a "
                    f"name such as mcp or a2a (letters, digits, '_' and '-') (G-2)",
                    actor.loc,
                )
            if ag.kind != "tool_server":
                if ag.has_tools and ag.kind in AGENT_KINDS:
                    self.result.add_error(
                        f"The {where} has tools:, which is allowed only for a "
                        f"tool_server, not for a {ag.kind} (G-3)", actor.loc,
                    )
                continue
            # G-3: a tool server lists at least one tool; names are unique
            # identifiers.
            if ag.invalid_tools is not None:
                self.result.add_error(
                    f"tools: in the {where} is '{ag.invalid_tools}'; expected a "
                    f"list of tool names (G-3)", actor.loc,
                )
            elif not ag.tools and not ag.tools_not_names:
                self.result.add_error(
                    f"The {where} is a tool_server and must list at least one "
                    f"tool under tools: (G-3)", actor.loc,
                )
            for text in ag.tools_not_names:
                self.result.add_error(
                    f"tools: in the {where} has the entry '{text}', which is not "
                    f"a name: {self._YAML_NAME_NOTE} (G-3)", actor.loc,
                )
            seen: set[str] = set()
            for tool in ag.tools:
                if not tool:
                    self.result.add_error(
                        f"tools: in the {where} has an empty name (G-3)", actor.loc)
                    continue
                self._check_identifier(tool, f"Tool name in the {where}", actor.loc,
                                       rule="G-3")
                if tool in seen:
                    self.result.add_error(
                        f"Duplicate tool '{tool}' in the {where} (G-3)", actor.loc)
                seen.add(tool)

    def _check_tool_message(self, text, where: str, loc) -> None:
        """G-4: the message a tool server receives is one of its tools."""
        from .agents import parse_message_event
        msg = parse_message_event(text)
        if msg is None or msg.name is None:
            return
        tools = self.tool_servers.get(msg.receiver["name"])
        if tools is not None and msg.name not in tools:
            self.result.add_error(
                f"{where} sends '{msg.name}' to the tool server "
                f"'{msg.receiver['name']}', which does not list it under tools: "
                f"(G-4)", loc,
            )

    def _check_tool_step(self, step: MessageStep, context: str) -> None:
        """G-4 (SHOULD): a message step of a protocol to a tool server."""
        tools = self.tool_servers.get(step.receiver.name)
        message = step.message
        name = getattr(message, "name", None)
        if tools is None or not isinstance(name, str):
            return
        if isinstance(message, ActorRef) and message.index is not None:
            return
        if name not in tools:
            self.result.add_warning(
                f"A message step of {context} sends '{name}' to the tool server "
                f"'{step.receiver.name}', which does not list it under tools: "
                f"(G-4)", step.loc,
            )

    def _check_ungoverned_tool_servers(self, sos: SoSDefinition) -> None:
        """G-15 (b): a tool server that is a party of no enforced contract."""
        governed = {
            p.name for c in sos.contracts if c.enforcement is not None
            for p in c.parties
        }
        for name in self.tool_servers:
            if name not in governed:
                self.result.add_warning(
                    f"The tool server '{name}' is a party of no enforced contract, "
                    f"so its tool calls are ungoverned (G-15)", sos.loc,
                )

    def _check_agent_contract(self, contract: ContractDef, ctx: str) -> None:
        """G-4 to G-19 for one contract."""
        from .agents import (
            ENFORCEMENT_DEFAULTS, ENFORCEMENT_POINTS, HOLD_EVENTS,
            ignored_args, message_arg_items, norm_message, parse_message_event, parse_ref, ref_text,
        )
        enf = contract.enforcement
        enforced = enf is not None
        loc = contract.loc
        party_names = {p.name for p in contract.parties}
        events = {r.creates for r in contract.counts_as if r.creates}
        norm_ids = {n.id for n in contract.norms if n.id}

        # G-4: messages to a tool server, wherever a message event is written.
        for norm in contract.norms:
            for key in ("trigger", "until", "content"):
                self._check_tool_message(
                    getattr(norm, key), f"'{key}' of the norm '{norm.id}' of {ctx}",
                    norm.loc)
        for rule in contract.counts_as:
            self._check_tool_message(
                rule.when, f"'when' of the counts_as rule '{rule.creates}' of {ctx}",
                rule.loc)
        if contract.lifecycle:
            for tr in contract.lifecycle.transitions:
                self._check_tool_message(
                    tr.on, f"'on' of the lifecycle transition '{tr.id}' of {ctx}",
                    tr.loc)

        # G-5: enforcement.default and enforcement.point.
        if enforced:
            if enf.invalid is not None:
                self.result.add_error(
                    f"enforcement: of {ctx} is '{enf.invalid}'; expected a mapping "
                    f"with default: and point:, or no value (G-5)", loc,
                )
            if enf.default is not None and enf.default not in ENFORCEMENT_DEFAULTS:
                self.result.add_error(
                    f"enforcement.default of {ctx} is '{enf.default}'; expected "
                    f"deny or allow (G-5)", loc,
                )
            if enf.point is not None and enf.point not in ENFORCEMENT_POINTS:
                self.result.add_error(
                    f"enforcement.point of {ctx} is '{enf.point}'; expected one of "
                    f"{', '.join(ENFORCEMENT_POINTS)} (G-5)", loc,
                )

        # Message contents of the permissions and prohibitions, for the
        # coverage rules (G-15, G-16): (kind, sender, receiver name, name, norm).
        covering = []
        escalate_targets: list[str] = []
        fallbacks = []
        for norm in contract.norms:
            where = f"norm '{norm.id}' of {ctx}"
            msg = norm_message(contract, norm) if norm.content else None
            bearer = ref_text(norm.bearer) if norm.bearer else ""
            if norm.kind in ("permission", "prohibition") and msg is not None \
                    and msg.name is not None:
                covering.append((norm.kind, msg.sender["text"],
                                 msg.receiver["name"], msg.name, norm))
            if enforced and norm.kind in ("permission", "prohibition") and norm.content:
                if msg is None:
                    # G-14 (a)
                    self.result.add_warning(
                        f"The content of the {norm.kind} '{norm.id}' of {ctx} is not "
                        f"a message event, so it has no effect at the boundary and "
                        f"is monitored under Appendix F only (G-14)", norm.loc,
                    )
                else:
                    # G-6
                    if bearer and msg.sender["text"] != bearer:
                        self.result.add_error(
                            f"The content of the {where} is a message sent by "
                            f"'{msg.sender['text']}'; in an enforced contract the "
                            f"sender must be textually equal to its bearer "
                            f"'{norm.bearer}' (G-6)", norm.loc,
                        )
                    # G-14 (b): arguments that the boundary cannot compare
                    ignored = ignored_args(msg.text) if msg.has_args else []
                    if ignored:
                        self.result.add_warning(
                            f"The message event content of the {where} has "
                            f"the argument{'s' if len(ignored) > 1 else ''} "
                            f"{', '.join(ignored)}, which "
                            f"{'are' if len(ignored) > 1 else 'is'} not considered at the "
                            f"boundary: only a literal or a name that the contract "
                            f"instance binds is compared (G-14)", norm.loc,
                        )
                    # G-14 (c): a name of the arguments that no party binds
                    spec = message_arg_items(msg.text) if msg.has_args else None
                    party_vars = {p.index for p in contract.parties if isinstance(p.index, str) and p.index != "*"}
                    names = sorted({it["var"] for _k, it in (spec or {}).get("items", [])
                                    if "var" in it} - party_vars)
                    if names:
                        self.result.add_warning(
                            f"The message event content of the {where} compares the "
                            f"argument{'s' if len(names) > 1 else ''} {', '.join(names)} "
                            f"with the binding{'s' if len(names) > 1 else ''} of the "
                            f"contract instance, which no party binds; at the boundary a "
                            f"contract instance that does not bind "
                            f"{'them' if len(names) > 1 else 'it'} matches unknown, "
                            f"resolved fail-closed (G-14)", norm.loc,
                        )
            # G-9: the names of the hold events are reserved.
            if enforced and norm.id in HOLD_EVENTS:
                self.result.add_error(
                    f"The norm id '{norm.id}' of {ctx} is reserved in an enforced "
                    f"contract for the institutional event of an escalation (G-9)",
                    norm.loc,
                )
            od = norm.on_denied
            if od is None:
                continue

            # G-7: where on_denied: is allowed, and its keys.
            if norm.kind != "prohibition":
                self.result.add_error(
                    f"The {where} is a {norm.kind or 'norm without kind'}; "
                    f"on_denied: is allowed only on a prohibition (G-7)", norm.loc,
                )
            elif msg is None:
                self.result.add_error(
                    f"The {where} has on_denied:, which is allowed only on a "
                    f"prohibition whose content is a message event (G-7)", norm.loc,
                )
            if not enforced:
                self.result.add_error(
                    f"The {where} has on_denied:, but {ctx} is not enforced: it "
                    f"has no enforcement: key (G-7)", norm.loc,
                )
            has_timeout = od.timeout_ms is not None or od.invalid_timeout is not None
            if od.invalid is not None or not (
                    od.escalate_to or has_timeout or od.fallback or od.notify):
                self.result.add_error(
                    f"on_denied: of the {where} must have at least one of "
                    f"escalate_to, timeout, fallback, notify (G-7)", norm.loc,
                )
                continue
            if od.invalid_timeout is not None:
                self.result.add_error(
                    f"on_denied.timeout of the {where} is '{od.invalid_timeout}', "
                    f"which is not a duration: {self._how_to_write(od.invalid_timeout)} "
                    f"(G-7)", norm.loc,
                )
            elif od.timeout_ms == 0:
                self.result.add_error(
                    f"on_denied.timeout of the {where} must be greater than zero "
                    f"(G-7)", norm.loc,
                )
            if has_timeout and not od.escalate_to:
                self.result.add_error(
                    f"on_denied.timeout of the {where} requires escalate_to: "
                    f"(G-7)", norm.loc,
                )
            if od.escalate_to and not has_timeout:
                self.result.add_warning(
                    f"on_denied.escalate_to of the {where} has no timeout:, so a "
                    f"held message may be held for ever (G-7)", norm.loc,
                )

            # G-8: escalate_to and notify name single declared actors.
            for key, text in (("escalate_to", od.escalate_to), ("notify", od.notify)):
                if not text:
                    continue
                ref = parse_ref(text)
                if ref["name"] not in self.actor_names:
                    self.result.add_error(
                        f"on_denied.{key} '{text}' of the {where} is not a declared "
                        f"actor (G-8)", norm.loc,
                    )
                    continue
                if ref["kind"] in ("all", "range"):
                    self.result.add_error(
                        f"on_denied.{key} '{text}' of the {where} is a wildcard or "
                        f"a range; name one actor (G-8)", norm.loc,
                    )
                    continue
                if key != "escalate_to":
                    continue
                if norm.kind == "prohibition":
                    escalate_targets.append(ref["text"])
                if ref["name"] not in party_names:
                    self.result.add_error(
                        f"on_denied.escalate_to '{text}' of the {where} is not a "
                        f"party of the contract, so its messages would not be "
                        f"governed (G-8)", norm.loc,
                    )
                if bearer and ref["text"] == bearer:
                    self.result.add_error(
                        f"on_denied.escalate_to of the {where} is its bearer "
                        f"'{norm.bearer}': an actor cannot approve its own message "
                        f"(G-8)", norm.loc,
                    )
                if self.agent_kinds.get(ref["name"]) != "human":
                    self.result.add_warning(
                        f"on_denied.escalate_to '{text}' of the {where} is not an "
                        f"actor with agent.kind: human (G-8)", norm.loc,
                    )

            # G-10: the fallback is another message of the bearer.
            if od.fallback:
                fb = parse_message_event(od.fallback)
                if fb is None:
                    self.result.add_error(
                        f"on_denied.fallback of the {where} must be a message event "
                        f"(A -> B : msg), not '{od.fallback}' (G-10)", norm.loc,
                    )
                else:
                    if bearer and fb.sender["text"] != bearer:
                        self.result.add_error(
                            f"on_denied.fallback of the {where} is sent by "
                            f"'{fb.sender['text']}'; the sender must be textually "
                            f"equal to the bearer '{norm.bearer}' (G-10)", norm.loc,
                        )
                    if fb.receiver["name"] not in self.actor_names:
                        self.result.add_error(
                            f"The receiver '{fb.receiver['text']}' of "
                            f"on_denied.fallback of the {where} is not a declared "
                            f"actor (G-10)", norm.loc,
                        )
                    if msg is not None and fb.receiver["text"] == msg.receiver["text"] \
                            and fb.name == msg.name:
                        self.result.add_error(
                            f"on_denied.fallback of the {where} must differ from "
                            f"the content of the prohibition in receiver or message "
                            f"name (G-10)", norm.loc,
                        )
                    self._check_tool_message(
                        od.fallback, f"on_denied.fallback of the {where}", norm.loc)
                    if fb.name is not None:
                        fallbacks.append((f"on_denied.fallback of the {where}", fb))

        # G-9: approval and rejection are created by the approver's messages.
        hold_rules = []
        for rule in contract.counts_as:
            if rule.creates in HOLD_EVENTS:
                hold_rules.append((rule, parse_message_event(rule.when)))
        for target in dict.fromkeys(escalate_targets):
            created = {r.creates for r, m in hold_rules
                       if m is not None and m.sender["text"] == target}
            if "approval" not in created:
                self.result.add_error(
                    f"{ctx} has escalate_to: {target} but no counts_as rule that "
                    f"creates 'approval' from a message event sent by {target} "
                    f"(G-9)", loc,
                )
            if "rejection" not in created:
                self.result.add_warning(
                    f"{ctx} has escalate_to: {target} but no counts_as rule that "
                    f"creates 'rejection' from a message event sent by {target} "
                    f"(G-9)", loc,
                )
        if enforced:
            for rule, m in hold_rules:
                if m is None or m.sender["text"] not in escalate_targets:
                    self.result.add_error(
                        f"The counts_as rule that creates '{rule.creates}' in {ctx} "
                        f"must have as when: a message event whose sender is the "
                        f"escalate_to: of a prohibition of the contract; the name "
                        f"is reserved in an enforced contract (G-9)", rule.loc,
                    )

        self._check_delegations(contract, ctx, events, norm_ids)

        if not enforced:
            return
        self._check_event_parties(contract, ctx, events)
        permissions = [c for c in covering if c[0] == "permission"]
        prohibitions = [c for c in covering if c[0] == "prohibition"]

        def is_tool(receiver: str, name: str) -> bool:
            return name in self.tool_servers.get(receiver, ())

        # G-15 (a): tools left open by `default: allow`.
        if enf.default == "allow":
            for party in dict.fromkeys(p.name for p in contract.parties):
                open_tools = [
                    t for t in self.tool_servers.get(party, [])
                    if not any(c[2] == party and c[3] == t for c in covering)
                ]
                if open_tools:
                    self.result.add_warning(
                        f"{ctx} has default: allow, and no permission or prohibition "
                        f"covers the tool{'s' if len(open_tools) > 1 else ''} "
                        f"{', '.join(open_tools)} of its party '{party}' (G-15)", loc,
                    )

        # G-16 (a): a message the contract needs and would itself deny.
        needed = list(fallbacks)
        for norm in contract.norms:
            if norm.kind == "obligation":
                m = norm_message(contract, norm) if norm.content else None
                if m is not None and m.name is not None:
                    needed.append((f"content of the obligation '{norm.id}' of {ctx}", m))
        for what, m in needed:
            recv, name = m.receiver["name"], m.name
            if (is_tool(recv, name) and enf.default != "allow"
                    and not any(c[1] == m.sender["text"] and c[2] == recv and c[3] == name
                                for c in permissions)):
                self.result.add_warning(
                    f"The {what} is the tool call '{m.text}', which no permission "
                    f"of its sender covers; the contract would deny it by default "
                    f"(G-16)", loc,
                )
            for c in prohibitions:
                # Only a prohibition of the sender itself would deny it.
                if (c[2] == recv and c[3] == name and not c[4].trigger
                        and c[4].bearer and ref_text(c[4].bearer) == m.sender["text"]):
                    self.result.add_warning(
                        f"The {what} is '{m.text}', which the prohibition "
                        f"'{c[4].id}' of its sender, without trigger:, covers; the "
                        f"contract would deny it (G-16)", loc,
                    )

        # G-16 (b): under default: deny, the messages of delegation and
        # escalation need a permission.
        if enf.default == "deny":
            for d in contract.delegations:
                for key, name in (("grant", d.grant), ("revoke", d.revoke)):
                    if name and not any(c[3] == name for c in permissions):
                        self.result.add_warning(
                            f"{ctx} has default: deny, and no permission covers the "
                            f"{key}: message '{name}' of the delegation of "
                            f"'{d.norm}', so it would be denied (G-16)", loc,
                        )
            for rule, m in hold_rules:
                if m is not None and m.name is not None and not any(
                        c[2] == m.receiver["name"] and c[3] == m.name
                        for c in permissions):
                    self.result.add_warning(
                        f"{ctx} has default: deny, and no permission covers "
                        f"'{m.text}', the when: of the rule that creates "
                        f"'{rule.creates}', so it would be denied (G-16)", loc,
                    )

    def _check_event_parties(self, contract: ContractDef, ctx: str, events: set[str]) -> None:
        """G-17 and G-18: an instance of an enforced contract observes a
        message only when the contract governs it (G.5), so a message event
        of the contract that a non-party could send or receive would never
        occur; and an index that no party binds has no value the file
        accounts for."""
        from .agents import (
            _actor_entry,
            _party_ref,
            parse_message_event,
            parse_ref,
            ref_covered,
        )
        try:
            parties = [_party_ref(p) for p in contract.parties]
        except Exception:
            return
        bound = {p["var"] for p in parties if p["kind"] == "var"}
        actors = {a.id.name: _actor_entry(a) for a in self.sos_actors}

        def unbound(ref: dict, what: str, loc) -> None:
            """G-18: every index variable is the index of a party."""
            if ref["kind"] == "var" and ref["var"] not in bound:
                self.result.add_error(
                    f"The index '{ref['var']}' of {what} in {ctx} is not bound by a "
                    f"party of the contract (no party is written with [{ref['var']}]); "
                    f"a contract instance binds only the indices of its parties (G-18)",
                    loc,
                )

        def outside(ref: dict):
            """A literal index or a range that leaves the declared set."""
            decl = actors[ref["name"]]
            if not decl["indexed"] or ref["kind"] not in ("index", "range"):
                return False
            lo = ref["index"] if ref["kind"] == "index" else ref["lo"]
            hi = ref["index"] if ref["kind"] == "index" else ref["hi"]
            return (decl["lo"] is not None and lo < decl["lo"]) or (
                decl["bounded"] and hi > decl["hi"])

        items = []      # where, text, location
        for n in contract.norms:
            for key in ("trigger", "until", "content"):
                text = getattr(n, key)
                if text and text.strip() not in events:
                    items.append((f"{key}: of norm '{n.id}'", text, n.loc))
            od = n.on_denied
            texts = [("bearer:", n.bearer), ("counterparty:", n.counterparty),
                     ("on_denied.escalate_to:", od.escalate_to if od else None),
                     ("on_denied.notify:", od.notify if od else None)]
            for key, text in texts:
                if not text:
                    continue
                try:
                    ref = parse_ref(text)
                except Exception:
                    continue
                unbound(ref, f"'{ref['text']}', the {key} of norm '{n.id}'", n.loc)
            fb = None
            if od is not None and od.fallback:
                try:
                    fb = parse_message_event(od.fallback)
                except Exception:
                    fb = None
            if fb is not None:
                for ref in (fb.sender, fb.receiver):
                    unbound(ref, f"'{ref['text']}' in on_denied.fallback: of norm "
                                 f"'{n.id}'", n.loc)
        for r in contract.counts_as:
            items.append((f"when: of the counts_as rule that creates '{r.creates}'",
                          r.when, r.loc))
        for d in contract.delegations:
            if d.until and d.until.strip() not in events:
                items.append((f"until: of the delegation of '{d.norm}'", d.until, d.loc))
        # G-19 (SHOULD): an event that a rule creates under an `if:` and that
        # blocks. The message of the rule is a one-off: when it arrives
        # while the `if:` has no value, the event is never created.
        conditional = {r.creates for r in contract.counts_as if r.creates and r.if_}
        for n in contract.norms:
            for kind, key in (("prohibition", "trigger"), ("permission", "until")):
                text = getattr(n, key)
                if n.kind == kind and text and text.strip() in conditional:
                    self.result.add_warning(
                        f"The {key}: of the {kind} '{n.id}' in {ctx} is the institutional "
                        f"event '{text.strip()}', which a counts_as rule creates only if "
                        f"its if: holds; when the if: has no value at that moment the "
                        f"event is not created and the boundary does not block (G-19)",
                        n.loc,
                    )

        # G-18 for every expression of the contract: a free variable that is
        # used as or inside an index, in a predicate or in the arguments of
        # a message event, and that no party binds. A quantifier or a
        # comprehension of the expression binds its own variable.
        from .agents import contract_expressions, predicate_index_vars
        for where, expr, is_predicate in contract_expressions(contract):
            what = "predicate" if is_predicate else "arguments"
            for var in sorted(predicate_index_vars(expr) - bound):
                self.result.add_error(
                    f"The index variable '{var}' in the {what} of the {where} in {ctx} "
                    f"is not bound by a party of the contract (no party is written "
                    f"with [{var}]), by a quantifier or by a comprehension; a contract "
                    f"instance binds only the indices of its parties (G-18)",
                    contract.loc,
                )

        for where, text, loc in items:
            try:
                m = parse_message_event(text)
            except Exception:
                m = None
            if m is None:
                continue
            to_party_tool = (ref_covered(m.receiver, parties, actors)
                             and self.agent_kinds.get(m.receiver["name"]) == "tool_server")
            for role, ref in (("sender", m.sender), ("receiver", m.receiver)):
                if ref["name"] not in actors:
                    continue                    # reported by N-9
                if outside(ref):
                    self.result.add_error(
                        f"The {role} '{ref['text']}' of the {where} in {ctx} names "
                        f"actors outside the declared set '{ref['name']}'; for them "
                        f"this message event could never occur (G-17)", loc,
                    )
                elif not ref_covered(ref, parties, actors):
                    why = ("a tool call of an actor that is not a party is governed and "
                           "is decided by the default and by the norms written for "
                           "parties; a contract cannot make it the event of a norm"
                           if role == "sender" and to_party_tool else
                           "an enforced contract observes only the messages it governs, "
                           "so this message event could never occur")
                    self.result.add_error(
                        f"The {role} '{ref['text']}' of the {where} in {ctx} is not "
                        f"covered by one reference in the parties of the contract; "
                        f"{why} (G-17)", loc,
                    )
                else:
                    unbound(ref, f"the {role} '{ref['text']}' of the {where}", loc)

    def _check_delegations(
        self, contract: ContractDef, ctx: str, events: set[str], norm_ids: set[str],
    ) -> None:
        """G-11 to G-13: the `delegations:` of a contract."""
        from .agents import HOLD_EVENTS, norm_message, parse_ref
        loc = contract.loc
        if contract.invalid_delegations is not None:
            self.result.add_error(
                f"delegations: of {ctx} is '{contract.invalid_delegations}'; "
                f"expected a list of entries with norm:, to: and grant: (G-11)", loc,
            )
        if not contract.delegations:
            return
        if contract.enforcement is None:
            self.result.add_error(
                f"{ctx} has delegations:, which is allowed only in an enforced "
                f"contract: it has no enforcement: key (G-11)", loc,
            )
        norms_by_id: dict[str, NormDef] = {}
        for n in contract.norms:
            norms_by_id.setdefault(n.id, n)
        party_tools = {
            tool: party for party in sorted({p.name for p in contract.parties})
            for tool in self.tool_servers.get(party, [])
        }
        seen_norms: set[str] = set()
        names: list[str] = []
        for d in contract.delegations:
            where = (f"delegation of '{d.norm}' in {ctx}" if d.norm
                     else f"delegation without norm: in {ctx}")
            # G-11: the delegable permission.
            bearer = None
            if not d.norm or "norm" in d.not_names:
                self.result.add_error(
                    f"A delegation in {ctx} must name with norm: the id of a "
                    f"permission of the contract (G-11)", d.loc,
                )
            else:
                target = norms_by_id.get(d.norm)
                if target is None:
                    self.result.add_error(
                        f"The {where} names '{d.norm}', which is not a norm of "
                        f"{ctx} (G-11)", d.loc,
                    )
                elif target.kind != "permission" or norm_message(contract, target) is None:
                    self.result.add_error(
                        f"The {where} names '{d.norm}', which is not a permission "
                        f"whose content is a message event; only such a permission "
                        f"can be delegated (G-11)", d.loc,
                    )
                elif target.bearer:
                    bearer = parse_ref(target.bearer)
                    if bearer["kind"] == "var":
                        self.result.add_error(
                            f"The {where} names a permission whose bearer "
                            f"'{target.bearer}' has an index bound by the contract "
                            f"instance; the first actor of a chain must be readable "
                            f"from the file (G-11)", d.loc,
                        )
                        bearer = None
                if d.norm in seen_norms:
                    self.result.add_error(
                        f"More than one delegation in {ctx} names the norm "
                        f"'{d.norm}'; at most one entry may name a norm (G-11)", d.loc,
                    )
                seen_norms.add(d.norm)

            # G-12: to, max_depth, until.
            if not d.to:
                self.result.add_error(
                    f"The {where} must list at least one actor under to: (G-12)",
                    d.loc,
                )
            for text in d.to:
                ref = parse_ref(text)
                if ref["name"] not in self.actor_names:
                    self.result.add_error(
                        f"'{text}' in to: of the {where} is not a declared actor "
                        f"(G-12)", d.loc,
                    )
                elif ref["kind"] == "var":
                    self.result.add_error(
                        f"'{text}' in to: of the {where} has an index bound by the "
                        f"contract instance; use an actor, a wildcard or a range "
                        f"(G-12)", d.loc,
                    )
                elif ref["name"] in self.tool_servers:
                    self.result.add_error(
                        f"'{text}' in to: of the {where} is a tool server, which "
                        f"cannot hold a delegated permission (G-12)", d.loc,
                    )
                elif bearer is not None and ref["name"] == bearer["name"] and (
                        ref["text"] == bearer["text"] or ref["kind"] == "all"
                        or (ref["kind"] == "range" and bearer["kind"] == "index"
                            and ref["lo"] <= bearer["index"] <= ref["hi"])):
                    self.result.add_warning(
                        f"to: of the {where} includes '{text}', the bearer of the "
                        f"permission, which holds it already (G-12)", d.loc,
                    )
            if d.invalid_max_depth is not None:
                self.result.add_error(
                    f"max_depth of the {where} is '{d.invalid_max_depth}'; expected "
                    f"an integer of at least 1 (G-12)", d.loc,
                )
            if d.until:
                self._check_norm_term(
                    d.until, f"'until' of the {where}", d.loc, events, norm_ids)

            # G-13: the grant and revoke messages.
            for key, name in (("grant", d.grant), ("revoke", d.revoke)):
                if key in d.not_names:
                    self.result.add_error(
                        f"{key}: of the {where} is '{name}', which is not a name: "
                        f"{self._YAML_NAME_NOTE} (G-13)", d.loc,
                    )
                    continue
                if not name:
                    if key == "grant":
                        self.result.add_error(
                            f"The {where} has no grant:, the name of the message "
                            f"that delegates (G-13)", d.loc,
                        )
                    continue
                self._check_identifier(name, f"{key}: of the {where}", d.loc,
                                       rule="G-13")
                if name in names:
                    self.result.add_error(
                        f"{key}: '{name}' of the {where} is used more than once; "
                        f"all grant: and revoke: names of a contract must differ "
                        f"(G-13)", d.loc,
                    )
                if name in HOLD_EVENTS:
                    self.result.add_error(
                        f"{key}: '{name}' of the {where} must differ from approval "
                        f"and rejection (G-13)", d.loc,
                    )
                if name in party_tools:
                    self.result.add_error(
                        f"{key}: '{name}' of the {where} is a tool of the tool "
                        f"server '{party_tools[name]}', a party of the contract "
                        f"(G-13)", d.loc,
                    )
                names.append(name)

    def _check_actor_ref(self, ref: ActorRef, context: str) -> None:
        """Check that an actor reference refers to a defined actor."""
        if ref.name not in self.actor_names:
            self.result.add_error(
                f"Undefined actor '{ref.name}' referenced in {context}",
                ref.loc,
            )

    def _check_actor_ref_in_expr(
        self, expr: Expression, context: str, bound: frozenset = frozenset()
    ) -> None:
        """Recursively check actor references in expressions.

        The expression grammar reads every bare name as an actor
        reference, so a name standing alone (``system_ready``,
        ``delivery_time``) cannot be told from a state variable and is
        not reported. A name is treated as an actor, and must be
        declared, when it is indexed (``ROBOT[i]``) or is the object of
        a member access (``ROBOT.battery``). Variables bound by a
        quantifier or a comprehension are exempt.
        """
        if isinstance(expr, ActorRef):
            if expr.index is not None and expr.name not in bound:
                self._check_actor_ref(expr, context)
            self._check_index_expr(expr, context, bound)
        elif isinstance(expr, MemberAccess):
            if expr.obj.name not in bound:
                self._check_actor_ref(expr.obj, context)
            self._check_index_expr(expr.obj, context, bound)
        elif isinstance(expr, FunctionCall):
            for arg in expr.args:
                self._check_actor_ref_in_expr(arg, context, bound)
        elif isinstance(expr, BinaryOp):
            self._check_actor_ref_in_expr(expr.left, context, bound)
            self._check_actor_ref_in_expr(expr.right, context, bound)
        elif isinstance(expr, UnaryOp):
            self._check_actor_ref_in_expr(expr.operand, context, bound)
        elif isinstance(expr, Conditional):
            for x in (expr.cond, expr.then, expr.else_):
                self._check_actor_ref_in_expr(x, context, bound)
        elif isinstance(expr, QuantifiedExpr):
            self._check_actor_ref_in_expr(expr.domain, context, bound)
            self._check_actor_ref_in_expr(
                expr.predicate, context, bound | {expr.variable}
            )
        elif isinstance(expr, Comprehension):
            if not isinstance(expr.domain, RangeExpr):
                self._check_actor_ref_in_expr(expr.domain, context, bound)
            self._check_actor_ref_in_expr(
                expr.element, context, bound | {expr.variable}
            )

    def _check_index_expr(self, ref: ActorRef, context: str, bound: frozenset) -> None:
        """Check actor references inside an index, e.g. ``ROBOT[GHOST.n]``."""
        index = ref.index
        if index is None or isinstance(index, (str, int, RangeExpr)):
            return
        self._check_actor_ref_in_expr(index, context, bound)

    _SEVERITIES = ("Minor", "Major", "Critical")

    def _check_severities(self, contract: ContractDef, ctx: str) -> None:
        """A severity outside the three levels has no meaning to the
        generated runtimes (the C# target would emit an unknown enum member)."""
        def check(value, where: str) -> None:
            if value is not None and value not in self._SEVERITIES:
                self.result.add_error(
                    f"Unknown severity '{value}' in {ctx} {where}; "
                    f"expected one of {', '.join(self._SEVERITIES)}",
                    contract.loc,
                )
        if contract.lifecycle:
            for tr in contract.lifecycle.transitions:
                if tr.on_violation:
                    check(tr.on_violation.severity, f"lifecycle transition '{tr.id}'")
        for mon in contract.monitors:
            if mon.on_match:
                check(mon.on_match.severity, f"monitor '{mon.id}'")
        if self.norms_declared:
            for norm in contract.norms:
                if norm.on_violation:
                    check(norm.on_violation.severity, f"norm '{norm.id}'")

    def _check_contracts(self, sos: SoSDefinition) -> None:
        """Check contract definitions."""
        for contract in sos.contracts:
            self._check_contract(contract)

    def _check_contract(self, contract: ContractDef) -> None:
        ctx = f"contract '{contract.id}'"

        # Check parties exist and are unique
        # Two references are the same party only when name and index agree:
        # ROBOT[1] and ROBOT[2] are different parties.
        from .unparse import actor_ref_to_source
        party_refs: list[str] = []
        for party in contract.parties:
            self._check_actor_ref(party, f"{ctx} parties")
            ref = actor_ref_to_source(party)
            if ref in party_refs:
                self.result.add_error(
                    f"Duplicate party '{ref}' in {ctx}",
                    contract.loc,
                )
            party_refs.append(ref)

        if not contract.parties:
            self.result.add_error(
                f"Contract '{contract.id}' has no parties defined",
                contract.loc,
            )

        # Check assume/guarantee expressions
        for pred in contract.assume:
            self._check_actor_ref_in_expr(pred, f"{ctx} assume")
        for pred in contract.guarantee:
            self._check_actor_ref_in_expr(pred, f"{ctx} guarantee")

        # Check authority block
        if contract.authority:
            self._check_authority(contract.authority, ctx)

        # Check information block
        if contract.information:
            self._check_information(contract.information, ctx)

        # Check responsibilities
        for resp in contract.responsibilities:
            self._check_actor_ref(resp.actor, f"{ctx} responsibilities")

        # Check incentives
        if contract.incentives:
            self._check_incentives(contract.incentives, ctx)

        self._check_severities(contract, ctx)
        self._check_lifecycle(contract, ctx)
        self._check_monitors(contract, ctx)

        # Norms extension (Appendix F): checked only when declared (F.11).
        if self.norms_declared:
            self._check_temporal_placement(contract, ctx)
            self._check_norms(contract, ctx)
        else:
            keys = [k for k, v in (("norms:", contract.norms),
                                   ("counts_as:", contract.counts_as)) if v]
            if keys:
                self.result.add_warning(
                    f"{ctx} uses {' and '.join(keys)}, which belong to the norms "
                    f"extension, but the file does not declare 'norms: 0.1' under "
                    f"extensions:; they are undeclared extension keys, and are "
                    f"neither checked nor lowered to the IR (Appendix F, F.11)",
                    contract.loc,
                )

        # Agent governance extension (Appendix G): checked only when declared.
        if self.agents_active:
            self._check_agent_contract(contract, ctx)

    def _check_authority(self, auth: AuthorityBlock, context: str) -> None:
        """Check authority block constraints."""
        if auth.decision_holder:
            self._check_actor_ref(auth.decision_holder, f"{context} authority")

        if auth.beta is not None:
            if not (0.0 <= auth.beta <= 1.0):
                self.result.add_error(
                    f"Authority beta parameter must be in [0, 1], got {auth.beta} in {context}",
                )

    def _check_information(self, info: InformationBlock, context: str) -> None:
        """Check information block constraints."""
        if info.alpha is not None:
            if not (0.0 <= info.alpha <= 1.0):
                self.result.add_error(
                    f"Information alpha parameter must be in [0, 1], got {info.alpha} in {context}",
                )

        for view in info.views:
            self._check_actor_ref(view.actor, f"{context} information views")

        for sharing in info.sharing:
            self._check_actor_ref(sharing.source, f"{context} information sharing")
            self._check_actor_ref(sharing.target, f"{context} information sharing")

        for entry in info.lenient_sharing:
            self.result.add_warning(
                f"Sharing entry in {context} has an item that is not an identifier: "
                f"{entry!r}. Only the item name is kept; the rest is ignored",
            )

        for entry in info.invalid_sharing:
            self.result.add_error(
                f"Invalid sharing entry in {context}: {entry!r}. A sharing entry "
                f"must be a quoted string of the form \"SOURCE -> TARGET : item\", "
                f"where item is an identifier",
            )

    def _check_incentives(self, inc: IncentivesBlock, context: str) -> None:
        """Check incentives block constraints."""
        if inc.lambda_ is not None:
            if not (0.0 <= inc.lambda_ <= 1.0):
                self.result.add_error(
                    f"Incentive lambda parameter must be in [0, 1], got {inc.lambda_} in {context}",
                )

    def _check_protocols(self, sos: SoSDefinition) -> None:
        """Check protocol definitions."""
        for protocol in sos.protocols:
            self._check_protocol(protocol)

    def _check_protocol(self, protocol: ProtocolDef) -> None:
        ctx = f"protocol '{protocol.id}'"
        for step in protocol.steps:
            self._check_step(step, ctx)

    def _check_step(self, step: Step, context: str) -> None:
        """Check a protocol step recursively."""
        if isinstance(step, MessageStep):
            self._check_actor_ref(step.sender, f"{context} message step sender")
            self._check_actor_ref(step.receiver, f"{context} message step receiver")
            if self.agents_active:
                self._check_tool_step(step, context)
        elif isinstance(step, ComputeStep):
            self._check_actor_ref(step.actor, f"{context} compute step")
        elif isinstance(step, ConditionalStep):
            for s in step.then_steps:
                self._check_step(s, context)
            for s in step.else_steps:
                self._check_step(s, context)
        elif isinstance(step, ParallelStep):
            for s in step.steps:
                self._check_step(s, context)
        elif isinstance(step, BarrierStep):
            pass  # barrier condition is an expression

    def _check_transitions(self, sos: SoSDefinition) -> None:
        """Check transition definitions."""
        regime_names: set[str] = set()
        for trans in sos.transitions:
            for regime in (trans.from_regime, trans.to_regime):
                if regime not in regime_names:
                    self._check_identifier(regime, "Regime name", trans.loc)
                regime_names.add(regime)

            if trans.protocol and trans.protocol not in self.protocol_ids:
                self.result.add_warning(
                    f"Transition references undefined protocol '{trans.protocol}'",
                    trans.loc,
                )

            # Validate condition expression is parseable
            if trans.condition:
                try:
                    from .parser import parse_expr
                    parse_expr(trans.condition)
                except Exception:
                    self.result.add_warning(
                        f"Transition {trans.from_regime}->{trans.to_regime} condition "
                        f"is not a valid expression: {trans.condition}",
                        trans.loc,
                    )

            # Validate safety_invariant expression is parseable
            if trans.safety_invariant:
                try:
                    from .parser import parse_expr
                    parse_expr(trans.safety_invariant)
                except Exception:
                    self.result.add_warning(
                        f"Transition {trans.from_regime}->{trans.to_regime} safety_invariant "
                        f"is not a valid expression: {trans.safety_invariant}",
                        trans.loc,
                    )

        # Check for orphan regimes (from_regime that is never a to_regime and vice versa)
        from_regimes = {t.from_regime for t in sos.transitions}
        to_regimes = {t.to_regime for t in sos.transitions}
        only_targets = to_regimes - from_regimes
        if only_targets and len(regime_names) > 1:
            for name in only_targets:
                self.result.add_warning(
                    f"Regime '{name}' is a dead-end (no outgoing transitions)",
                )

    def _check_regime_bindings(self, sos: SoSDefinition) -> None:
        """Rules R-1 to R-6 for `regimes:` (Appendix A, A.7.1)."""
        from .regimes import check
        for message in check(sos):
            self.result.add_error(message, sos.loc)

    def _check_algorithms(self, sos: SoSDefinition) -> None:
        """Check algorithm definitions for duplicates."""
        seen: set[str] = set()
        for algo in sos.algorithms:
            if algo.name in seen:
                self.result.add_warning(
                    f"Duplicate algorithm name: '{algo.name}'",
                )
            seen.add(algo.name)

    def _check_metrics(self, sos: SoSDefinition) -> None:
        """Check metric definitions."""
        seen: set[str] = set()
        for metric in sos.metrics:
            if metric.id not in seen:
                self._check_identifier(metric.id, "Metric ID", metric.loc)
            if metric.id in seen:
                self.result.add_error(
                    f"Duplicate metric ID: '{metric.id}'",
                    metric.loc,
                )
            seen.add(metric.id)
            # Validate formula is parseable
            if metric.formula:
                try:
                    from .parser import parse_expr
                    parse_expr(metric.formula)
                except Exception:
                    self.result.add_warning(
                        f"Metric '{metric.id}' formula is not a valid expression: {metric.formula}",
                        metric.loc,
                    )


    def _check_identifier(
        self, name: str, what: str, loc: SourceLocation | None = None, rule: str = ""
    ) -> None:
        """Identifiers are ASCII and are not reserved words (Appendix A §A.1, §A.11)."""
        if not name:
            return  # a missing id is reported elsewhere
        tag = f" ({rule})" if rule else ""
        if name in RESERVED_WORDS:
            self.result.add_error(
                f"{what} '{name}' is a reserved word and cannot be used as an "
                f"identifier{tag}",
                loc,
            )
        elif not _IDENTIFIER_RE.fullmatch(name):
            self.result.add_error(
                f"{what} '{name}' is not a valid identifier: use ASCII letters, "
                f"digits and '_' only, not starting with a digit{tag}",
                loc,
            )

    def _check_codegen(self, sos: SoSDefinition) -> None:
        """A target that cannot be emitted gets a diagnostic (Appendix D §D.4)."""
        for spec in sos.codegen:
            target = spec.target
            if target in CODEGEN_TARGETS:
                continue
            if target in SIM_TARGETS:
                self.result.add_warning(
                    f"codegen target '{target}' is a simulator config; it is not "
                    f"emitted by `cadl codegen`, use `cadl sim-gen -t {target}`",
                    spec.loc,
                )
            else:
                self.result.add_warning(
                    f"codegen target '{target}' is not supported by this processor "
                    f"(supported: {', '.join(CODEGEN_TARGETS)})",
                    spec.loc,
                )

    def _check_extensions(self, sos: SoSDefinition) -> None:
        """Informational diagnostics for extensions this processor does not implement."""
        for name, version in sos.extensions:
            if name not in KNOWN_EXTENSIONS:
                self.result.add_info(
                    f"extension '{name}' is not known to this processor; "
                    f"its declaration is ignored",
                    sos.loc,
                )
            elif version and version not in KNOWN_EXTENSIONS[name]:
                self.result.add_info(
                    f"extension '{name}' is declared with version '{version}'; this "
                    f"processor implements {', '.join(KNOWN_EXTENSIONS[name])}",
                    sos.loc,
                )
        if sos.motivation is not None:
            self.result.add_info(
                "the motivation: block (Appendix C) is not interpreted by this "
                "processor; it is kept as written and passed on by `cadl sim-ir`",
                sos.loc,
            )

    def _check_duties_triggered_by_the_end(self, sos: SoSDefinition) -> None:
        """Warn about an obligation with a deadline whose trigger is the event
        of a lifecycle transition to a terminal state: the instance ends at
        the observation that activates the obligation, which is discharged
        there and never judged (cadl 0.3.55; before, only a run showed it)."""
        def norm(text):
            return " ".join((text or "").split())

        for c in sos.contracts:
            lc = c.lifecycle
            if lc is None or not lc.terminal:
                continue
            ending = {norm(t.on): t.to_state for t in lc.transitions
                      if t.to_state in lc.terminal and t.on}
            for n in c.norms:
                if n.kind != "obligation" or not n.deadline_ms or not n.trigger:
                    continue
                if norm(n.trigger) in ending:
                    self.result.add_warning(
                        f"The obligation '{n.id}' of contract '{c.id}' is triggered by "
                        f"'{norm(n.trigger)}', which also moves the instance to the terminal "
                        f"state {ending[norm(n.trigger)]}: the instance ends at the "
                        f"observation that activates the obligation, which is discharged "
                        f"there and never judged", n.loc,
                    )


def type_check(sos: SoSDefinition) -> TypeCheckResult:
    """Run type checking on a CADL AST and return the result."""
    checker = TypeChecker()
    return checker.check(sos)
