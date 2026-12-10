"""An assurance case in GSN that the norms of a model hold, assembled from
what the tools found: `cadl verify`, the JSON reports of `cadl norms-check`,
the summaries of the behaviour simulator (`cadl sim-gen -t behaviour`) and a
decision record (`cadl decisions-verify`).

The argument has a fixed shape. The top goal is that the norms of the model
hold. Under purpose 0.1 it is argued over the interests that the norms
serve (M.6), otherwise over the contracts. Each norm has one goal, shared by
the interests it serves, supported by the evidence about it: a solution for
what the evidence shows, a counter node for what it shows against the goal,
and an undeveloped goal where there is no evidence. The consistency of the
assumptions and guarantees (verify) and the record of the changes (the
decision record) are goals of their own. Every node is written by the tool
(`by: tool`); a person who adopts the case adds the justifications.

The nodes follow the `gsn.yaml` of cadl-robot-town: ``id``, ``type`` (goal,
strategy, solution, context, assumption, justification, counter),
``text``, ``supported_by``, ``in_context_of``, ``by``, and here also
``ref`` (the file or check a node rests on) and ``undeveloped``."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

FORMAT = "cadl-assurance-gsn/1"


class AssuranceError(Exception):
    """An input that cannot be read."""


class GSN:
    def __init__(self) -> None:
        self.nodes: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.count: dict[str, int] = defaultdict(int)

    def add(self, kind: str, prefix: str, text: str, parent: Optional[str] = None,
            link: str = "supported_by", ref: Optional[str] = None,
            undeveloped: bool = False) -> str:
        self.count[prefix] += 1
        nid = f"{prefix}{self.count[prefix]}"
        node: dict[str, Any] = {"id": nid, "type": kind, "text": text, "by": "tool"}
        if ref:
            node["ref"] = ref
        if undeveloped:
            node["undeveloped"] = True
        self.nodes.append(node)
        self.by_id[nid] = node
        if parent:
            self.link(parent, nid, link)
        return nid

    def link(self, parent: str, child: str, link: str = "supported_by") -> None:
        lst = self.by_id[parent].setdefault(link, [])
        if child not in lst:
            lst.append(child)

    def goal(self, text, parent=None, **k):
        return self.add("goal", "G", text, parent, **k)

    def strategy(self, text, parent, **k):
        return self.add("strategy", "S", text, parent, **k)

    def solution(self, text, parent, ref=None):
        return self.add("solution", "Sn", text, parent, ref=ref)

    def context(self, text, parent, ref=None):
        return self.add("context", "C", text, parent, "in_context_of", ref=ref)

    def assumption(self, text, parent, ref=None):
        return self.add("assumption", "A", text, parent, "in_context_of", ref=ref)

    def counter(self, text, parent, ref=None):
        return self.add("counter", "X", text, parent, "in_context_of", ref=ref)


# --- reading the evidence ---------------------------------------------------

def _json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise AssuranceError(f"cannot read {path}: {e}") from e


def read_norms_check(paths: list) -> dict:
    """contract -> {"files": [...], "norms": {id: [rows]}, "conflicts":
    [(a, b, confirmed)], "findings": [...], "error": text or None}. The
    reports of one contract (slices, instances) are merged."""
    out: dict[str, dict] = {}
    for p in paths:
        d = _json(p)
        if not isinstance(d, dict) or "contract" not in d:
            raise AssuranceError(f"{p}: not a report of `cadl norms-check --format json`")
        c = out.setdefault(d["contract"], {"files": [], "norms": defaultdict(list),
                                           "conflicts": [], "findings": [], "error": None})
        c["files"].append(str(p))
        if d.get("error"):
            c["error"] = d["error"]
        for n in d.get("norms") or []:
            c["norms"][str(n["id"]).split("@")[0]].append(n)
        for k in d.get("conflicts") or []:
            names = [str(x).split("@")[0] for x in k.get("norms", [])]
            if len(names) == 2:
                c["conflicts"].append((names[0], names[1], bool(k.get("confirmed"))))
        c["findings"] += [f for f in d.get("findings") or [] if f not in c["findings"]]
    return out


def read_simulations(paths: list) -> dict:
    """(contract, norm) -> {"injected", "detected", "cancelled", "missed",
    "scenarios", "file"}; and contract -> {norm: unexpected count} under
    the key None."""
    per: dict = defaultdict(lambda: {"injected": 0, "detected": 0, "cancelled": 0,
                                     "missed": 0, "scenarios": [], "files": []})
    unexpected: dict = defaultdict(lambda: defaultdict(int))
    baseline: dict = {}
    for p in paths:
        d = _json(p)
        if not isinstance(d, dict):
            raise AssuranceError(f"{p}: not a summary.json of the behaviour simulator")
        for cid, rows in d.items():
            if not isinstance(rows, list):
                raise AssuranceError(f"{p}: not a summary.json of the behaviour simulator")
            for r in rows:
                faults = r.get("faults") or []
                if not faults:
                    baseline[cid] = baseline.get(cid, 0) + int(r.get("instances", 0))
                for nid in faults:
                    a = per[(cid, nid)]
                    for f in ("injected", "detected", "cancelled", "missed"):
                        a[f] += int(r.get(f, 0))
                    a["scenarios"].append(r.get("scenario", "+".join(faults)))
                    if str(p) not in a["files"]:
                        a["files"].append(str(p))
                for nid, k in (r.get("unexpected") or {}).items():
                    unexpected[cid][nid] += int(k)
    return {"per_norm": dict(per), "unexpected": {c: dict(v) for c, v in unexpected.items()},
            "baseline": baseline}


# --- the argument -----------------------------------------------------------

def _short(names, n: int = 5) -> str:
    names = list(names)
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def _design_evidence(g: GSN, goal: str, norm, nc: Optional[dict]) -> bool:
    """Solutions and counters from norms-check; False when it has nothing
    about the norm."""
    if nc is None:
        return False
    rows = nc["norms"].get(norm.id)
    ref = ", ".join(nc["files"])
    if not rows:
        if nc["error"]:
            g.counter(f"norms-check did not finish on this contract: {nc['error']}", goal, ref)
        return False
    modelled = [r for r in rows if r.get("status") == "model"]
    if not modelled:
        reason = next((r.get("reason") for r in rows if r.get("reason")), "")
        g.counter(f"norms-check does not model {norm.id}" + (f": {reason}" if reason else ""),
                  goal, ref)
        return True

    def answer(r, key):
        v = r.get(key)
        return v.get("answer") if isinstance(v, dict) else v

    def anyof(key):
        vals = [answer(r, key) for r in modelled if answer(r, key) is not None]
        return None if not vals else any(v is True for v in vals)

    shown, against = [], []
    if anyof("activatable") is False:
        against.append("it is never activated")
    if norm.kind in ("obligation", "prohibition"):
        for key, word in (("violable", "violated"), ("fulfillable", "fulfilled")):
            v = anyof(key)
            if v:
                shown.append(f"can be {word}")
            elif v is False:
                against.append(f"it can never be {word}")
        if any(answer(r, "keepable") is False for r in modelled):
            against.append("it can be activated in a state from which every continuation "
                           "violates it")
        if anyof("reparation"):
            shown.append("its reparation can be activated")
    elif norm.kind == "power":
        v = anyof("exercisable")
        if v:
            shown.append("can be exercised")
        elif v is False:
            against.append("it is never exercised")
    elif anyof("activatable"):
        shown.append("can be activated")
    conflicts = sorted({(b if a == norm.id else a, ok) for a, b, ok in nc["conflicts"]
                        if norm.id in (a, b)})
    for other, confirmed in conflicts:
        against.append(f"it is in conflict with {other}"
                       + ("" if confirmed else " (not confirmed on a trace)"))
    if shown or not against:
        g.solution(f"norms-check: {norm.id} " + (", ".join(shown) or "modelled")
                   + ("; no conflict" if not conflicts else ""), goal, ref)
    for a in against:
        g.counter(f"norms-check: {norm.id}: {a}", goal, ref)
    return True


def _run_evidence(g: GSN, goal: str, cid: str, norm, sim: Optional[dict]) -> bool:
    if sim is None or norm.kind not in ("obligation", "prohibition"):
        return False
    a = sim["per_norm"].get((cid, norm.id))
    if not a or not a["injected"]:
        return False
    ref = ", ".join(a["files"])
    if a["missed"]:
        g.counter(f"simulation: {a['missed']} of {a['injected']} instances in which "
                  f"{norm.id} was broken ended with it fulfilled", goal, ref)
    if a["detected"]:
        g.solution(f"simulation: the monitor reported the violation in {a['detected']} of "
                   f"{a['injected']} instances in which {norm.id} was broken "
                   f"({_short(sorted(set(a['scenarios'])), 3)})", goal, ref)
    if a["cancelled"]:
        g.context(f"simulation: in {a['cancelled']} instances the broken norm was discharged "
                  f"or the instance ended before its deadline", goal, ref)
    return True


def build(sos, model_path: Optional[Path] = None, verify_results: Optional[list] = None,
          norms_check: Optional[dict] = None, simulations: Optional[dict] = None,
          decisions: Optional[dict] = None, decisions_ref: Optional[str] = None) -> dict:
    """The assurance case as {"format", "model", "nodes"}."""
    from .norms import norms_declared
    from .purpose import purpose_active, report

    if not norms_declared(sos):
        raise AssuranceError("the model does not declare norms: 0.1")
    g = GSN()
    contracts = [c for c in sos.contracts if c.norms]
    n_norms = sum(len(c.norms) for c in contracts)
    G0 = g.goal(f"The norms of {sos.name} hold")
    model_ref = str(model_path) if model_path else None
    sha = (hashlib.sha256(Path(model_path).read_bytes()).hexdigest()[:12]
           if model_path else None)
    g.context(f"Model {Path(model_path).name if model_path else sos.name}"
              + (f" (sha256 {sha}...)" if sha else "")
              + f": {len(contracts)} contracts with norms, {n_norms} norms", G0, model_ref)
    S0 = g.strategy("Argue over the norms, the consistency of the contracts and the record "
                    "of the changes", G0)

    norm_goal: dict[tuple, str] = {}
    covered = {"design": 0, "run": 0, "none": []}

    def norm_node(c, n) -> str:
        key = (c.id, n.id)
        if key in norm_goal:
            return norm_goal[key]
        what = {"obligation": "is kept, and a violation is reported",
                "prohibition": "is kept, and a violation is reported",
                "permission": "is available when the contract grants it",
                "power": "can be exercised as the contract allows"}.get(n.kind, "holds")
        gid = g.goal(f"{c.id}.{n.id} ({n.kind} of {n.bearer}) {what}", ref=f"{c.id}.{n.id}")
        norm_goal[key] = gid
        d = _design_evidence(g, gid, n, (norms_check or {}).get(c.id))
        r = _run_evidence(g, gid, c.id, n, simulations)
        covered["design"] += d
        covered["run"] += r
        if not (d or r):
            g.by_id[gid]["undeveloped"] = True
            covered["none"].append(f"{c.id}.{n.id}")
        return gid

    by_id = {(c.id, n.id): (c, n) for c in contracts for n in c.norms}
    G_norms = g.goal("Every norm holds", S0)
    if purpose_active(sos):
        pr = report(sos)
        S1 = g.strategy("Argue over the interests that the norms serve (purpose 0.1, M.6)",
                        G_norms)
        served = set()
        for it in pr["interests"]:
            Gi = g.goal(f"The norms that serve {it['id']} ({it['kind']}"
                        + (f", held by {it['holder']}" if it.get("holder") else "")
                        + ") hold", S1, ref=it["id"])
            if it.get("benchmarks"):
                g.context(f"Benchmarks: {', '.join(it['benchmarks'])} (not evaluated here: "
                          f"cadl metrics-eval)", Gi)
            elif it.get("unmeasured"):
                g.context(f"Unmeasured: {it['unmeasured']}", Gi)
            ids = it["served_by"]
            if not ids:
                g.by_id[Gi]["undeveloped"] = True
                continue
            Si = g.strategy(f"Argue over each of the {len(ids)} norms that serve it", Gi)
            for nid in ids:
                for (cid, n_id), (c, n) in by_id.items():
                    if n_id == nid:
                        g.link(Si, norm_node(c, n))
                        served.add((cid, n_id))
        rest = [k for k in by_id if k not in served]
        if rest:
            Gr = g.goal("The norms that serve no declared interest hold", S1)
            Sr = g.strategy(f"Argue over each of the {len(rest)} norms", Gr)
            for k in rest:
                g.link(Sr, norm_node(*by_id[k]))
    else:
        S1 = g.strategy("Argue over the contracts and their norms", G_norms)
        for c in contracts:
            Gc = g.goal(f"The norms of {c.id} hold", S1, ref=c.id)
            Sc = g.strategy(f"Argue over each of the {len(c.norms)} norms", Gc)
            for n in c.norms:
                g.link(Sc, norm_node(c, n))

    # violations of a norm that the simulator did not break (design errors
    # or monitor errors) are a counter of that norm
    if simulations:
        for cid, d in simulations["unexpected"].items():
            for nid, k in sorted(d.items()):
                gid = norm_goal.get((cid, nid))
                if gid:
                    g.by_id[gid].pop("undeveloped", None)
                    g.counter(f"simulation: {nid} was violated in {k} instances in which it "
                              f"was not broken", gid)
        if simulations["baseline"]:
            g.context("simulation baseline: "
                      + ", ".join(f"{c} {k} instances" for c, k in
                                  sorted(simulations["baseline"].items())), G_norms)
    for cid in sorted((norms_check or {}).keys() - {c.id for c in contracts}):
        g.counter(f"norms-check report of {cid}, a contract without norms in the model",
                  G_norms, ", ".join(norms_check[cid]["files"]))

    # the contracts
    if verify_results is not None:
        Gv = g.goal("The assumptions and guarantees of the contracts are consistent, and "
                    "the assumptions of each contract are given by the others or by the "
                    "environment", S0)
        rs = verify_results
        passed = sum(r.status == "passed" for r in rs)
        g.solution(f"cadl verify: {passed} of {len(rs)} checks passed", Gv, "cadl verify")
        for r in rs:
            if r.status == "failed":
                g.counter(f"verify: {r.check_name}: {r.message}", Gv, "cadl verify")
            elif r.status in ("warning", "unknown"):
                g.counter(f"verify ({r.status}): {r.check_name}: {r.message}", Gv,
                          "cadl verify")
            elif r.status == "info" and r.check_name.startswith("Composition") \
                    and "open" in r.message:
                open_part = r.message.split("open (on the environment):", 1)[-1].strip()
                g.assumption(f"{r.check_name.split(chr(39))[1] if chr(39) in r.check_name else r.check_name}"
                             f": the environment gives {open_part}", Gv, "cadl verify")

    # the record of the changes
    if decisions is not None:
        Gd = g.goal("Every change of the model was decided by those entitled to decide it, "
                    "and recorded", S0)
        p = decisions.get("predictions", {})
        g.solution(f"cadl decisions-verify: {decisions.get('entries', 0)} entries, "
                   f"{len(decisions.get('errors', []))} errors; predictions checked "
                   f"{p.get('checked', 0)} of {p.get('total', 0)} (missed {p.get('missed', 0)})",
                   Gd, decisions_ref)
        for e in decisions.get("errors", []):
            g.counter(f"decisions-verify {e.get('rule')}"
                      + (f" (line {e['line']}" + (f", {e['entry']}" if e.get("entry") else "")
                         + ")" if e.get("line") else "")
                      + f": {e.get('what')}", Gd, decisions_ref)
        for f in decisions.get("findings", []):
            g.context(f"decisions-verify finding {f.get('finding')}: {f.get('text')}", Gd,
                      decisions_ref)

    return {"format": FORMAT, "model": model_ref, "nodes": g.nodes,
            "summary": {"norms": n_norms, "with_design_evidence": covered["design"],
                        "with_run_evidence": covered["run"],
                        "without_evidence": covered["none"],
                        "counters": sum(n["type"] == "counter" for n in g.nodes),
                        "nodes": len(g.nodes)}}


# --- output -----------------------------------------------------------------

def to_yaml(case: dict) -> str:
    import yaml
    keep = ("id", "type", "text", "supported_by", "in_context_of", "by", "ref", "undeveloped")
    nodes = [{k: n[k] for k in keep if k in n} for n in case["nodes"]]
    return yaml.safe_dump({"format": case["format"], "model": case["model"], "nodes": nodes},
                          allow_unicode=True, sort_keys=False, width=100)


def _wrap(text: str, width: int = 36) -> str:
    out, line = [], ""
    for w in text.split():
        if line and len(line) + 1 + len(w) > width:
            out.append(line)
            line = w
        else:
            line = f"{line} {w}" if line else w
    out.append(line)
    return "\\n".join(s.replace("\\", "\\\\").replace('"', '\\"') for s in out)


_SHAPE = {
    "goal": 'shape=box',
    "strategy": 'shape=parallelogram',
    "solution": 'shape=circle, fixedsize=false',
    "context": 'shape=box, style="rounded"',
    "assumption": 'shape=ellipse',
    "justification": 'shape=ellipse',
    "counter": 'shape=box, style="rounded,filled", fillcolor="#f6d5d5", color="#b03030"',
}


def to_dot(case: dict) -> str:
    lines = ["digraph GSN {", "  rankdir=TB;", '  node [fontname="Helvetica", fontsize=10];']
    for n in case["nodes"]:
        label = f"{n['id']}\\n{_wrap(n['text'])}"
        if n["type"] in ("assumption", "justification"):
            label += "\\n" + ("A" if n["type"] == "assumption" else "J")
        extra = ', style="dashed"' if n.get("undeveloped") else ""
        lines.append(f'  {n["id"]} [{_SHAPE.get(n["type"], "shape=box")}{extra}, '
                     f'label="{label}"];')
    for n in case["nodes"]:
        for c in n.get("supported_by", []):
            lines.append(f"  {n['id']} -> {c};")
        for c in n.get("in_context_of", []):
            lines.append(f"  {n['id']} -> {c} [arrowhead=empty, style=dashed];")
    lines.append("}")
    return "\n".join(lines) + "\n"


def format_summary(case: dict) -> str:
    s = case["summary"]
    kinds: dict = defaultdict(int)
    for n in case["nodes"]:
        kinds[n["type"] + (" (undeveloped)" if n.get("undeveloped") else "")] += 1
    lines = [f"{s['nodes']} nodes: " + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items())),
             f"norms: {s['norms']}; with design-time evidence {s['with_design_evidence']}, "
             f"with run-time evidence {s['with_run_evidence']}, without evidence "
             f"{len(s['without_evidence'])}"]
    if s["without_evidence"]:
        lines.append("  without evidence: " + _short(s["without_evidence"], 8))
    counters = [n for n in case["nodes"] if n["type"] == "counter"]
    if counters:
        lines.append(f"counter evidence ({len(counters)}):")
        for n in counters:
            lines.append(f"  {n['id']}: {n['text']}")
    return "\n".join(lines)
