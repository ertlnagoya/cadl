"""Reference-closed groups of the norms of a contract (cadl 0.3.55).

A norms monitor of the Solidity target that does not fit the limits of
the EVM (EIP-170, EIP-3860, EIP-7825) can be split into several monitors,
each of a part of the norms of the contract, that a host gives the same
observations. A part must hold every norm that another norm of the part
acts on, so that each monitor decides its norms as the monitor of the
whole contract does. Two norms are in the same group when

- one is a power whose `effects:` name the other (activate, suspend,
  resume, discharge; N-5);
- one is the reparation of the other (`on_violation.reparation`; N-6) or
  the norm an amendment transforms it into (`on_amendment: transform`);
- both are powers over the same act (the same `content:`): an act is
  unauthorised only when no matching power of the performer is active
  (F.5 step 2), so these powers decide it together;
- both read the same institutional event of a counts-as rule (in
  `trigger:`, `until:` or `content:`).

The groups are the connected parts of these links, over every version of
the contract when the monitor follows versions (a norm keeps its id across
versions). A part takes the counts-as rules whose event one of its norms
reads (a rule keeps no state, so each part applies it alike; the first
part also takes the rules that no norm reads, so that their events are
still emitted), every `assume:` item (a failed assumption excuses the
violations of every norm) and the lifecycle; the `guarantee:` items go to
the first part only. This is the grouping of the IW3IP study
(experiments/combo_constraints/make_splits.py of iw3ip-research), made
automatic.

What a split does not keep: a monitor decides only its own norms, so a
host has to give every part the same observations, the lifecycle state
included; the institutional events of a rule read by several parts are
emitted by each of them.
"""

from __future__ import annotations

from dataclasses import replace

from ..ast_nodes import ContractDef, SoSDefinition


def _text(x: str | None) -> str:
    return (x or "").strip()


def norm_links(contracts: list[ContractDef]) -> list[tuple[str, str]]:
    """The pairs of norm ids that must be in the same part, over the
    versions `contracts` of one contract."""
    links: list[tuple[str, str]] = []
    for c in contracts:
        ids = {n.id for n in c.norms}
        facts = {_text(r.creates) for r in c.counts_as}
        by_act: dict[str, str] = {}
        by_fact: dict[str, str] = {}
        for n in c.norms:
            eff = n.effects
            if eff is not None:
                for target in (*eff.activate, *eff.suspend, *eff.resume, *eff.discharge):
                    if target in ids:
                        links.append((n.id, target))
            ov = n.on_violation
            if ov is not None and ov.reparation in ids:
                links.append((n.id, ov.reparation))
            if n.transform_to and n.transform_to in ids:
                links.append((n.id, n.transform_to))
            if n.kind == "power":
                act = _text(n.content)
                if act in by_act:
                    links.append((by_act[act], n.id))
                else:
                    by_act[act] = n.id
            for t in (n.trigger, n.until, n.content):
                f = _text(t)
                if f in facts:
                    if f in by_fact:
                        links.append((by_fact[f], n.id))
                    else:
                        by_fact[f] = n.id
    return links


def norm_groups(contracts: list[ContractDef]) -> list[list[str]]:
    """The reference-closed groups of the norm ids of `contracts` (the
    versions of one contract, or one contract), in the order of the first
    norm of each group (the norms of the first version first)."""
    order: list[str] = []
    for c in contracts:
        for n in c.norms:
            if n.id not in order:
                order.append(n.id)
    parent = {i: i for i in order}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in norm_links(contracts):
        ra, rb = find(a), find(b)
        if ra != rb:
            # the root is the norm that comes first
            if order.index(rb) < order.index(ra):
                ra, rb = rb, ra
            parent[rb] = ra
    groups: dict[str, list[str]] = {}
    for i in order:
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def part_of(contract: ContractDef, norms: list[str], first: bool) -> ContractDef:
    """The contract restricted to the norms `norms` (see the module text)."""
    keep = set(norms)
    kept = [n for n in contract.norms if n.id in keep]
    read = {_text(t) for n in kept for t in (n.trigger, n.until, n.content)}
    read_any = {_text(t) for n in contract.norms for t in (n.trigger, n.until, n.content)}
    rules = [r for r in contract.counts_as
             if _text(r.creates) in read or (first and _text(r.creates) not in read_any)]
    return replace(contract, norms=kept, counts_as=rules,
                   guarantee=list(contract.guarantee) if first else [])


def sos_with(sos: SoSDefinition, contract: ContractDef) -> SoSDefinition:
    """A copy of `sos` whose contract of the id of `contract` is `contract`."""
    return replace(sos, contracts=[contract if c.id == contract.id else c
                                   for c in sos.contracts])
