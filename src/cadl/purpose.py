"""Purpose extension (Appendix M, purpose 0.1): protected interests and legal basis.

The extension adds to ``sos:`` the keys ``sources:`` (the documents a rule
rests on, each version of a provision a source of its own, with the period
in which it is in force) and ``interests:`` (the values the rules protect,
with the metrics that measure them as benchmarks), to a contract and a norm
the keys ``serves:`` and ``basis:``, and to a metric and an amendable
parameter (Appendix K) the key ``basis:``. From them this module computes,
for every norm, the interests it serves and the provisions it rests on
(M.4), and

- :func:`check` applies the rules M-0 to M-13 of M.5;
- :func:`report` is what `cadl purpose-report` prints (M.6);
- :func:`diff_findings` is the addition of M.7 to `cadl amend-diff`, and
  :func:`strip` removes the keys from the comparison of K.7 (M.11);
- :func:`impact` is what `cadl purpose-impact` prints (M.8);
- :func:`ir` is the IR addition of M.9.

The keys are annotations: they change no verdict of Appendix F, no state
machine of Appendix E and no generated monitor. They are kept apart from
the AST (``SoSDefinition.purpose`` holds the ``sos:`` mapping as the YAML
loader read it) and are interpreted only when the file declares
``purpose: 0.1`` together with ``norms: 0.1``.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from typing import Any, Optional

from .ast_nodes import SoSDefinition

PURPOSE_EXTENSION = ("purpose", "0.1")
SOURCE_KINDS = ("statute", "regulation", "finding", "guideline", "standard", "permit",
                "case", "internal")
BASIS_ROLES = ("direct", "delegated", "interpretation", "finding")
INTEREST_KINDS = ("legal", "stakeholder")
_SOURCE_KEYS = ("id", "title", "kind", "jurisdiction", "uri", "in_force", "delegated_by")
_INTEREST_KEYS = ("id", "text", "kind", "holder", "basis", "benchmarks", "unmeasured")
_BASIS_KEYS = ("source", "provision", "role", "note")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_AT_NORM_RE = re.compile(r"contracts\.([A-Za-z_][A-Za-z0-9_]*)\.norms\.([A-Za-z_][A-Za-z0-9_]*)")
_KEYS = ("serves", "basis")


class PurposeError(Exception):
    """A file for which `cadl purpose-report` or `cadl purpose-impact` has
    nothing to report."""


# --- The keys as written -----------------------------------------------------

class PurposeRaw:
    """``SoSDefinition.purpose``: the ``sos:`` mapping as the YAML loader
    read it. Not a dataclass on purpose: the code generators do not walk it."""

    __slots__ = ("sos",)

    def __init__(self, sos: dict) -> None:
        self.sos = sos

    def used(self) -> list:
        s = self.sos
        keys = [f"{k}:" for k in ("sources", "interests") if s.get(k) is not None]
        found = set()
        for c in _list(s.get("contracts")):
            found.update(k for k in _KEYS if c.get(k) is not None)
            for n in _list(c.get("norms")):
                found.update(k for k in _KEYS if n.get(k) is not None)
        if any(m.get("basis") is not None for m in _list(s.get("metrics"))):
            found.add("basis")
        am = s.get("amendment")
        if isinstance(am, dict) and any(p.get("basis") is not None
                                        for p in _list(am.get("parameters"))):
            found.add("basis")
        return keys + [f"{k}:" for k in _KEYS if k in found]

    def __repr__(self) -> str:
        return f"PurposeRaw({self.used()})"


def _list(v: Any) -> list:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def read_raw(sos_data: Any) -> Optional[PurposeRaw]:
    """Parser hook: the ``sos:`` mapping when the file uses a key of the
    extension, None otherwise. A key whose value is null counts as absent.
    Read whether or not ``purpose: 0.1`` is declared."""
    if not isinstance(sos_data, dict):
        return None
    raw = PurposeRaw(sos_data)
    return raw if raw.used() else None


def purpose_declared(sos: SoSDefinition) -> bool:
    """True when the file declares ``purpose: 0.1`` under ``extensions:``."""
    return PURPOSE_EXTENSION in sos.extensions


def purpose_active(sos: SoSDefinition) -> bool:
    """True when the keys of the extension are interpreted: ``purpose: 0.1``
    is declared together with ``norms: 0.1``, which it requires (M-1)."""
    from .norms import norms_declared
    return purpose_declared(sos) and norms_declared(sos)


# --- The model (M.4) ---------------------------------------------------------

@dataclass
class NormPurpose:
    id: str
    contract: str
    kind: str
    raw: dict
    serves: list
    serves_from: str   # norm | contract | power:<id> | none
    basis: list
    basis_from: str    # norm | contract | none


class _Model:
    def __init__(self, sos: SoSDefinition) -> None:
        raw = getattr(sos, "purpose", None)
        self.sos_def = sos
        self.s: dict = raw.sos if raw is not None else {}
        self.sources = {str(x.get("id")): x for x in _list(self.s.get("sources"))}
        self.interests = {str(x.get("id")): x for x in _list(self.s.get("interests"))}
        self.metrics = {m.id: m for m in sos.metrics}
        self.metrics_raw = {str(x.get("id")): x for x in _list(self.s.get("metrics"))}
        am = self.s.get("amendment")
        self.parameters = _list(am.get("parameters")) if isinstance(am, dict) else []
        eff = am.get("effective") if isinstance(am, dict) else None
        self.effective_at = _date(eff.get("at")) if isinstance(eff, dict) else None
        self.norms: dict[str, NormPurpose] = {}
        self.contracts: dict[str, dict] = {}
        activated_by: dict[str, str] = {}
        for c in _list(self.s.get("contracts")):
            cid = str(c.get("id"))
            self.contracts[cid] = c
            for n in _list(c.get("norms")):
                effects = n.get("effects") if isinstance(n.get("effects"), dict) else {}
                for t in effects.get("activate") or []:
                    activated_by.setdefault(str(t), str(n.get("id")))
                if n.get("serves") is not None:
                    serves, sf = _strs(n["serves"]), "norm"
                elif c.get("serves") is not None:
                    serves, sf = _strs(c["serves"]), "contract"
                else:
                    serves, sf = [], "none"
                if n.get("basis") is not None:
                    basis, bf = _basis(n["basis"]), "norm"
                elif c.get("basis") is not None:
                    basis, bf = _basis(c["basis"]), "contract"
                else:
                    basis, bf = [], "none"
                nid = str(n.get("id"))
                self.norms[nid] = NormPurpose(nid, cid, str(n.get("kind", "")), n,
                                              serves, sf, basis, bf)
        # A norm activated by a power serves what the power serves (M.4),
        # to the fixed point.
        changed = True
        while changed:
            changed = False
            for nid, pid in activated_by.items():
                n, p = self.norms.get(nid), self.norms.get(pid)
                if n is None or p is None:
                    continue
                extra = [x for x in p.serves if x not in n.serves]
                if extra:
                    n.serves = n.serves + extra
                    if n.serves_from == "none":
                        n.serves_from = f"power:{pid}"
                    changed = True

    def legal(self) -> list:
        return [k for k, v in self.interests.items() if v.get("kind", "legal") == "legal"]

    def norms_at(self, paths: Any) -> list:
        out = []
        for p in paths if isinstance(paths, list) else [paths]:
            m = _AT_NORM_RE.match(str(p))
            if m and m.group(2) in self.norms:
                out.append(m.group(2))
        return out


def _strs(v: Any) -> list:
    return [str(x) for x in v] if isinstance(v, list) else []


def _basis(v: Any) -> list:
    return [b for b in v if isinstance(b, dict) and b.get("source") is not None] \
        if isinstance(v, list) else []


def _date(v: Any) -> Optional[_dt.date]:
    if v is None:
        return None
    if isinstance(v, _dt.datetime):
        return v.date()
    if isinstance(v, _dt.date):
        return v
    try:
        return _dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _is_date(v: Any) -> bool:
    if isinstance(v, _dt.date):
        return True
    return isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) is not None \
        and _date(v) is not None


def _in_force(src: dict, day: _dt.date) -> bool:
    f = src.get("in_force") if isinstance(src.get("in_force"), dict) else {}
    lo, hi = _date(f.get("from")), _date(f.get("until"))
    return (lo is None or lo <= day) and (hi is None or day < hi)


def _role(b: dict) -> str:
    return str(b.get("role", "direct"))


def _fmt_basis(basis: list) -> str:
    return ", ".join(f"{s}{(' ' + p) if p else ''}" for s, p, _ in _basis_key(basis)) or "(none)"


def _basis_key(basis: list) -> list:
    return sorted((str(b["source"]), str(b.get("provision", "") or ""), _role(b)) for b in basis)


def _norm_where(n: NormPurpose) -> str:
    return f"contracts.{n.contract}.norms.{n.id}"


# --- Static semantics (M.5) --------------------------------------------------

def keys_used(sos: SoSDefinition) -> list:
    raw = getattr(sos, "purpose", None)
    return raw.used() if raw is not None else []


def check(sos: SoSDefinition) -> list:
    """The findings of M.5 as (level, message) pairs: M-0 for a file that
    uses the keys without declaring the extension, M-1 to M-4 (errors) and,
    when there is no error, M-6 to M-13 (warnings)."""
    used = keys_used(sos)
    if not purpose_declared(sos):
        if used:
            return [("warning",
                     f"The file uses {', '.join(used)} of the purpose extension without "
                     f"declaring 'purpose: 0.1' under extensions:; they are undeclared "
                     f"extension keys and are not interpreted (Appendix M, M-0)")]
        return []
    from .norms import norms_declared
    if not norms_declared(sos):
        return [("error", "The file declares 'purpose: 0.1' without 'norms: 0.1'; the "
                          "purpose extension requires the norms extension, and its keys are "
                          "not interpreted (Appendix M, M-1)")]
    m = _Model(sos)
    out: list = []

    def err(rule: str, where: str, msg: str) -> None:
        out.append(("error", f"{where}: {msg} (Appendix M, {rule})"))

    def warn(rule: str, where: str, msg: str) -> None:
        out.append(("warning", f"{where}: {msg} (Appendix M, {rule})"))

    # M-2 ids
    seen: dict = {}
    for section in ("sources", "interests"):
        value = m.s.get(section)
        if value is not None and not isinstance(value, list):
            err("M-2", section, "must be a sequence")
            continue
        for i, item in enumerate(value or []):
            if not isinstance(item, dict) or item.get("id") is None:
                err("M-2", f"{section}[{i}]", "an entry needs id:")
                continue
            k = str(item["id"])
            if not _IDENTIFIER_RE.fullmatch(k):
                err("M-2", f"{section}.{k}", "id is not an identifier: use ASCII letters, "
                                             "digits and '_' only, not starting with a digit")
            if k in seen:
                err("M-2", f"{section}.{k}", f"the id is already declared under {seen[k]}:")
            seen.setdefault(k, section)
    # M-3 sources
    for sid, s in m.sources.items():
        w = f"sources.{sid}"
        unknown = sorted(set(map(str, s)) - set(_SOURCE_KEYS))
        if unknown:
            err("M-3", w, f"unknown key(s) {', '.join(unknown)}")
        if not s.get("title"):
            err("M-3", w, "title: is required")
        if s.get("kind") not in SOURCE_KINDS:
            err("M-3", w, f"kind '{s.get('kind')}' is not one of {', '.join(SOURCE_KINDS)}")
        f = s.get("in_force")
        if f is not None:
            if not isinstance(f, dict) or set(map(str, f)) - {"from", "until"}:
                err("M-3", w, "in_force: takes from: and until:")
            else:
                bad = [k for k in ("from", "until") if k in f and not _is_date(f[k])]
                if bad:
                    err("M-3", w, f"in_force.{bad[0]} must be a date YYYY-MM-DD")
                elif "from" in f and "until" in f and not _date(f["from"]) < _date(f["until"]):
                    err("M-3", w, "in_force.from must be before in_force.until")
        d = s.get("delegated_by")
        if d is not None and str(d) not in m.sources:
            err("M-3", w, f"delegated_by '{d}' is not a declared source")

    # M-4 references
    def basis_list(where: str, v: Any) -> None:
        if not isinstance(v, list):
            err("M-4", where, "basis: must be a sequence")
            return
        for i, b in enumerate(v):
            wb = f"{where}.basis[{i}]"
            if not isinstance(b, dict) or b.get("source") is None:
                err("M-4", wb, "an entry needs source:")
                continue
            if str(b["source"]) not in m.sources:
                err("M-4", wb, f"source '{b['source']}' is not declared under sources:")
            if _role(b) not in BASIS_ROLES:
                err("M-4", wb, f"role '{_role(b)}' is not one of {', '.join(BASIS_ROLES)}")
            unknown = sorted(set(map(str, b)) - set(_BASIS_KEYS))
            if unknown:
                err("M-4", wb, f"unknown key(s) {', '.join(unknown)}")

    def serves_list(where: str, v: Any) -> None:
        if not isinstance(v, list):
            err("M-4", where, "serves: must be a sequence")
            return
        for x in v:
            if str(x) not in m.interests:
                err("M-4", where, f"serves '{x}', which is not declared under interests:")

    actors = {str(a.id.name) for a in sos.actors}
    for iid, it in m.interests.items():
        w = f"interests.{iid}"
        unknown = sorted(set(map(str, it)) - set(_INTEREST_KEYS))
        if unknown:
            err("M-4", w, f"unknown key(s) {', '.join(unknown)}")
        if not it.get("text"):
            err("M-4", w, "text: is required")
        if it.get("kind", "legal") not in INTEREST_KINDS:
            err("M-4", w, f"kind '{it.get('kind')}' is not one of {', '.join(INTEREST_KINDS)}")
        h = it.get("holder")
        if h is not None and str(h) != "public" and str(h).split("[")[0] not in actors:
            err("M-4", w, f"holder '{h}' is neither public nor a declared actor")
        bm = it.get("benchmarks")
        if bm is not None and not isinstance(bm, list):
            err("M-4", w, "benchmarks: must be a sequence")
        for b in bm if isinstance(bm, list) else []:
            if str(b) not in m.metrics:
                err("M-4", w, f"benchmark '{b}' is not a declared metric")
        if it.get("basis") is not None:
            basis_list(w, it["basis"])
    for cid, c in m.contracts.items():
        if c.get("serves") is not None:
            serves_list(f"contracts.{cid}", c["serves"])
        if c.get("basis") is not None:
            basis_list(f"contracts.{cid}", c["basis"])
    for n in m.norms.values():
        if n.raw.get("serves") is not None:
            serves_list(_norm_where(n), n.raw["serves"])
        if n.raw.get("basis") is not None:
            basis_list(_norm_where(n), n.raw["basis"])
    for mid, x in m.metrics_raw.items():
        if x.get("basis") is not None:
            basis_list(f"metrics.{mid}", x["basis"])
    for p in m.parameters:
        if p.get("basis") is not None:
            basis_list(f"amendment.parameters.{p.get('id')}", p["basis"])
    if out:
        return out

    legal = m.legal()
    for n in m.norms.values():
        if not n.serves:
            warn("M-6", _norm_where(n), "the norm serves no interest: neither the norm, its "
                                        "contract nor a power that activates it says serves:")
    for iid in legal:
        it = m.interests[iid]
        if not it.get("benchmarks") and not it.get("unmeasured"):
            warn("M-7", f"interests.{iid}", "the interest has no benchmarks: and does not say "
                                            "why in unmeasured:")
    served = {x for n in m.norms.values() for x in n.serves}
    for iid in legal:
        if iid not in served:
            warn("M-8", f"interests.{iid}", "no norm serves this interest")
    if m.sources:
        for n in m.norms.values():
            if not n.basis:
                warn("M-9", _norm_where(n), "the norm has no basis:")
    if m.effective_at is not None:
        for where, basis in _all_basis(m):
            reported = set()
            for b in basis:
                sid = str(b["source"])
                if sid in reported or _in_force(m.sources[sid], m.effective_at):
                    continue
                reported.add(sid)
                f = m.sources[sid].get("in_force") or {}
                warn("M-10", where,
                     f"source '{sid}' is not in force on {m.effective_at.isoformat()}, when "
                     f"this version takes effect (amendment.effective.at); it is in force "
                     f"from {f.get('from', '-')} until {f.get('until', '-')}")
    for n in m.norms.values():
        if n.basis and all(_role(b) == "finding"
                           or m.sources[str(b["source"])].get("kind") == "finding"
                           for b in n.basis):
            warn("M-11", _norm_where(n), "every basis of the norm is a finding, which "
                                         "obliges no one")
    for iid, it in m.interests.items():
        for b in it.get("benchmarks") or []:
            md = m.metrics[str(b)]
            if not md.formula or md.target is None:
                warn("M-12", f"metrics.{b}", f"a benchmark of the interest '{iid}' without "
                                             f"formula: or target:")
    measured = {k for k in legal if m.interests[k].get("benchmarks")}
    for p in m.parameters:
        if p.get("safety") is not True:
            continue
        hit = m.norms_at(p.get("at") or [])
        if hit and not any(set(m.norms[x].serves) & measured for x in hit):
            warn("M-13", f"amendment.parameters.{p.get('id')}",
                 "a safety parameter whose norms serve no legal interest with benchmarks; "
                 "that a change of it does not make the protection worse cannot be measured")
    return out


def _all_basis(m: _Model):
    for iid, it in m.interests.items():
        if it.get("basis"):
            yield f"interests.{iid}", _basis(it["basis"])
    for n in m.norms.values():
        if n.basis:
            yield _norm_where(n), n.basis
    for mid, x in m.metrics_raw.items():
        if x.get("basis"):
            yield f"metrics.{mid}", _basis(x["basis"])
    for p in m.parameters:
        if p.get("basis"):
            yield f"amendment.parameters.{p.get('id')}", _basis(p["basis"])


def _require(sos: SoSDefinition) -> _Model:
    if not purpose_declared(sos):
        raise PurposeError("the file does not declare 'purpose: 0.1' under extensions:")
    if not purpose_active(sos):
        raise PurposeError("the file declares 'purpose: 0.1' without 'norms: 0.1' (M-1)")
    errors = [msg for level, msg in check(sos) if level == "error"]
    if errors:
        raise PurposeError("; ".join(errors))
    return _Model(sos)


# --- Report (M.6) ------------------------------------------------------------

def report(sos: SoSDefinition) -> dict:
    """The counts and the table of interests and norms of M.6."""
    m = _require(sos)
    norms = list(m.norms.values())
    by_source: dict = {}
    for n in norms:
        for b in n.basis:
            lst = by_source.setdefault(str(b["source"]), [])
            if n.id not in lst:
                lst.append(n.id)
    return {
        "effective_at": m.effective_at.isoformat() if m.effective_at else None,
        "norms": len(norms),
        "norms_with_serves": sum(1 for n in norms if n.serves),
        "serves_inherited": sum(1 for n in norms if n.serves and n.serves_from != "norm"),
        "norms_with_basis": sum(1 for n in norms if n.basis),
        "interests": [
            {"id": iid, "kind": it.get("kind", "legal"), "holder": it.get("holder"),
             "benchmarks": _strs(it.get("benchmarks")), "unmeasured": it.get("unmeasured"),
             "served_by": [n.id for n in norms if iid in n.serves]}
            for iid, it in m.interests.items()
        ],
        "norms_by_source": by_source,
    }


def format_report_text(r: dict) -> str:
    lines = [f"{r['file']} (takes effect {r['effective_at'] or '-'})",
             f"norms: {r['norms']}; serving an interest: {r['norms_with_serves']} "
             f"(inherited: {r['serves_inherited']}); with a basis: {r['norms_with_basis']}"]
    for it in r["interests"]:
        bm = ", ".join(it["benchmarks"]) or (f"unmeasured: {it['unmeasured']}"
                                             if it["unmeasured"] else "no benchmark")
        lines.append(f"  {it['id']} [{it['kind']}, {it['holder'] or '-'}]: "
                     f"{len(it['served_by'])} norm(s); {bm}")
        for n in it["served_by"]:
            lines.append(f"      {n}")
    if r["norms_by_source"]:
        lines.append("norms by source:")
        for sid, ns in r["norms_by_source"].items():
            lines.append(f"  {sid}: {', '.join(ns)}")
    return "\n".join(lines)


# --- Impact of a change of a source (M.8) ------------------------------------

def impact(sos: SoSDefinition, source: str, provision: Optional[str] = None) -> dict:
    """What a change of ``source`` (at the provisions beginning with
    ``provision``) may affect (M.8)."""
    m = _require(sos)
    if source not in m.sources:
        raise PurposeError(f"source '{source}' is not declared under sources:")
    derived: list = []
    frontier = [source]
    while frontier:
        cur = frontier.pop()
        for x, s in m.sources.items():
            if str(s.get("delegated_by")) == cur and x not in derived and x != source:
                derived.append(x)
                frontier.append(x)

    def match(b: dict) -> bool:
        sid = str(b["source"])
        if sid in derived:
            return True
        if sid != source:
            return False
        if provision is None:
            return True
        p = str(b.get("provision", "") or "")
        return p == "" or p.startswith(provision) or provision.startswith(p)

    norms = [n.id for n in m.norms.values() if any(match(b) for b in n.basis)]
    contracts = list(dict.fromkeys(m.norms[x].contract for x in norms))
    interests = list(dict.fromkeys(i for x in norms for i in m.norms[x].serves))
    benchmarks = list(dict.fromkeys(b for i in interests
                                    for b in _strs(m.interests[i].get("benchmarks"))))
    params = [str(p.get("id")) for p in m.parameters
              if set(m.norms_at(p.get("at") or [])) & set(norms)
              or any(match(b) for b in _basis(p.get("basis")))]
    metrics = [mid for mid, x in m.metrics_raw.items() if any(match(b) for b in _basis(x.get("basis")))]
    return {"source": source, "provision": provision, "delegated_sources": sorted(derived),
            "norms": norms, "contracts": contracts, "interests": interests,
            "benchmarks": benchmarks, "metrics": metrics, "parameters": params}


def format_impact_text(r: dict) -> str:
    head = f"{r['source']}{(' ' + r['provision']) if r['provision'] else ''}"
    lines = [f"a change of {head} may affect:"]
    for k in ("delegated_sources", "norms", "contracts", "interests", "benchmarks",
              "metrics", "parameters"):
        lines.append(f"  {k}: {', '.join(r[k]) or '-'}")
    return "\n".join(lines)


# --- Two versions (M.7, M.11) ------------------------------------------------

def strip(sos_raw: Any) -> Any:
    """The ``sos:`` mapping without the keys of the extension, for the
    comparison of K.7 (M.11). Changes the mapping in place and returns it."""
    if not isinstance(sos_raw, dict):
        return sos_raw
    for k in ("sources", "interests"):
        sos_raw.pop(k, None)
    for c in _list(sos_raw.get("contracts")):
        for k in _KEYS:
            c.pop(k, None)
        for n in _list(c.get("norms")):
            for k in _KEYS:
                n.pop(k, None)
    for x in _list(sos_raw.get("metrics")):
        x.pop("basis", None)
    am = sos_raw.get("amendment")
    if isinstance(am, dict):
        for p in _list(am.get("parameters")):
            p.pop("basis", None)
    return sos_raw


def _content(n: NormPurpose) -> dict:
    return {k: v for k, v in n.raw.items() if k not in _KEYS}


def diff_findings(old: SoSDefinition, new: SoSDefinition) -> list:
    """The findings of M.7 (M-14 to M-16) and the changes of sources:, as
    dicts {level, kind, text[, location]} in the form of `cadl amend-diff`.
    Empty unless both versions interpret the keys of the extension."""
    if not (purpose_active(old) and purpose_active(new)):
        return []
    if any(level == "error" for level, _ in check(old) + check(new)):
        return [{"level": "warning", "kind": "purpose_unchecked",
                 "text": "a version has errors of the purpose extension (Appendix M); "
                            "the interests and the basis are not compared"}]
    a, b = _Model(old), _Model(new)
    out: list = []

    def add(level: str, kind: str, rule: str, where: str, msg: str) -> None:
        out.append({"level": level, "kind": kind, "location": where,
                    "text": f"{where}: {msg} (Appendix M, {rule})"})

    la, lb = set(a.legal()), set(b.legal())
    for k in b.legal():
        if k not in la:
            add("info", "interest_added", "M-14", f"interests.{k}", "a legal interest is added")
    for k in a.legal():
        if k not in lb:
            add("warning", "interest_removed", "M-14", f"interests.{k}",
                "a legal interest is removed")
    for k in a.legal():
        if k not in lb:
            continue
        sa = [n.id for n in a.norms.values() if k in n.serves]
        sb = [n.id for n in b.norms.values() if k in n.serves]
        gained = [x for x in sb if x not in sa]
        lost = [x for x in sa if x not in sb]
        if gained:
            add("info", "interest_coverage", "M-14", f"interests.{k}",
                f"norms that now serve it: {', '.join(gained)}")
        if lost:
            none = not sb
            add("warning" if none else "info", "interest_coverage", "M-14", f"interests.{k}",
                f"norms that no longer serve it: {', '.join(lost)}"
                + ("; no norm serves it any more" if none else ""))
        dropped = [x for x in _strs(a.interests[k].get("benchmarks"))
                   if x not in _strs(b.interests[k].get("benchmarks"))]
        if dropped:
            add("warning", "benchmark_dropped", "M-14", f"interests.{k}",
                f"benchmarks dropped: {', '.join(dropped)}")
    for nid, na in a.norms.items():
        nb = b.norms.get(nid)
        if nb is None:
            continue
        same_content = _content(na) == _content(nb)
        same_basis = _basis_key(na.basis) == _basis_key(nb.basis)
        where = _norm_where(nb)
        if same_content and not same_basis:
            add("info", "basis_replaced", "M-15", where,
                f"the content is unchanged and the basis is replaced: "
                f"{_fmt_basis(na.basis)} -> {_fmt_basis(nb.basis)}")
        elif not same_content and same_basis and na.basis:
            ca, cb = _content(na), _content(nb)
            keys = sorted(str(k) for k in set(ca) | set(cb) if ca.get(k) != cb.get(k))
            add("warning", "content_changed_same_basis", "M-16", where,
                f"{', '.join(keys)} changed under the same basis {_fmt_basis(nb.basis)}: a "
                f"change of interpretation or of the model; record why (Appendix L)")
    for sid in b.sources:
        if sid not in a.sources:
            add("info", "source_added", "M.7", f"sources.{sid}", "a source is added")
        elif a.sources[sid] != b.sources[sid]:
            add("warning", "source_changed", "M.7", f"sources.{sid}",
                "the declaration of the source changes; a source is one version of a "
                "document, so a new version is declared as a new source")
    for sid in a.sources:
        if sid not in b.sources:
            add("info", "source_removed", "M.7", f"sources.{sid}", "a source is removed")
    return out


# --- IR addition (M.9) -------------------------------------------------------

def ir(sos: SoSDefinition) -> Optional[dict]:
    """The key ``purpose`` of the IR (M.9), or None when the extension is
    not active or the file has an error of the extension."""
    if not purpose_active(sos) or any(level == "error" for level, _ in check(sos)):
        return None
    m = _Model(sos)

    def basis_ir(basis: list) -> list:
        return [{"source": str(b["source"]),
                 **({"provision": str(b["provision"])} if b.get("provision") is not None else {}),
                 "role": _role(b),
                 **({"note": str(b["note"])} if b.get("note") is not None else {})}
                for b in basis]

    return {
        "version": PURPOSE_EXTENSION[1],
        "sources": [
            {k: (str(v) if not isinstance(v, dict) else {kk: str(vv) for kk, vv in v.items()})
             for k, v in s.items()}
            for s in m.sources.values()
        ],
        "interests": [
            {"id": iid, "text": str(it.get("text")), "kind": it.get("kind", "legal"),
             "holder": None if it.get("holder") is None else str(it["holder"]),
             "benchmarks": _strs(it.get("benchmarks")),
             "unmeasured": None if it.get("unmeasured") is None else str(it["unmeasured"]),
             "basis": basis_ir(_basis(it.get("basis")))}
            for iid, it in m.interests.items()
        ],
        "norms": {
            n.id: {"contract": n.contract, "serves": n.serves, "serves_from": n.serves_from,
                   "basis": basis_ir(n.basis), "basis_from": n.basis_from}
            for n in m.norms.values()
        },
    }


def norm_purposes(sos: SoSDefinition) -> dict:
    """``{contract id: {norm id: {"serves": [...], "basis": [...]}}}``: the
    interests and the basis of every norm as the IR gives them (M.9), for
    a runtime that writes a verdict of a norm to a trace. Empty when the
    extension is not active or the file has an error of it."""
    r = ir(sos)
    if r is None:
        return {}
    out: dict = {}
    for nid, n in r["norms"].items():
        out.setdefault(n["contract"], {})[nid] = {
            "serves": list(n["serves"]), "basis": [dict(b) for b in n["basis"]]}
    return out
