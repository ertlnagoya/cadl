"""The Solidity norms monitor with a shared model (cadl 0.3.55).

See docs/design/solidity-shared-model.md. The model of the contract is
written once, as the code of one or more data contracts; each contract
instance is an EIP-1167 clone of one implementation of the interpreter,
created by `CadlNormsMonitorFactory.create(reporter)`, which keeps only the
state of the instance and reads the model with EXTCODECOPY.

The model is the one that the constructor of the per-instance monitor
writes (`generate_norms_monitor_sol`): this module reads the statements of
that constructor (`_node(...)`, `d = _norm(...)`, ...) into records, so the
two forms monitor the same model. The base contract of the shared form is
the base of the per-instance form with the edits of `_SHARED_EDITS`.

The monitor of a contract without versions, with or without regimes
(the regimes are in the model, see `shared_regimes`); with versions, with
or without regimes, see norms_monitor_shared_versions.
"""

from __future__ import annotations

import re

from ...ast_nodes import ContractDef, SoSDefinition
from .norms_monitor_compiled import compiled, compiled_terms
from ..norms_ir import NormsTargetUnsupported

# The bytes of the model in one data contract (the code of a contract is at
# most 24576 bytes, EIP-170, and starts with a STOP byte).
CHUNK = 24000

# The kinds of records (docs/design/solidity-shared-model.md).
K_HEADER, K_NODE, K_TERM, K_NORM, K_RULE, K_ASSUME, K_GUARANTEE = range(7)
K_ACTORS, K_LIFECYCLE, K_TNAMES, K_TEMPORAL, K_MULTI, K_GENERAL = range(7, 13)
# the parts of a record that the hot paths read alone: the strings and lists
# of a node (K_NODE holds the rest), the kind and root of a term, the fixed
# fields of a norm
K_NODE_TEXT, K_TERM_HEAD, K_NORM_HEAD = range(13, 16)
# the regimes: the initial one, their names and whether each has the
# contract out of force (empty without regimes)
K_REGIMES = 16
# the versions of a run (empty without versions): their names, transitional
# rules, bounds and in_states (one record), and per definition of a norm the
# slot of its temporal content, its on_amendment and the numbers of its id,
# its transform target and its reparation (VDef, one size)
K_VERSIONS, K_VDEF = 17, 18
KINDS = 19

W_NESTED = 5

# --- ABI encoding (abi.encode of Solidity) -----------------------------------------
# A type is "uint", "int", "bool", "bytes32", "string", ("array", T) or
# ("tuple", [T, ...]).

VAL = ("tuple", ["uint", "int", "string"])
NODE = ("tuple", ["uint", "uint", "uint", "uint", "int", "uint", "string", "string", "string",
                  ("array", "uint"), VAL])
PAT = ("tuple", ["string", "uint", "string", "bool", "int", "int"])
# the last field is argNames, always empty: the shared model leaves out
# named arguments
TERM = ("tuple", ["uint", "string", "uint", PAT, PAT, "string", "bool", ("array", "uint"),
                  ("array", "string")])
# hasLimit (after kind) and limit (before the kind of content) are always
# false and 0: the shared model leaves out limit:
NORM = ("tuple", ["string", "uint", "bool", "int", "int", "int", "bool", "int", "bool", "bool",
                  PAT, "string", "bool", "string", "int", "bool", "string", "bool", "string",
                  ("array", "uint"), ("array", "uint"), ("array", "uint"), ("array", "uint"),
                  "uint", "uint"])
RULE = ("tuple", ["string", "bool", "int", "int"])
ITEM = ("tuple", ["string", "bool", "bool", "bool", "uint"])
ACTOR = ("tuple", ["bool", "bool", "bool", "int", "bool", "int"])
TEMPORAL = ("tuple", ["uint", "uint", "uint", "int", "uint", "uint"])
LVL = ("tuple", ["uint", "bool", "int"])
MOP = ("tuple", ["uint", "uint", "uint", "int", "uint", "uint", "bool", ("array", LVL)])
GOP = ("tuple", ["uint", "uint", "uint", "uint", "int", ("array", "uint")])
NODE_HEAD = ("tuple", ["uint", "uint", "uint", "uint", "int", "uint", "uint", "int"])
NODE_TEXT = ("tuple", ["string", "string", "string", ("array", "uint"), "string"])
TERM_HEAD = ("tuple", ["uint", "uint"])
NORM_HEAD = ("tuple", ["uint", "uint", "int", "int", "int", "bool", "bool", "int"])
HEADER = ("tuple", ["string", "uint", "uint", "uint", "uint", "bool", "bool", "string", "uint"])
VDEF = ("tuple", ["uint", "uint", "uint", "uint", "uint"])
VERSIONS = ("tuple", [("array", "string"), ("array", "uint"), ("array", "uint"), ("array", "uint"),
                      ("array", "uint"), ("array", "uint"), ("array", ("array", "string"))])


def _dynamic(t) -> bool:
    if t == "string":
        return True
    if isinstance(t, tuple):
        return t[0] == "array" or any(_dynamic(x) for x in t[1])
    return False


def _word(t, v) -> bytes:
    if t == "bool":
        return int(bool(v)).to_bytes(32, "big")
    if t == "bytes32":
        assert len(v) == 32
        return bytes(v)
    if t == "int":
        return (int(v) % (1 << 256)).to_bytes(32, "big")
    assert int(v) >= 0, v
    return int(v).to_bytes(32, "big")


def _enc(t, v) -> bytes:
    if t == "string":
        b = v if isinstance(v, bytes) else v.encode("utf-8")
        return len(b).to_bytes(32, "big") + b + b"\0" * (-len(b) % 32)
    if isinstance(t, tuple) and t[0] == "array":
        return len(v).to_bytes(32, "big") + _params([t[1]] * len(v), list(v))
    if isinstance(t, tuple):
        return _params(t[1], list(v))
    return _word(t, v)


def _params(types: list, values: list) -> bytes:
    """The ABI encoding of a list of values (the head, then the tails)."""
    assert len(types) == len(values)
    head_size = sum(32 if _dynamic(t) else len(_enc(t, v)) for t, v in zip(types, values))
    head, tail = b"", b""
    for t, v in zip(types, values):
        if _dynamic(t):
            head += (head_size + len(tail)).to_bytes(32, "big")
            tail += _enc(t, v)
        else:
            head += _enc(t, v)
    return head + tail


def abi_encode(types: list, values: list) -> bytes:
    """`abi.encode(values...)` of Solidity."""
    return _params(types, values)


# --- reading the constructor of the per-instance monitor --------------------------

_HEX = re.compile(r'^string\(hex"([0-9a-f]*)"\)$')


def _value(x: str):
    x = x.strip()
    if x == '""':
        return b""
    m = _HEX.match(x)
    if m:
        return bytes.fromhex(m.group(1))
    if x in ("true", "false"):
        return x == "true"
    if re.fullmatch(r"-?\d+", x):
        return int(x)
    raise ValueError(f"cannot read {x!r}")


def _args(s: str) -> list:
    """The arguments of a call: split at the commas outside parentheses and quotes."""
    out, depth, cur, quote = [], 0, "", False
    for ch in s:
        if quote:
            cur += ch
            quote = ch != '"'
            continue
        if ch == '"':
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(cur)
            cur = ""
            continue
        cur += ch
    if cur.strip():
        out.append(cur)
    return [a.strip() for a in out]


def _call(line: str, fn: str) -> list | None:
    """The arguments of `fn(...)` when the statement is that call."""
    if not line.startswith(fn + "(") or not line.endswith(");"):
        return None
    return _args(line[len(fn) + 1:-2])


def _keccak_arg(line: str, key: str):
    """The text of `key[keccak256(bytes(X))] = true;`."""
    pre = key + "[keccak256(bytes("
    if line.startswith(pre) and line.endswith("))] = true;"):
        return _value(line[len(pre):-len("))] = true;")])
    return None


def _pat(args: list) -> list:
    name, ik, idx, has_range, lo, hi = (_value(a) for a in args)
    return [name, ik, idx, has_range, lo, hi]


def _empty_pat() -> list:
    return [b"", 0, b"", False, 0, 0]


def model_of(text: str) -> dict:
    """The model that the constructor of the per-instance monitor `text`
    writes, as records (lists in the order of the fields of the Solidity
    structs)."""
    ctor = text.rsplit("    constructor(address reporter_", 1)[1]
    ctor = ctor.split("{", 1)[1]
    md = {"contractId": b"", "actors": {}, "hasLifecycle": False, "lcInitial": b"",
          "states": [], "terminal": [], "nodes": [], "tnames": [], "terms": [], "norms": [],
          "temporal": {}, "multi": {}, "general": {}, "rules": [], "assume": [],
          "guarantee": [], "hasGeneral": False, "regimes": None, "versions": None, "vdef": []}
    tm = d = None
    for raw in ctor.splitlines():
        line = raw.strip()
        if not line or line == "}" or line in ("Term storage tm;", "NormDef storage d;"):
            continue
        if line.startswith("contractId = "):
            md["contractId"] = _value(line[len("contractId = "):-1])
        elif (a := _call(line, "_actor")) is not None:
            name = _value(a[0])
            md["actors"][name] = [True] + [_value(x) for x in a[1:]]
        elif line == "m.data.hasLifecycle = true;":
            md["hasLifecycle"] = True
        elif line.startswith("m.lcInitial = "):
            md["lcInitial"] = _value(line[len("m.lcInitial = "):-1])
        elif (s := _keccak_arg(line, "m.lcStates")) is not None:
            md["states"].append(s)
        elif (s := _keccak_arg(line, "m.lcTerminal")) is not None:
            md["terminal"].append(s)
        elif (s := _keccak_arg(line, "m.temporalName")) is not None:
            md["tnames"].append(s)
        elif (a := _call(line, "_node")) is not None:
            v = [_value(x) for x in a]
            md["nodes"].append([v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7], v[8], [],
                                [v[9], v[10], v[11]]])
        elif (a := _call(line, "_item")) is not None:
            md["nodes"][-1][9].append(_value(a[0]))
        elif (a := _call(line.removeprefix("tm = "), "_term")) is not None:
            kind, text_, root, msg, has_args = (_value(x) for x in a)
            tm = [kind, text_, root, _empty_pat(), _empty_pat(), msg, has_args, [], []]
            md["terms"].append(tm)
        elif (a := _call(line, "_pat")) is not None:
            target = {"tm.sender": (tm, 3), "tm.receiver": (tm, 4), "d.bearer": (d, 9)}[a[0]]
            target[0][target[1]] = _pat(a[1:])
        elif (a := _call(line, "tm.args.push")) is not None:
            tm[7].append(_value(a[0]))
        elif _call(line, "tm.argNames.push") is not None:
            raise NormsTargetUnsupported([
                f"{tm[1].decode(errors='replace')}: the shared model does not hold named "
                f"arguments; the monitor per instance (--per-instance) evaluates "
                f"them"])
        elif (a := _call(line.removeprefix("d = "), "_norm")) is not None:
            v = [_value(x) for x in a]
            # id kind trigger until content hasDeadline deadline target hasBearer bearer
            # severity hasSanction sanction reparation hasReparationId reparationId
            # hasTransition transition activate suspend resume discharge tmode
            d = [v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7], False, _empty_pat(), b"",
                 False, b"", -1, False, b"", False, b"", [], [], [], [], 0]
            # the slot of its temporal content, on_amendment and its target (versions)
            md["vdef"].append([len(md["norms"]), 0, b""])
            md["norms"].append(d)
        elif (a := _call(line, "_temporal")) is not None:
            d[22] = 1
            md["temporal"][len(md["norms"]) - 1] = [_value(x) for x in a]
        elif (a := _call(line, "_multi")) is not None:
            d[22] = 2
            md["multi"][len(md["norms"]) - 1] = [_value(a[0]), _value(a[1]), []]
        elif (a := _call(line, "_op")) is not None:
            mode, tp, tq, td, node = (_value(x) for x in a)
            md["multi"][len(md["norms"]) - 1][2].append([mode, tp, tq, td, node, 0, False, []])
        elif (a := _call(line, "_nested")) is not None:
            outer, td, node, tp, oneg = (_value(x) for x in a)
            md["multi"][len(md["norms"]) - 1][2].append([W_NESTED, tp, 0, td, node, outer, oneg, []])
        elif (a := _call(line, "_level")) is not None:
            md["multi"][len(md["norms"]) - 1][2][-1][7].append([_value(x) for x in a])
        elif (a := _call(line, "_general")) is not None:
            d[22] = 3
            md["hasGeneral"] = True
            md["general"][len(md["norms"]) - 1] = [_value(a[0]), [], []]
        elif (a := _call(line, "_gop")) is not None:
            md["general"][len(md["norms"]) - 1][1].append([_value(x) for x in a] + [[]])
        elif (a := _call(line, "_gkid")) is not None:
            md["general"][len(md["norms"]) - 1][1][-1][5].append(_value(a[0]))
        elif (a := _call(line, "_gtop")) is not None:
            md["general"][len(md["norms"]) - 1][2].append(_value(a[0]))
        elif line.startswith("d.hasLimit = true;"):
            raise NormsTargetUnsupported([
                f"{d[0].decode(errors='replace')}: the shared model does not hold limit:; "
                f"the monitor per instance (--per-instance) evaluates it"])
        elif line.startswith("d.") and " = " in line:
            field, val = line[2:-1].split(" = ", 1)
            idx = {"hasBearer": 8, "severity": 10, "hasSanction": 11, "sanction": 12,
                   "reparation": 13, "hasReparationId": 14, "reparationId": 15,
                   "hasTransition": 16, "transition": 17}.get(field)
            if idx is None:
                raise NormsTargetUnsupported([
                    f"the shared model does not read the statement {line!r} of the "
                    f"constructor (cadl 0.3.55)"])
            d[idx] = _value(val)
        elif (m := re.fullmatch(r"d\.(activate|suspend|resume|discharge)\.push\((\d+)\);", line)):
            d[{"activate": 18, "suspend": 19, "resume": 20, "discharge": 21}[m.group(1)]].append(
                int(m.group(2)))
        elif (a := _call(line, "m.rules.push")) is not None:
            inner = a[0]
            assert inner.startswith("Rule(") and inner.endswith(")")
            md["rules"].append([_value(x) for x in _args(inner[5:-1])])
        elif line.startswith("regime = "):
            md["regimes"] = [_value(line[len("regime = "):-1]), [], []]
        elif (a := _call(line, "_regime")) is not None:
            md["regimes"][1].append(_value(a[0]))
            md["regimes"][2].append(_value(a[1]))
        elif (a := _call(line, "_version")) is not None:
            vs = md["versions"] = md["versions"] or {"names": [], "rules": [], "bounds": [], "states": []}
            if len(a) == 3:
                # with regimes: the initial regime of the version, its regimes
                # and whether each has the contract out of force
                vr = md["vregimes"] = md.get("vregimes") or [[], [], []]
                vr[0].append(_value(a[2]))
                vr[1].append([])
                vr[2].append([])
            vs["names"].append(_value(a[0]))
            vs["rules"].append(_value(a[1]))
            vs["states"].append([])
            vs["bounds"].append([len(md["norms"]), len(md["assume"]), len(md["guarantee"]),
                                 len(md["rules"])])
        elif (a := _call(line, "_versionRegime")) is not None:
            md["vregimes"][1][-1].append(_value(a[0]))
            md["vregimes"][2][-1].append(_value(a[1]))
        elif (a := _call(line, "_versionState")) is not None:
            md["versions"]["states"][-1].append(_value(a[0]))
        elif _call(line, "_versionsEnd") is not None:
            md["versions"]["bounds"].append([len(md["norms"]), len(md["assume"]),
                                             len(md["guarantee"]), len(md["rules"])])
        elif (a := _call(line, "_shareContent")) is not None:
            j = _value(a[0])
            md["vdef"][-1][0] = md["vdef"][j][0]
            d[22] = md["norms"][j][22]
        elif (a := _call(line, "_onAmendment")) is not None:
            md["vdef"][-1][1:] = [_value(a[0]), _value(a[1])]
        elif (a := _call(line, "_assume")) is not None:
            md["assume"].append([_value(x) for x in a])
        elif (a := _call(line, "_guarantee")) is not None:
            md["guarantee"].append([_value(x) for x in a])
        else:
            raise NormsTargetUnsupported([
                f"the shared model does not read the statement {line!r} of the constructor "
                f"(cadl 0.3.55)"])
    return md


def records(md: dict) -> list[list[bytes]]:
    """The records of the model, by kind."""
    n = len(md["norms"])
    header = [md["contractId"], n, len(md["rules"]), len(md["assume"]), len(md["guarantee"]),
              md["hasLifecycle"], md["hasGeneral"], md["lcInitial"], len(md["nodes"])]
    names = sorted(md["actors"])
    out: list[list[bytes]] = [[] for _ in range(KINDS)]
    out[K_HEADER] = [abi_encode([HEADER], [header])]
    # op bop a b d ik s1 s2 s3 items lit(k n s)
    out[K_NODE] = [abi_encode([NODE_HEAD], [x[:6] + x[10][:2]]) for x in md["nodes"]]
    out[K_NODE_TEXT] = [abi_encode([NODE_TEXT], [x[6:10] + [x[10][2]]]) for x in md["nodes"]]
    out[K_TERM_HEAD] = [abi_encode([TERM_HEAD], [[x[0], x[2]]]) for x in md["terms"]]
    # kind tmode trigger until content target hasDeadline deadline
    out[K_NORM_HEAD] = [abi_encode([NORM_HEAD], [[x[1], x[22], x[2], x[3], x[4], x[7], x[5], x[6]]])
                        for x in md["norms"]]
    out[K_TERM] = [abi_encode([TERM], [x]) for x in md["terms"]]
    out[K_NORM] = [abi_encode([NORM], [x[:2] + [False] + x[2:22] + [0] + x[22:]])
                   for x in md["norms"]]
    out[K_RULE] = [abi_encode([RULE], [x]) for x in md["rules"]]
    # the monitor does not read the text of an item
    # the monitor does not read the text of an item, but across versions (an
    # item continues an open one with the same text)
    vs = md["versions"]
    out[K_ASSUME] = [abi_encode([ITEM], [(x[:1] if vs else [b""]) + x[1:]]) for x in md["assume"]]
    out[K_GUARANTEE] = [abi_encode([ITEM], [(x[:1] if vs else [b""]) + x[1:]]) for x in md["guarantee"]]
    out[K_ACTORS] = [abi_encode([("array", "string"), ("array", ACTOR)],
                                [names, [md["actors"][x] for x in names]])]
    out[K_LIFECYCLE] = [abi_encode([("array", "string"), ("array", "string")],
                                   [md["states"], md["terminal"]])]
    out[K_TNAMES] = [abi_encode([("array", "string")], [md["tnames"]])]
    # one record of the same size per norm (zero when it has none)
    out[K_TEMPORAL] = [abi_encode([TEMPORAL], [md["temporal"].get(i, [0] * 6)]) for i in range(n)]
    out[K_MULTI] = [abi_encode(["uint", "uint", ("array", MOP)], md["multi"][i])
                    if i in md["multi"] else b"" for i in range(n)]
    out[K_GENERAL] = [abi_encode(["uint", ("array", GOP), ("array", "uint")], md["general"][i])
                      if i in md["general"] else b"" for i in range(n)]
    if md["regimes"] is not None:
        out[K_REGIMES] = [abi_encode(["string", ("array", "string"), ("array", "bool")], md["regimes"])]
    if md.get("vregimes") is not None:
        out[K_REGIMES] = [abi_encode([("tuple", [("array", "string"), ("array", ("array", "string")),
                                                 ("array", ("array", "bool"))])], [md["vregimes"]])]
    if vs is not None:
        b = vs["bounds"]
        out[K_VERSIONS] = [abi_encode([VERSIONS], [[vs["names"], vs["rules"]]
                                                   + [[x[k] for x in b] for k in range(4)]
                                                   + [vs["states"]]])]
        # the ids by number (they are only compared with each other); 0: none
        ids = sorted({x[0] for x in md["norms"]})
        num = {x: i + 1 for i, x in enumerate(ids)}
        out[K_VDEF] = [abi_encode([VDEF], [[slot, how, num[d[0]], num.get(target, 0) if how == 2 else 0,
                                            num.get(d[15], 0) if d[14] else 0]])
                       for d, (slot, how, target) in zip(md["norms"], md["vdef"])]
    return out


def blob(recs: list[list[bytes]]) -> bytes:
    """The data of the model: a table of KINDS offsets (4 bytes each) to the
    table of each kind (its count, then count + 1 offsets of its records),
    then the records."""
    tables_size = 4 * KINDS + sum(4 + 4 * (len(r) + 1) for r in recs)
    data = b""
    tables = []
    at = tables_size
    for rs in recs:
        offs = []
        for r in rs:
            offs.append(at)
            data += r
            at += len(r)
        offs.append(at)
        tables.append(len(rs).to_bytes(4, "big") + b"".join(o.to_bytes(4, "big") for o in offs))
    head, pos = b"", 4 * KINDS
    for t in tables:
        head += pos.to_bytes(4, "big")
        pos += len(t)
    out = head + b"".join(tables) + data
    assert len(out) == at and at < 1 << 32
    return out


# The kinds whose records have one size: read at base + size * i, with the
# base a constant of the generated file (MB_<kind>).
FIXED = {K_NODE: ("MB_NODE", 256), K_TEMPORAL: ("MB_TEMPORAL", 192),
         K_TERM_HEAD: ("MB_TERM_HEAD", 64), K_NORM_HEAD: ("MB_NORM_HEAD", 256),
         K_VDEF: ("MB_VDEF", 160)}


def fixed_bases(recs: list[list[bytes]]) -> dict:
    """The offset of the first record of each kind of FIXED in the data of
    `blob(recs)`."""
    at = 4 * KINDS + sum(4 + 4 * (len(r) + 1) for r in recs)
    out = {}
    for k, rs in enumerate(recs):
        if k in FIXED:
            name, size = FIXED[k]
            assert all(len(r) == size for r in rs), (k, {len(r) for r in rs})
            out[name] = at
        at += sum(len(r) for r in rs)
    return out


def chunks(data: bytes) -> list[bytes]:
    return [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)] or [b""]


# --- the base contract of the shared form ------------------------------------------

_READ = r'''
// --- the shared model (cadl 0.3.55; docs/design/solidity-shared-model.md).
// The model is the code of the data contracts data.model, after their first
// byte (STOP), cut into chunks of MCHUNK bytes: a table of 19 offsets (4
// bytes each), one per kind of record, to the table of the kind (its count,
// then the offsets of its records), then the records, each the ABI encoding
// of one struct. Kinds: 0 header, 1 node (NodeHead), 2 term, 3 norm, 4 rule,
// 5 assume, 6 guarantee, 7 actors, 8 lifecycle, 9 temporal names, 10
// temporal, 11 multi, 12 general, 13 the texts of a node, 14 the kind and
// root of a term, 15 the fixed fields of a norm (NormHead): the parts that
// an observation reads most, decoded alone; 16 the regimes (A.7.1); 17 the
// versions of a run and 18 their definitions of the norms (VDef; K.11).
uint256 constant MCHUNK = 24000;

struct MHeader {
    string contractId; uint256 nNorms; uint256 nRules; uint256 nAssume; uint256 nGuarantee;
    bool hasLifecycle; bool hasGeneral; string lcInitial; uint256 nNodes;
}
struct LvlM { uint8 mode; bool neg; int256 d; }
struct NodeHead { uint8 op; uint8 bop; uint256 a; uint256 b; int256 d; uint8 ik; uint8 lk; int256 ln; }
struct NodeText { string s1; string s2; string s3; uint256[] items; string ls; }
struct TermHead { uint8 kind; uint256 root; }
struct NormHead { uint8 kind; uint8 tmode; int256 trigger; int256 until; int256 content; bool target; bool hasDeadline; int256 deadline; }
struct MOpM { uint8 mode; uint256 tp; uint256 tq; int256 td; uint256 node; uint8 outer; bool oneg; LvlM[] lv; }
struct GOpM { uint8 mode; uint256 node; uint256 tp; uint256 tq; int256 td; uint256[] kids; }

function mread(EvalData storage data, uint256 off, uint256 len) view returns (bytes memory b) {
    b = new bytes(len);
    address[] storage ms = data.model;
    uint256 first;
    assembly {
        mstore(0, ms.slot)
        first := keccak256(0, 32)
    }
    uint256 done = 0;
    while (done < len) {
        uint256 o = off + done;
        uint256 from = o % MCHUNK;
        uint256 c = MCHUNK - from;
        if (c > len - done) c = len - done;
        // the data contract of chunk o / MCHUNK (initialize stored them all)
        assembly { extcodecopy(sload(add(first, div(o, MCHUNK))), add(add(b, 32), done), add(from, 1), c) }
        done += c;
    }
}

/// The two numbers of 4 bytes at off.
function mpair(EvalData storage data, uint256 off) view returns (uint256 x, uint256 y) {
    bytes memory b = mread(data, off, 8);
    uint256 w;
    assembly { w := mload(add(b, 32)) }
    x = w >> 224;
    y = (w >> 192) & 0xffffffff;
}

/// Record i of kind k.
function mrec(EvalData storage data, uint256 k, uint256 i) view returns (bytes memory) {
    (uint256 tab, ) = mpair(data, 4 * k);
    (uint256 s, uint256 e) = mpair(data, tab + 4 + 4 * i);
    return mread(data, s, e - s);
}

function mheader(EvalData storage data) view returns (MHeader memory) {
    return abi.decode(mrec(data, 0, 0), (MHeader));
}

/// A node: its texts and items are read only for the operators that use them.
function mnode(EvalData storage data, uint256 i) view returns (Node memory nd) {
    NodeHead memory h = abi.decode(mread(data, MB_NODE + 256 * i, 256), (NodeHead));
    nd.op = h.op; nd.bop = h.bop; nd.a = h.a; nd.b = h.b; nd.d = h.d; nd.ik = h.ik;
    nd.lit = Val(h.lk, h.ln, "");
    // the else branch of a conditional (OP_ITE) is its one item
    if ((h.op >= OP_NAME && h.op <= OP_REQ) || h.op == OP_IN || h.op == OP_ITE
        || (h.op == OP_LIT && h.lk >= K_T)) {
        NodeText memory x = abi.decode(mrec(data, 13, i), (NodeText));
        nd.s1 = x.s1; nd.s2 = x.s2; nd.s3 = x.s3; nd.items = x.items; nd.lit.s = x.ls;
    }
}

function mthead(EvalData storage data, uint256 i) view returns (TermHead memory) {
    return abi.decode(mread(data, MB_TERM_HEAD + 64 * i, 64), (TermHead));
}

function mhead(EvalData storage data, uint256 i) view returns (NormHead memory) {
    return abi.decode(mread(data, MB_NORM_HEAD + 256 * i, 256), (NormHead));
}

function mterm(EvalData storage data, uint256 i) view returns (Term memory) {
    return abi.decode(mrec(data, 2, i), (Term));
}

function mnorm(EvalData storage data, uint256 i) view returns (NormDef memory) {
    return abi.decode(mrec(data, 3, i), (NormDef));
}

/// The id of a norm: the first field of its record, without the decoder of
/// the whole record.
struct NormId { string id; }

function mnormId(EvalData storage data, uint256 i) view returns (string memory) {
    return abi.decode(mrec(data, 3, i), (NormId)).id;
}

function mtemporal(EvalData storage data, uint256 i) view returns (Temporal memory) {
    return abi.decode(mread(data, MB_TEMPORAL + 192 * i, 192), (Temporal));
}

/// The c items of kind k (5 assume, 6 guarantee).
function mitems(EvalData storage data, uint256 k, uint256 c) view returns (Item[] memory xs) {
    xs = new Item[](c);
    for (uint256 i = 0; i < c; i++) xs[i] = abi.decode(mrec(data, k, i), (Item));
}

function mhas(string[] memory xs, bytes32 h) pure returns (bool) {
    for (uint256 i = 0; i < xs.length; i++) if (keccak256(bytes(xs[i])) == h) return true;
    return false;
}

/// The declaration of the actor whose name has the hash h (declared false when none).
function mactor(EvalData storage data, bytes32 h) view returns (ActorDecl memory a) {
    (string[] memory names, ActorDecl[] memory ds) = abi.decode(mrec(data, 7, 0), (string[], ActorDecl[]));
    for (uint256 i = 0; i < names.length; i++) if (keccak256(bytes(names[i])) == h) return ds[i];
}

/// Whether the state with the hash h is a state (a terminal state) of the lifecycle.
function mlc(EvalData storage data, bytes32 h, bool terminal) view returns (bool) {
    (string[] memory states, string[] memory ends) = abi.decode(mrec(data, 8, 0), (string[], string[]));
    return mhas(terminal ? ends : states, h);
}

/// Whether the bare name with the hash h is read inside a temporal operator.
function mtname(EvalData storage data, bytes32 h) view returns (bool) {
    return mhas(abi.decode(mrec(data, 9, 0), (string[])), h);
}
'''

_INSTANCE = r'''    // =========================================================================
    // The instance (cadl 0.3.55): a clone of this contract, created and
    // initialized by CadlNormsMonitorFactory, reads the model from its data
    // contracts
    // =========================================================================

    /// The implementation itself is never initialized: its clones are.
    constructor() {
        initialized = true;
    }

    /// Once (the factory calls it): the reporter (the caller when zero) and
    /// the data contracts of the model, in order.
    function initialize(address reporter_, address[] calldata model_) external {
        require(!initialized, "the monitor is initialized");
        initialized = true;
        reporter = reporter_ == address(0) ? msg.sender : reporter_;
        m.data.model = model_;
        MHeader memory h = mheader(m.data);
        m.nNorms = h.nNorms;
        m.nRules = h.nRules;
        m.data.hasLifecycle = h.hasLifecycle;
        m.hasGeneral = h.hasGeneral;
        // the records of the norms and items start with every field zero
        NormRec[] storage rs = m.recs;
        ItemRec[] storage ar = m.assumeRecs;
        ItemRec[] storage gr = m.guaranteeRecs;
        uint256 nn = h.nNorms;
        uint256 na = h.nAssume;
        uint256 ng = h.nGuarantee;
        assembly {
            sstore(rs.slot, nn)
            sstore(ar.slot, na)
            sstore(gr.slot, ng)
        }
    }

    function contractId() external view returns (string memory) {
        return mheader(m.data).contractId;
    }

    /// The operators of a content with two or more temporal operators, or of
    /// a General content, are kept with their state: the instance copies them
    /// from the model the first time the norm is noted.
    function loadMulti(uint256 i) internal {
        if (m.loaded[i]) return;
        m.loaded[i] = true;
        (uint256 root, uint256 words, MOpM[] memory ops) =
            abi.decode(mrec(m.data, 11, i), (uint256, uint256, MOpM[]));
        Multi storage mu = m.multis[i];
        mu.root = root;
        mu.words = words;
        for (uint256 j = 0; j < ops.length; j++) {
            MOp storage op = mu.ops.push();
            MOpM memory x = ops[j];
            op.mode = x.mode; op.tp = x.tp; op.tq = x.tq; op.td = x.td; op.node = x.node;
            op.outer = x.outer; op.oneg = x.oneg;
            for (uint256 l = 0; l < x.lv.length; l++) {
                Lvl storage lv = op.lv.push();
                lv.mode = x.lv[l].mode; lv.neg = x.lv[l].neg; lv.d = x.lv[l].d;
            }
        }
    }

    function loadGeneral(uint256 i) internal {
        if (m.loaded[i]) return;
        m.loaded[i] = true;
        (uint256 root, GOpM[] memory ops, uint256[] memory tops) =
            abi.decode(mrec(m.data, 12, i), (uint256, GOpM[], uint256[]));
        General storage g = m.generals[i];
        g.root = root;
        g.gen = 1;
        for (uint256 j = 0; j < ops.length; j++) {
            GOp storage op = g.ops.push();
            op.mode = ops[j].mode; op.node = ops[j].node; op.tp = ops[j].tp; op.tq = ops[j].tq;
            op.td = ops[j].td;
            for (uint256 k = 0; k < ops[j].kids.length; k++) op.kids.push(ops[j].kids[k]);
        }
        for (uint256 j = 0; j < tops.length; j++) g.tops.push(tops[j]);
    }
}
// <<< norms-monitor-base

/// Creates the monitor of a contract instance: an EIP-1167 clone of the
/// implementation, initialized with the reporter and the data contracts of
/// the model (cadl 0.3.55).
contract CadlNormsMonitorFactory {
    address public immutable implementation;
    address[] public model;

    event MonitorCreated(address monitor, address reporter);

    constructor(address implementation_, address[] memory model_) {
        implementation = implementation_;
        model = model_;
    }

    /// A monitor whose reporter is reporter_ (the caller when zero).
    function create(address reporter_) external returns (address monitor) {
        bytes20 impl = bytes20(implementation);
        assembly {
            let p := mload(0x40)
            mstore(p, 0x3d602d80600a3d3981f3363d3d373d3d3d363d73000000000000000000000000)
            mstore(add(p, 0x14), impl)
            mstore(add(p, 0x28), 0x5af43d82803e903d91602b57fd5bf30000000000000000000000000000000000)
            monitor := create(0, p, 0x37)
        }
        require(monitor != address(0), "the clone was not created");
        address r = reporter_ == address(0) ? msg.sender : reporter_;
        CadlNormsMonitorBase(monitor).initialize(r, model);
        emit MonitorCreated(monitor, r);
    }

    function modelParts() external view returns (address[] memory) {
        return model;
    }
}'''


def _section(text: str, start: str, end: str) -> tuple[int, int]:
    i = text.index(start)
    return i, text.index(end, i)


def _replace_in(text: str, start: str, end: str, old: str, new: str, count: int) -> str:
    """Replace old by new `count` times between start and end."""
    i, j = _section(text, start, end)
    part = text[i:j]
    assert part.count(old) == count, (old, part.count(old))
    return text[:i] + part.replace(old, new) + text[j:]


def _one(text: str, old: str, new: str, count: int = 1) -> str:
    assert text.count(old) == count, (old[:120], text.count(old))
    return text.replace(old, new)


def _state(t: str) -> str:
    """The state of the instance in fewer storage words (cadl 0.3.55,
    docs/design/solidity-shared-model.md, "The state of an instance"): the
    record of a norm in two words, times as int96 (|t| <= MAX_T < 2^74, a
    sum of durations < 2^75) and observations as 64 bits; the operators of
    a norm cleared only for its kind of content and not at the end, when
    nothing reads them any more; and a name with a value is a known
    quantity without a word of its own."""
    t = _one(t, "struct NormRec {\n    uint8 state; uint8 verdict; bool hasAt; int256 activatedAt; int256 act; bool hasSince;\n"
                "    int256 since; int256 before; uint256 from;\n}",
             "struct NormRec {\n    uint8 state; uint8 verdict; bool hasAt; bool hasSince; int64 act; uint64 from; int96 before;\n"
             "    int96 activatedAt; int96 since;\n}")
    t = _one(t, "if (r.state == ACTIVE && r.hasSince) r.before += t - r.since;",
             "if (r.state == ACTIVE && r.hasSince) r.before = int96(r.before + (t - r.since));")
    t = _one(t, "        r.since = t;\n", "        r.since = int96(t);\n")
    t = _one(t, "if (!r.hasAt) { r.hasAt = true; r.activatedAt = t; r.act = int256(n); }",
             "if (!r.hasAt) { r.hasAt = true; r.activatedAt = int96(t); r.act = int64(int256(n)); }")
    t = _one(t, """    if (st >= FULFILLED) {
        CadlNormsWindows.clear(m.windows[i]);
        CadlNormsMulti.clear(m.multis[i]);
        if (m.hasGeneral) CadlNormsMulti.gclear(m.generals[i]);
    }""", """    if (st >= FULFILLED && !m.ended) {
        uint8 tm = mhead(m.data, i).tmode;
        if (tm == 1) CadlNormsWindows.clear(m.windows[i]);
        else if (tm == 2) CadlNormsMulti.clear(m.multis[i]);
        else if (tm == 3) CadlNormsMulti.gclear(m.generals[i]);
    }""")
    t = _one(t, "m.recs[rp].from = n + 1;", "m.recs[rp].from = uint64(n + 1);")
    # a name with a value is known: its history is never shortened
    t = _one(t, "if (data.known[h]) { (Val memory v, ) = lookup(data, nd.s1, p); return v; }",
             "if (data.history[h].length > 0 || data.known[h]) { (Val memory v, ) = lookup(data, nd.s1, p); return v; }")
    t = _one(t, """    function makeKnown(bytes32 h) internal {
        if (m.data.known[h]) return;
        require(""", """    function makeKnown(bytes32 h) internal {
        if (newKnown(h)) m.data.known[h] = true;
    }

    /// Whether the name with the hash h is not yet a known quantity; refuses
    /// it as makeKnown does. A value makes a name known (record): its
    /// history is not empty.
    function newKnown(bytes32 h) internal view returns (bool) {
        if (m.data.history[h].length > 0 || m.data.known[h]) return false;
        require(""")
    t = _one(t, """first observation; give it in begin()");
        m.data.known[h] = true;
    }""", """first observation; give it in begin()");
        return true;
    }""")
    t = _one(t, "            makeKnown(h);\n            prune(h);", "            newKnown(h);\n            prune(h);")
    # the values of a quantity (see _HISTORY)
    t = _one(t, "    mapping(bytes32 => Stored[]) history;\n",
             "    mapping(bytes32 => uint256) history;   // a quantity: its last value, count and first kept (hpush)\n"
             "    mapping(bytes32 => mapping(uint256 => uint256)) hold;  // its values before the last\n"
             "    mapping(bytes32 => mapping(uint256 => Stored)) wide;   // a value that is not in its word\n")
    t = _one(t, "library CadlNormsEval {", _HISTORY + "library CadlNormsEval {")
    i = t.index("        bytes32 k = keccak256(bytes(key));\n        Stored[] storage h = data.history[k];")
    j = t.index("        return (stored(h[lo]), true);\n", i) + len("        return (stored(h[lo]), true);\n")
    t = t[:i] + "        return hfind(data, keccak256(bytes(key)), p);\n" + t[j:]
    t = _one(t, "            m.data.history[h].push(Stored(n, values[i].k, values[i].n, values[i].s));",
             "            hpush(m.data, h, n, values[i]);")
    i = t.index("    function prune(bytes32 h) internal {\n")
    j = t.index("        m.data.head[h] = first;\n    }\n", i) + len("        m.data.head[h] = first;\n    }\n")
    t = t[:i] + """    function prune(bytes32 h) internal {
        uint256 meta = m.data.history[h];
        uint256 first = meta >> 201;
        uint256 len = meta >> 169 & 0xffffffff;
        uint256 stop = first + 4;
        uint256 from = first;
        while (first < stop && first + 1 < len && hent(m.data, h, first + 1, meta) >> 137 <= m.data.keepFrom) {
            if (m.data.hold[h][first] >> 128 & 1 == 1) delete m.data.wide[h][first];
            delete m.data.hold[h][first];
            first++;
        }
        if (first != from) m.data.history[h] = meta & ((1 << 201) - 1) | first << 201;
    }
""" + t[j:]
    t = _one(t, "data.history[h].length > 0 || data.known[h]", "data.history[h] != 0 || data.known[h]")
    t = _one(t, "m.data.history[h].length > 0 || m.data.known[h]", "m.data.history[h] != 0 || m.data.known[h]")
    # at the end, only the operators of the norm's kind of content
    t = _one(t, "&& (CadlNormsWindows.pending(m.windows[i]) || m.multis[i].pend || (m.hasGeneral && m.generals[i].pend))) continue;",
             "&& (d.tmode == 1 ? CadlNormsWindows.pending(m.windows[i])\n"
             "                    : d.tmode == 2 ? m.multis[i].pend : d.tmode == 3 && m.generals[i].pend)) continue;")
    return t


def _status(t: str) -> str:
    """The state, verdict and flags of every norm in 16 bits of Monitor.sw,
    16 norms to a word (see nget), and the times of a norm in its record,
    read only when written."""
    t = _one(t, "struct NormRec {\n    uint8 state; uint8 verdict; bool hasAt; bool hasSince; int64 act; uint64 from; int96 before;\n"
                "    int96 activatedAt; int96 since;\n}",
             "struct NormRec { int64 act; uint64 from; int96 before; int96 activatedAt; int96 since; }")
    t = _one(t, "    uint256 nNorms;\n    uint256 nRules;\n",
             "    uint256 nNorms;\n    uint256 nRules;\n"
             "    // norm i: bits 16 * (i % 16) on of word i / 16, see nget\n"
             "    mapping(uint256 => uint256) sw;\n")
    i = t.index("function setSt(Monitor storage m, uint256 i, uint8 st, uint256 n, int256 t) {")
    j = t.index("\nfunction elapsed(", i)
    t = t[:i] + _SET_ST + t[j:]
    t = _one(t, """    NormRec storage r = m.recs[i];
    if (r.state == ACTIVE && r.hasSince) return r.before + (t - r.since);
    return r.before;""", """    uint256 b = nget(m, i);
    if (b & 7 == ACTIVE && b >> 7 & 1 == 1) return nbefore(m, i, b) + (t - nsince(m, i, b));
    return nbefore(m, i, b);""")
    # settle
    t = _one(t, """            NormRec storage r = m.recs[i];
            if (r.state >= FULFILLED) continue;
            bool inForce = r.state == ACTIVE || r.state == SUSPENDED;
            if (inForce && r.hasAt && r.act == int256(n))""", """            uint256 b = nget(m, i);
            if (b & 7 >= FULFILLED) continue;
            bool inForce = b & 7 == ACTIVE || b & 7 == SUSPENDED;
            if (inForce && b >> 6 & 1 == 1 && (b >> 8 & 1 == 1 ? int256(m.recs[i].act) : int256(0)) == int256(n))""")
    # stateHash: a norm never active has its times zero (and act -1)
    t = _one(t, """            NormRec storage r = m.recs[i];
            h = keccak256(abi.encode(h, r.state, r.verdict, r.hasAt, r.activatedAt, r.hasAt ? int256(r.act) : int256(-1),
                                     r.hasSince, r.since, r.before, r.from));""", """            uint256 b = nget(m, i);
            if (b >> 6 & 1 == 0) {
                h = keccak256(abi.encode(h, b & 7, b >> 3 & 3, false, 0, int256(-1), b >> 7 & 1 == 1, 0, 0, 0));
                continue;
            }
            NormRec memory r;
            if (b >> 8 & 1 == 1) { r.act = m.recs[i].act; r.from = m.recs[i].from; r.before = m.recs[i].before; }
            if (b >> 9 & 1 == 1) { r.activatedAt = m.recs[i].activatedAt; r.since = m.recs[i].since; }
            if (b >> 10 & 1 == 1) r.before = int96(nbefore(m, i, b));
            h = keccak256(abi.encode(h, b & 7, b >> 3 & 3, true, r.activatedAt, r.act,
                                     b >> 7 & 1 == 1, r.since, r.before, r.from));""")
    t = _one(t, """            NormRec storage r = m.recs[i];
            if (!d.hasDeadline || r.state != ACTIVE ||""", """            if (!d.hasDeadline || nget(m, i) & 7 != ACTIVE ||""")
    t, c = re.subn(r"m\.recs\[(\w+)\]\.state\b", r"uint8(nget(m, \1) & 7)", t)
    assert c >= 8, c
    t, c = re.subn(r"m\.recs\[(\w+)\]\.verdict\b", r"uint8(nget(m, \1) >> 3 & 3)", t)
    assert c >= 4, c
    # `from` is read only for a norm that has one (bit 5)
    t = _one(t, "            m.recs[rp].from = uint64(n + 1);\n",
             "            m.recs[rp].from = uint64(n + 1);\n"
             "            m.sw[rp >> 4] |= (1 << 5 | 1 << 8) << ((rp & 15) << 4);\n")
    t = _one(t, "if (n < m.recs[i].from) continue;", "if (nget(m, i) >> 5 & 1 == 1 && n < m.recs[i].from) continue;")
    return t


def _words(t: str) -> str:
    """Fewer words written per observation: the counters of the instance
    in one word, keepFrom beside hasLifecycle (set at initialize), and
    the check of a new quantity only after the first observation."""
    t = _one(t, "    uint256 observations;      // observations of the instance so far\n    int256 lastT;\n",
             "    uint64 observations;       // observations of the instance so far\n    int96 lastT;\n")
    t = _one(t, "        m.lastT = t;\n", "        m.lastT = int96(t);\n")
    t = _one(t, "        m.observations = n + 1;\n", "        m.observations = uint64(n + 1);\n")
    t = _one(t, "    bool hasLifecycle;\n", "    bool hasLifecycle;\n    uint64 keepFrom;                      // no lookup reads an observation before it\n")
    t = _one(t, "    uint256 keepFrom;                     // no lookup reads an observation before it\n", "")
    t = _one(t, "        m.data.keepFrom = keep;\n", "        m.data.keepFrom = uint64(keep);\n")
    # every name may become a quantity at the first observation (makeKnown)
    t = _one(t, "            newKnown(h);\n            prune(h);", "            if (n > 0) newKnown(h);\n            prune(h);")
    return t


# setSt with the bits of the norm in Monitor.sw (see _status).
_SET_ST = """/// The bits of norm i in Monitor.sw: its state (bits 0 to 2), verdict (3
/// and 4), whether it has a `from` (5), hasAt (6), hasSince (7), and
/// whether its record has words written: act, from and before (8),
/// activatedAt and since (9), and whether the end of the instance closed
/// it while it was active (10). A word not written is zero.
function nget(Monitor storage m, uint256 i) view returns (uint256) {
    return m.sw[i >> 4] >> ((i & 15) << 4) & 0xffff;
}

function nbefore(Monitor storage m, uint256 i, uint256 b) view returns (int256 x) {
    x = b >> 8 & 1 == 1 ? int256(m.recs[i].before) : int256(0);
    // closed by the end: active until the time of the last observation,
    // at which the instance was settled (not written: a word each)
    if (b >> 10 & 1 == 1) x += otime(m.data, m.observations - 1) - nsince(m, i, b);
}

function nsince(Monitor storage m, uint256 i, uint256 b) view returns (int256) {
    return b >> 9 & 1 == 1 ? int256(m.recs[i].since) : int256(0);
}

function setSt(Monitor storage m, uint256 i, uint8 st, uint256 n, int256 t) {
    NormRec storage r = m.recs[i];
    uint256 b = nget(m, i);
    if (b & 7 == ACTIVE && b >> 7 & 1 == 1) {
        if (m.ended) {
            b |= 1 << 10;      // settle: t is the time of the last observation (see nbefore)
        } else {
            r.before = int96(nbefore(m, i, b) + (t - nsince(m, i, b)));
            b |= 1 << 8;
        }
    }
    b = b & ~uint256(7) | st;
    if (st == ACTIVE) {
        // a norm never active has every time zero: only others are written
        bool first = b >> 6 & 1 == 0;
        if (!first || t != 0) { r.since = int96(t); b |= 1 << 9; }
        b |= 1 << 7;
        if (first) {
            b |= 1 << 6;
            if (t != 0) { r.activatedAt = int96(t); b |= 1 << 9; }
            if (n != 0) { r.act = int64(int256(n)); b |= 1 << 8; }
        }
    }
    if (st == VIOLATED) b = b & ~uint256(0x18) | uint256(m.failed ? V_EXCUSED : V_VIOLATED) << 3;
    else if (st == FULFILLED || st == DISCHARGED) b = b & ~uint256(0x18) | uint256(V_FULFILLED) << 3;
    uint256 sh = (i & 15) << 4;
    m.sw[i >> 4] = m.sw[i >> 4] & ~(uint256(0xffff) << sh) | b << sh;
    if (st >= FULFILLED && !m.ended) {
        uint8 tm = mhead(m.data, i).tmode;
        if (tm == 1) CadlNormsWindows.clear(m.windows[i]);
        else if (tm == 2) CadlNormsMulti.clear(m.multis[i]);
        else if (tm == 3) CadlNormsMulti.gclear(m.generals[i]);
    }
}
"""


# The values of a quantity: EvalData.history holds, in one word, the last
# value (bits 0 to 168), the count of values (169 to 200) and the first
# value kept (201 to 232, see prune); hold, the values before the last. A
# value is its observation (bits 137 to 168), its kind (129 to 136), whether
# it is in EvalData.wide (bit 128: a string, or a number beyond int128) and
# the number as int128.
_HISTORY = """// The values of a quantity (cadl 0.3.55): the last one in the word of the
// quantity with their count and the first kept, the others a word each.
uint256 constant H_E = (1 << 169) - 1;

function hpush(EvalData storage data, bytes32 h, uint256 n, ValIn calldata v) {
    require(n >> 32 == 0, "an instance has at most 2**32 observations");
    uint256 meta = data.history[h];
    uint256 len = meta >> 169 & 0xffffffff;
    if (len > 0) data.hold[h][len - 1] = meta & H_E;
    uint256 w = n << 137 | uint256(v.k) << 129;
    if (v.k != K_T && v.n >= type(int128).min && v.n <= type(int128).max) {
        w |= uint256(uint128(int128(v.n)));
    } else {
        w |= 1 << 128;
        data.wide[h][len] = Stored(n, v.k, v.n, v.s);
    }
    data.history[h] = (meta >> 201) << 201 | (len + 1) << 169 | w;
}

/// Value i of the quantity with the hash h, whose word is meta.
function hent(EvalData storage data, bytes32 h, uint256 i, uint256 meta) view returns (uint256) {
    return i + 1 == (meta >> 169 & 0xffffffff) ? meta & H_E : data.hold[h][i];
}

function hval(EvalData storage data, bytes32 h, uint256 i, uint256 w) view returns (Val memory) {
    uint8 k = uint8(w >> 129);
    if (k == K_U) return Val(K_U, 0, "");
    if (w >> 128 & 1 == 1) { Stored storage s = data.wide[h][i]; return Val(s.k, s.n, s.s); }
    return Val(k, int256(int128(uint128(w))), "");
}

/// The value of the quantity with the hash k at observation p: the last
/// one at or before p, by a binary search over the values kept.
function hfind(EvalData storage data, bytes32 k, uint256 p) view returns (Val memory, bool) {
    uint256 meta = data.history[k];
    uint256 lo = meta >> 201;
    uint256 hi = meta >> 169 & 0xffffffff;
    if (lo >= hi || hent(data, k, lo, meta) >> 137 > p) return (Val(K_U, 0, ""), false);
    while (hi - lo > 1) {
        uint256 mid = (lo + hi) / 2;
        if (hent(data, k, mid, meta) >> 137 <= p) lo = mid; else hi = mid;
    }
    return (hval(data, k, lo, hent(data, k, lo, meta)), true);
}

"""


def _without_periods(t: str) -> str:
    """The base without the periods of suspensions (effects.for,
    docs/design/suspend-period.md), which the shared model does not
    encode: generate_shared refuses a contract with one."""
    t = _one(t, "bool constant HAS_PERIODS = true;", "bool constant HAS_PERIODS = false;")
    t = _one(t, "    // effects.for: the period of the suspensions this power makes\n"
                "    // (seconds * SCALE), when hasSuspendFor\n"
                "    bool hasSuspendFor; int256 suspendFor;\n", "")
    t = _one(t, "    // the end of the period of a suspension (effects.for), when hasRu\n"
                "    bool hasRu; int256 ru;\n", "")
    t = _one(t, "    if (HAS_PERIODS) r.hasRu = false;\n", "")
    i = t.index("function resumeDue(Monitor storage m, uint256 n, int256 t) {")
    j = t.index("\n}\n", i) + 3
    t = t[:i] + t[j:]
    t = _one(t, "        resumeDue(m, n, t);\n", "", 2)
    # effects.suspend as before the periods: applySuspend takes the NormDef
    # in storage, which the shared form reads into memory
    i = t.index("    /// effects.suspend, with the period of effects.for when there is one\n")
    j = t.index("\n    }\n", i) + len("\n    }\n\n")
    t = t[:i] + t[j:]
    t = _one(t, "applySuspend(m, d, n, t);", "applyEffects(m, d.suspend, ACTIVE, ACTIVE, SUSPENDED, n, t);")
    i = t.index("        // the suspended ones whose suspension has a period: that long after it\n")
    j = t.index("\n        }\n", i) + len("\n        }\n")
    t = t[:i] + t[j:]
    t = _one(t, "            // the end of a period (effects.for), only for a monitor that has one\n"
                "            if (HAS_PERIODS) h = keccak256(abi.encode(h, r.hasRu, r.ru));\n", "")
    assert "hasRu" not in t and "hasSuspendFor" not in t and "resumeDue" not in t and "applySuspend" not in t
    return t


# Regimes (Appendix A, A.7.1; F.5, "Contracts not in force") in the shared
# form: norms_monitor_regimes.sol with the regimes in the model (kind 16)
# and the state of the regimes in fewer words. The base gets the edits of
# the per-instance form (M._REGIME_EDITS), observe, finish and nextDeadline
# become observeCore, finishCore and nextDeadlineCore.
_REGIMES = r"""    // =========================================================================
    // Regimes (A.7.1; F.5, "Contracts not in force"), as in
    // norms_monitor_regimes.sol; the regimes are in the model (kind 16)
    // =========================================================================

    /// Only this address may call setRegime.
    address public orchestrator;
    bool internal regOut;            // the current regime does not have the contract in force
    bool internal isOut;             // the contract is not in force since outSince
    bool internal held;              // the last observation was left out
    bool internal hasTraceT;
    bool internal hasRegime;         // setRegime was called
    int96 internal traceT;
    int96 internal offset;           // time not in force, before outSince
    int96 internal outSince;
    string internal regime_;

    modifier onlyOrchestrator() {
        require(msg.sender == orchestrator, "only the orchestrator");
        _;
        _commit();
    }

    /// The initial regime, the regimes and whether each has the contract out of force.
    function mregimes() internal view returns (string memory initial, string[] memory names, bool[] memory outs) {
        return abi.decode(mrec(m.data, 16, 0), (string, string[], bool[]));
    }

    function initRegimes(address orchestrator_) internal {
        orchestrator = orchestrator_ == address(0) ? msg.sender : orchestrator_;
        (string memory initial, string[] memory names, bool[] memory outs) = mregimes();
        for (uint256 i = 0; i < names.length; i++) {
            if (keccak256(bytes(names[i])) == keccak256(bytes(initial))) regOut = outs[i];
        }
    }

    /// The current regime.
    function regime() external view returns (string memory) {
        if (hasRegime) return regime_;
        (string memory initial, , ) = mregimes();
        return initial;
    }

    /// The regime that is current from the next observation on (A.7.1).
    function setRegime(string calldata r) external onlyOrchestrator {
        (, string[] memory names, bool[] memory outs) = mregimes();
        bytes32 h = keccak256(bytes(r));
        uint256 i = 0;
        while (i < names.length && keccak256(bytes(names[i])) != h) i++;
        require(i < names.length, "'regime' must name a regime of the file");
        regime_ = r;
        hasRegime = true;
        regOut = outs[i];
    }

    /// Whether the current regime has the contract in force.
    function inForce() public view returns (bool) {
        return !regOut;
    }

    /// The time of the last observation (seconds * SCALE); lastT() is the
    /// clock of the contract at the last observation in force.
    function lastTraceT() external view returns (int256) { return traceT; }

    function observe(int256 t, ValIn[] calldata values, Msg[] calldata msgs,
                     bool hasState, string calldata state, bool end) external onlyReporter {
        require(t >= -MAX_T && t <= MAX_T, "'t' must be a finite number of at most 2**53 in absolute value");
        require(!hasTraceT || t >= traceT, "time is before the previous observation");
        traceT = int96(t);
        hasTraceT = true;
        int256 c;
        if (!regOut) {
            if (isOut) { offset += int96(t - outSince); isOut = false; }
            c = t - offset;
        } else {
            if (!isOut) { outSince = int96(t); isOut = true; }
            c = outSince - offset;
        }
        m.shift = t - c;
        if (m.ended || !isOut) {
            held = false;
            observeCore(c, values, msgs, hasState, state, end);
            return;
        }
        // not in force: the values wait for the next observation in force
        CadlNormsValues.checkObservation(values, msgs);
        held = !CadlNormsItems.hold(m, values, hasState, state, end);
        if (!held) settleOut(c);
    }

    /// The end of the instance at its last observation; when the contract
    /// was not in force there, on the stopped clock.
    function finish() external onlyReporter {
        if (held && !m.ended) {
            held = false;
            int256 c = outSince - offset;
            m.shift = traceT - c;
            settleOut(c);
            return;
        }
        finishCore();
    }

    /// As in the base; none while the contract is not in force.
    function nextDeadline() external view returns (bool has, int256 due) {
        if (isOut) return (false, 0);
        (has, due) = nextDeadlineCore();
        if (has) due += offset;
    }

    /// The settlement (F.5, item 6) at an observation at which the
    /// contract is not in force: nothing else of the observation applies.
    function settleOut(int256 c) internal {
        (uint8[] memory ns, uint8[] memory nv, uint8[] memory am, uint8[] memory gm) = marks();
        uint256 n = m.observations;
        string memory before = n == 0 && bytes(m.lc).length == 0 ? mheader(m.data).lcInitial : m.lc;
        opush(m.data, n, c, c + m.shift, before);
        m.observations = uint64(n + 1);
        m.lastT = int96(c);
        m.hasLastT = true;
        if (n == 0) {
            for (uint256 i = 0; i < m.nNorms; i++) {
                NormHead memory d = mhead(m.data, i);
                if (d.trigger < 0 && !d.target) setSt(m, i, ACTIVE, n, c);
            }
        }
        settle(n, c);
        finishItems(true);
        emitChanges(ns, nv, am, gm, c);
    }

"""


# The values of an observation at which the contract is not in force (in
# CadlNormsItems, beside record): whether the instance ends there.
_HOLD = """    function hold(Monitor storage m, ValIn[] calldata values, bool hasState, string calldata state, bool end)
            public returns (bool) {
        uint256 n = m.observations;
        string memory after_ = n == 0 && bytes(m.lc).length == 0 ? mheader(m.data).lcInitial : m.lc;
        if (hasState) after_ = state;
        if (m.data.hasLifecycle) {
            require(mlc(m.data, keccak256(bytes(after_)), false), "the state is not a state of the lifecycle");
        }
        for (uint256 i = 0; i < values.length; i++) {
            bytes32 h = keccak256(bytes(CadlNormsValues.canon(values[i].name)));
            if (n > 0) newKnown(m, h);
            prune(m, h);
            hpush(m.data, h, n, values[i]);
        }
        if (hasState) m.lc = state;
        return end || (m.data.hasLifecycle && mlc(m.data, keccak256(bytes(after_)), true));
    }

"""


def regime_edits(t: str) -> str:
    """The edits of the shared base `t` that the regimes need (times of the
    trace in the events and observations, observeCore, finishCore and
    nextDeadlineCore, and CadlNormsItems.hold); shared_regimes, and with
    versions norms_monitor_shared_versions."""
    from . import norms_monitor_sol as M
    for old, new in M._REGIME_EDITS:
        if "obsT" in old:
            continue          # see _obs: the time of the trace is in the word of the observation
        if old == "    int256 failedAt;\n}":
            old, new = "    int256 failedAt;\n", ("    int256 failedAt;\n"
                                                 "    int256 shift;              // the time of the trace minus the clock\n")
        elif old == "string memory before = n == 0 ? m.lcInitial : m.lc;":
            old = "string memory before = n == 0 ? mheader(m.data).lcInitial : m.lc;"
            new = "string memory before = n == 0 && bytes(m.lc).length == 0 ? mheader(m.data).lcInitial : m.lc;"
        t = _one(t, old, new)
    t = _one(t, "opush(m.data, n, t, t, before);", "opush(m.data, n, t, t + m.shift, before);")
    return _one(t, "library CadlNormsItems {\n", "library CadlNormsItems {\n" + _HOLD)


def shared_regimes(t: str) -> str:
    """The shared base `t` with the regimes (see _REGIMES)."""
    t = regime_edits(t)
    t = _one(t, "    // =========================================================================\n"
                "    // The instance (cadl 0.3.55)",
             _REGIMES + "    // =========================================================================\n"
                        "    // The instance (cadl 0.3.55)")
    t = _one(t, "    function initialize(address reporter_, address[] calldata model_) external {\n",
             "    function initialize(address reporter_, address orchestrator_, address[] calldata model_) external {\n")
    t = _one(t, "        m.hasGeneral = h.hasGeneral;\n", "        m.hasGeneral = h.hasGeneral;\n        initRegimes(orchestrator_);\n")
    t = _one(t, "    /// A monitor whose reporter is reporter_ (the caller when zero).\n"
                "    function create(address reporter_) external returns (address monitor) {\n",
             "    /// A monitor whose reporter is reporter_ and whose orchestrator (setRegime)\n"
             "    /// is orchestrator_ (the caller when zero).\n"
             "    function create(address reporter_, address orchestrator_) external returns (address monitor) {\n")
    t = _one(t, "CadlNormsMonitorBase(monitor).initialize(r, model);",
             "CadlNormsMonitorBase(monitor).initialize(r, orchestrator_ == address(0) ? msg.sender : orchestrator_, model);")
    return t


# The observations of an instance in one word each (see _obs).
_OBS = """
// The observations of an instance (cadl 0.3.55): one word each, data.obs[n]:
// the time on the clock of the contract (bits 0 to 95, int96), the time of
// the trace, `now` (bits 96 to 191; the same without regimes), and 1 + the
// index of the lifecycle state before it among the states of the model
// (bits 192 to 207; 0 without a lifecycle, where no one reads it).
function opush(EvalData storage data, uint256 n, int256 t, int256 now_, string memory st) {
    uint256 k = 0;
    if (data.hasLifecycle) {
        (string[] memory states, ) = abi.decode(mrec(data, 8, 0), (string[], string[]));
        bytes32 h = keccak256(bytes(st));
        for (uint256 i = 0; i < states.length; i++) {
            if (keccak256(bytes(states[i])) == h) { k = i + 1; break; }
        }
    }
    data.obs[n] = uint256(uint96(int96(t))) | uint256(uint96(int96(now_))) << 96 | k << 192;
}

function otime(EvalData storage data, uint256 n) view returns (int256) {
    return int96(uint96(data.obs[n]));
}

function onow(EvalData storage data, uint256 n) view returns (int256) {
    return int96(uint96(data.obs[n] >> 96));
}

function ostate(EvalData storage data, uint256 n) view returns (string memory) {
    uint256 k = data.obs[n] >> 192 & 0xffff;
    if (k == 0) return "";
    (string[] memory states, ) = abi.decode(mrec(data, 8, 0), (string[], string[]));
    return states[k - 1];
}
"""


def _subst_index(t: str, name: str, fn: str) -> str:
    """`X.name[i]` -> `fn(X, i)` for X data or m.data, with i balanced."""
    out, at = [], 0
    for m in re.finditer(r"\b((?:m\.)?data)\." + name + r"\[", t):
        if m.start() < at:
            continue
        i, depth = m.end(), 1
        while depth:
            depth += {"[": 1, "]": -1}.get(t[i], 0)
            i += 1
        out.append(t[at:m.start()] + f"{fn}({m.group(1)}, {t[m.end():i - 1]})")
        at = i
    return "".join(out) + t[at:]


def _obs(t: str) -> str:
    """The time, the time of the trace and the lifecycle state before an
    observation in one word (opush) instead of a new word in each of two
    arrays (three with regimes), and their lengths."""
    t = _one(t, "    int256[] obsT;\n", "    mapping(uint256 => uint256) obs;   // the observations (opush)\n")
    t = _one(t, "    string[] obsSt;          // lifecycle state before each observation\n", "")
    t = _one(t, 'if (h == keccak256("now")) return Val(K_N, data.obsT[p], "");',
             'if (h == keccak256("now")) return Val(K_N, onow(data, p), "");')
    t = _one(t, "        m.data.obsT.push(t);\n        m.data.obsSt.push(before);\n",
             "        opush(m.data, n, t, t, before);\n")
    t = _subst_index(t, "obsT", "otime")
    t = _subst_index(t, "obsSt", "ostate")
    assert "obsT" not in t and "obsSt" not in t
    return _one(t, "library CadlNormsEval {", _OBS + "\nlibrary CadlNormsEval {")


def _cut(t: str, head: str) -> tuple[str, str]:
    """The function of the contract that starts with `head` (with its doc
    comment), and t without it."""
    i = t.index(head)
    j = t.index("\n    }\n", i) + len("\n    }\n")
    k = i
    while t.rfind("\n", 0, k - 1) >= 0 and t[t.rfind("\n", 0, k - 1) + 1:k].lstrip().startswith("///"):
        k = t.rfind("\n", 0, k - 1) + 1
    return t[k:j], t[:k] + t[j:]


def _record_in_items(t: str) -> str:
    """The recording of an observation (record, prune, newKnown) moves from
    the implementation to CadlNormsItems, for the room of the regimes in
    the runtime code of the implementation (EIP-170)."""
    rec, t = _cut(t, "    function record(int256 t, ValIn[] calldata values,")
    pr, t = _cut(t, "    function prune(bytes32 h) internal {")
    nk, t = _cut(t, "    function newKnown(bytes32 h) internal view returns (bool) {")
    rec = _one(rec, "            internal returns (bool) {", "            public returns (bool) {")
    rec = _one(rec, "    function record(int256 t,", "    function record(Monitor storage m, int256 t,")
    rec = _one(rec, "if (n > 0) newKnown(h);\n            prune(h);", "if (n > 0) newKnown(m, h);\n            prune(m, h);")
    free = (pr.replace("    function prune(bytes32 h) internal {", "function prune(Monitor storage m, bytes32 h) {")
            + nk.replace("    function newKnown(bytes32 h) internal view returns (bool) {",
                         "function newKnown(Monitor storage m, bytes32 h) view returns (bool) {"))
    free = "\n".join(x[4:] if x.startswith("    ") else x for x in free.split("\n"))
    t = _one(t, "        if (newKnown(h)) m.data.known[h] = true;", "        if (newKnown(m, h)) m.data.known[h] = true;")
    t = _one(t, "bool endHere = record(t, values, hasState, state, end);",
             "bool endHere = CadlNormsItems.record(m, t, values, hasState, state, end);")
    i = t.index("library CadlNormsItems {\n") + len("library CadlNormsItems {\n")
    t = t[:i] + rec + "\n" + t[i:]
    t = _one(t, "library CadlNormsItems {\n", free + "\nlibrary CadlNormsItems {\n")
    # the copies of the operators of a norm (and their decoders) to CadlNormsMulti
    lm, t = _cut(t, "    function loadMulti(uint256 i) internal {")
    lg, t = _cut(t, "    function loadGeneral(uint256 i) internal {")
    lib = ""
    for x, old, new in ((lm, "    function loadMulti(uint256 i) internal {\n        if (m.loaded[i]) return;\n",
                         "    function load(Monitor storage m, uint256 i) public {\n"),
                        (lg, "    function loadGeneral(uint256 i) internal {\n        if (m.loaded[i]) return;\n",
                         "    function gload(Monitor storage m, uint256 i) public {\n")):
        lib += _one(x, old, new) + "\n"
    t = _one(t, "{ loadMulti(i); CadlNormsMulti.note(", "{ if (!m.loaded[i]) CadlNormsMulti.load(m, i); CadlNormsMulti.note(")
    t = _one(t, "{ loadGeneral(i); CadlNormsMulti.gnote(", "{ if (!m.loaded[i]) CadlNormsMulti.gload(m, i); CadlNormsMulti.gnote(")
    i = t.index("library CadlNormsMulti {\n") + len("library CadlNormsMulti {\n")
    return t[:i] + lib + t[i:]


def shared_base(base: str) -> str:
    """The base contract of the shared form, from that of the per-instance form."""
    t = _without_periods(base)
    # limit: (F.5, item 9) is left out (model_of refuses it): no count in the
    # record of a norm, and nothing to judge
    t = _one(t, "    uint256 count;      // occurrences of the content of a norm with `limit:`\n", "")
    for start in ("    /// The number of occurrences of a content that is an event (one per\n",
                  "    /// An active norm with `limit:` at observation n (F.5, item 9): each\n"):
        i = t.index(start)
        j = t.index("\n    }\n", i) + len("\n    }\n\n")
        t = t[:i] + t[j:]
    t = _one(t, "        if (m.recs[i].state == ACTIVE && d.hasLimit) v = judgeLimit(m, i, n, t, msgs, created);\n", "")
    t = _one(t, "if (m.recs[i].state == ACTIVE && !d.hasLimit && (d.kind == OBLIGATION",
             "if (m.recs[i].state == ACTIVE && (d.kind == OBLIGATION")
    t = _one(t, "(d.until >= 0 || d.hasLimit || (d.kind", "(d.until >= 0 || (d.kind")
    # the filling of the model by the constructor gives way to the instance
    i = t.index("    // =========================================================================\n"
                "    // Filling the model")
    t = t[:i] + _INSTANCE + "\n"
    t = _one(t, "struct EvalData {\n    Node[] nodes;\n",
             "struct EvalData {\n    Node[] nodes;\n"
             "    address[] model;      // the data contracts of the shared model\n")
    t = _one(t, "    bool failed;               // an assumption has failed\n    int256 failedAt;\n}\n",
             "    bool failed;               // an assumption has failed\n    int256 failedAt;\n"
             "    // --- the shared model: counts read at initialize, and the norms whose\n"
             "    // operators (Multi, General) the instance has copied\n"
             "    uint256 nNorms;\n    uint256 nRules;\n    mapping(uint256 => bool) loaded;\n}\n"
             + _READ)
    # nodes
    t = _one(t, "Node storage nd", "Node memory nd", 8)
    t = _one(t, "Node memory nd = data.nodes[id];", "Node memory nd = mnode(data, id);", 2)
    # the operator of a content with one temporal operator
    t = _one(t, "Temporal storage tm", "Temporal memory tm", 4)
    # items
    t = _replace_in(t, "library CadlNormsItems {", "\n}\n", "Item[] storage", "Item[] memory", 7)
    t = _replace_in(t, "library CadlNormsItems {", "\n}\n", "Item storage it", "Item memory it", 2)
    # norms
    t, c = re.subn(r"NormDef storage d = m\.normDefs\[(\w+)\];", r"NormDef memory d = mnorm(m.data, \1);", t)
    assert c >= 10, c
    t = t.replace("m.normDefs.length", "m.nNorms")
    t = re.sub(r"m\.normDefs\[(\w+)\]\.", r"mnorm(m.data, \1).", t)
    assert "m.normDefs" not in t, t[t.index("m.normDefs") - 200:t.index("m.normDefs") + 100]
    # terms and rules
    t = re.sub(r"m\.terms\[([^\[\]]+)\]", r"mterm(m.data, \1)", t)
    assert "m.terms" not in t
    t = _one(t, "Term storage", "Term memory", 3)
    t = _one(t, "Rule storage r = m.rules[i];", "Rule memory r = abi.decode(mrec(m.data, 4, i), (Rule));")
    t = _one(t, "m.rules.length", "m.nRules", 2)
    t = _one(t, "Pat storage pat", "Pat memory pat")
    t = _one(t, "uint256[] storage targets", "uint256[] memory targets")
    t = _one(t, "ActorDecl storage a = m.actors[keccak256(bytes(name))];",
             "ActorDecl memory a = mactor(m.data, keccak256(bytes(name)));")
    # lifecycle and the names read inside a temporal operator
    t = _one(t, "m.lcTerminal[keccak256(bytes(m.data.obsSt[n]))]",
             "mlc(m.data, keccak256(bytes(m.data.obsSt[n])), true)")
    t = _one(t, "string memory before = n == 0 ? m.lcInitial : m.lc;",
             "string memory before = n == 0 ? mheader(m.data).lcInitial : m.lc;")
    t = _one(t, "require(m.lcStates[keccak256(bytes(after_))], ",
             "require(mlc(m.data, keccak256(bytes(after_)), false), ")
    t = _one(t, "m.lcTerminal[keccak256(bytes(after_))]", "mlc(m.data, keccak256(bytes(after_)), true)")
    t = _one(t, "!m.temporalName[h]", "!mtname(m.data, h)")
    # the record of a norm starts zero: act is read only once the norm was active
    t = _one(t, "if (inForce && r.act == int256(n))", "if (inForce && r.hasAt && r.act == int256(n))")
    t = _one(t, "r.hasAt, r.activatedAt, r.act,", "r.hasAt, r.activatedAt, r.hasAt ? int256(r.act) : int256(-1),")
    t = _state(t)
    t = _status(t)
    t = _words(t)
    # the contract: the instance is a clone
    t = _one(t, "    string public contractId;\n    Monitor internal m;\n",
             "    Monitor internal m;\n    bool private initialized;\n")
    t = _one(t, "    /// The reporter is `reporter_`, or the deployer when it is the zero address.\n"
                "    constructor(address reporter_) {\n"
                "        reporter = reporter_ == address(0) ? msg.sender : reporter_;\n    }\n", "")
    items = ("mitems(m.data, 5, m.assumeRecs.length), m.assumeRecs, "
             "mitems(m.data, 6, m.guaranteeRecs.length), m.guaranteeRecs")
    t = _one(t, "CadlNormsItems.pending(m.assumeItems, m.assumeRecs, m.guaranteeItems,\n"
                "                                                       m.guaranteeRecs)",
             f"CadlNormsItems.pending({items})")
    t = _one(t, "CadlNormsItems.step(m.assumeItems, m.assumeRecs, m.guaranteeItems, m.guaranteeRecs, m.data, n, was)",
             f"CadlNormsItems.step({items}, m.data, n, was)")
    t = _one(t, "CadlNormsItems.finish(m.assumeItems, m.assumeRecs, m.guaranteeItems, m.guaranteeRecs, endHere)",
             f"CadlNormsItems.finish({items}, endHere)")
    t = _one(t, """            if (d.tmode == 1) CadlNormsWindows.note(m.windows[i], m.data, m.temporals[i], n, t);
            else if (d.tmode == 2) CadlNormsMulti.note(m.multis[i], m.data, n, t);
            else CadlNormsMulti.gnote(m.generals[i], m.data, n);""",
             """            if (d.tmode == 1) CadlNormsWindows.note(m.windows[i], m.data, mtemporal(m.data, i), n, t);
            else if (d.tmode == 2) { loadMulti(i); CadlNormsMulti.note(m.multis[i], m.data, n, t); }
            else { loadGeneral(i); CadlNormsMulti.gnote(m.generals[i], m.data, n); }""")
    t = _one(t, "CadlNormsWindows.judge(m.windows[i], m.data, m.temporals[i], n, t, open)",
             "CadlNormsWindows.judge(m.windows[i], m.data, mtemporal(m.data, i), n, t, open)")
    # the fixed fields of a norm and of a term, where they suffice
    head = {"kind", "tmode", "trigger", "until", "content", "target", "hasDeadline", "deadline"}
    t = re.sub(r"mnorm\(m\.data, (\w+)\)\.(" + "|".join(sorted(head)) + r")\b",
               r"mhead(m.data, \1).\2", t)
    t = re.sub(r"mterm\(m\.data, ([^()]*(?:\([^()]*\))?[^()]*)\)\.(kind|root)\b",
               r"mthead(m.data, \1).\2", t)
    pieces = re.split(r"(?=\n    function )", t)
    for k, piece in enumerate(pieces):
        if "NormDef memory d = mnorm(" not in piece:
            continue
        used = set(re.findall(r"(?<![\w.])d\.(\w+)", piece))
        if used <= head:
            pieces[k] = piece.replace("NormDef memory d = mnorm(", "NormHead memory d = mhead(")
    t = "".join(pieces)
    t = _one(t, """        Term memory term = mterm(m.data, j);
        if (term.kind == T_EVENT) {""", """        TermHead memory th = mthead(m.data, j);
        if (th.kind == T_PREDICATE) {
            Val memory now_ = evalTruth(m, th.root, n, n);
            if (!(now_.k == K_B && now_.n == 1)) return false;
            if (n == 0) return true;
            Val memory prev = evalTruth(m, th.root, n - 1, n - 1);
            return !(prev.k == K_B && prev.n == 1);
        }
        if (th.kind != T_EVENT && th.kind != T_MESSAGE) return false;
        Term memory term = mterm(m.data, j);
        if (term.kind == T_EVENT) {""")
    for gone in ("m.temporals", "m.lcStates", "m.lcTerminal", "m.lcInitial", "m.actors[",
                 "m.temporalName", "m.assumeItems", "m.guaranteeItems", "m.rules", "data.nodes["):
        assert gone not in t, gone
    # compiled contents (norms_monitor_compiled): the roots of the subtrees
    # that read only values are handed to their library
    t = _one(t, "    function ev(EvalData storage data, uint256 id, uint256 p, uint256 n) internal returns (Val memory) {\n",
             "    function ev(EvalData storage data, uint256 id, uint256 p, uint256 n) internal returns (Val memory) {\n"
             "        { uint256 c = croot(id); if (c != 0) return cev(data, c, id, p); }\n")
    t = _one(t, "    return truthOf(CadlNormsEval.evaluate(m.data, root, p, n));\n",
             "    uint256 c = croot(root);\n"
             "    if (c != 0) return truthOf(cev(m.data, c, root, p));\n"
             "    return truthOf(CadlNormsEval.evaluate(m.data, root, p, n));\n")
    t = _one(t, "        TermHead memory th = mthead(m.data, j);\n        if (th.kind == T_PREDICATE) {\n",
             "        { uint256 c = ctroot(j); if (c != 0) return tocc(m.data, c, j, n, msgs, created); }\n"
             "        TermHead memory th = mthead(m.data, j);\n        if (th.kind == T_PREDICATE) {\n")
    t, c = re.subn(r"mnorm\((m\.data|data), (\w+)\)\.id\b", r"mnormId(\1, \2)", t)
    assert c >= 2, c
    return _record_in_items(_obs(t))


def data_contract(name: str, data: bytes) -> str:
    return "\n".join([
        f"/// Part of the model of the monitor (cadl 0.3.55): its code is a STOP byte and",
        f"/// {len(data)} bytes of the model.",
        f"contract {name} {{",
        "    constructor() {",
        f'        bytes memory b = hex"00{data.hex()}";',
        "        assembly { return(add(b, 32), mload(b)) }",
        "    }",
        "}",
    ])


def refuse_periods(contracts) -> None:
    """The shared model does not encode the period of a suspension
    (effects.for, docs/design/suspend-period.md): refuse `contracts` (the
    contract, or the contract in each version) when a power has one."""
    timed = sorted({n.id for c in contracts for n in c.norms
                    if n.kind == "power" and n.effects is not None
                    and getattr(n.effects, "suspend_for_ms", None) is not None})
    if timed:
        raise NormsTargetUnsupported([
            f"the shared model (--shared-model) does not encode the period of a suspension "
            f"(effects.for of {', '.join(timed)}); generate this monitor per instance"])


def generate_shared(sos: SoSDefinition, contract: ContractDef, name: str | None = None) -> str:
    """The Solidity text of the monitor of one contract with a shared model:
    the libraries, the implementation `name` (default `monitor_name`), the
    data contracts `<name>Data<k>` and CadlNormsMonitorFactory."""
    from . import norms_monitor_sol as M
    from ..norms_ir import regime_data
    refuse_periods([contract])
    regimes = regime_data(sos, contract) is not None
    sol_name = name or M.monitor_name(contract.id)
    text = M.generate_norms_monitor_sol(sos, contract, sol_name, check=False)
    md = model_of(text)
    recs = records(md)
    data = blob(recs)
    parts = chunks(data)
    bases = fixed_bases(recs)
    base = shared_base(M._base(None))
    if regimes:
        base = shared_regimes(base)
    ctext, nlibs = compiled(md)
    ttext, ntlibs = compiled_terms(md)
    lines = [
        "// SPDX-License-Identifier: Apache-2.0",
        f"// Norms monitor of contract {contract.id} (Appendix F of the CADL specification,",
        "// norms 0.1) with a shared model. Generated by `cadl codegen -t solidity`.",
        "// Do not edit.",
        f"// Compile with solc {M.SOLC_CHECKED[0]} to {M.SOLC_CHECKED[1]} and --optimize. Deploy once: the",
        "// libraries CadlNormsValues, "
        + "".join(f"CadlNormsCompiled{k}, " for k in range(nlibs))
        + "".join(f"CadlNormsTerms{k}, " for k in range(ntlibs))
        + "CadlNormsEval, CadlNormsWindows, CadlNormsMulti,",
        "// CadlNormsItems and CadlNormsActs (in this order, linked), the data contracts",
        f"// {', '.join(f'{sol_name}Data{k}' for k in range(len(parts)))}, the implementation {sol_name},",
        "// and CadlNormsMonitorFactory(implementation, [data contracts in order]). Then",
        ("// factory.create(reporter, orchestrator) creates the monitor of each contract instance."
         if regimes else "// factory.create(reporter) creates the monitor of each contract instance."),
        f"pragma solidity >={M.SOLC_CHECKED[0]} <={M.SOLC_CHECKED[1]};",
        "",
        base,
        "",
        "// Where the records of one size start in the model (see mread).",
        *[f"uint256 constant {k} = {v};" for k, v in sorted(bases.items())],
        "",
        "/// The implementation: its clones are the monitors of the contract instances.",
        f"contract {sol_name} is CadlNormsMonitorBase {{}}",
        "",
        ctext,
        ttext,
        *[data_contract(f"{sol_name}Data{k}", p) + "\n" for k, p in enumerate(parts)],
    ]
    text = "\n".join(lines)
    if shared_runtime(text) > M.RUNTIME_LIMIT:
        from ..norms_ir import MonitorTooLarge
        raise MonitorTooLarge([
            f"the implementation of the shared model is estimated at {shared_runtime(text)} B "
            f"of runtime code, above {M.RUNTIME_LIMIT} B (EIP-170)"])
    return text


# Upper estimates of the runtime code of the implementation (bytes), without
# and with regimes, with versions (norms_monitor_shared_versions; the
# amendments in CadlNormsVersions), and with both: measured with solc 0.8.24 and 0.8.37, 1 and 200 runs
# (with record and the copies of the operators in the libraries), plus
# about 0.5 %; and per line of `croot` (the compiled roots of 32 node ids,
# up to the last one), which the implementation reads (evalTruth) and
# which grows with the model.
SHARED_RUNTIME = 19250
SHARED_REGIMES_RUNTIME = 22800
SHARED_VERSIONS_RUNTIME = 20700
SHARED_REGIMES_VERSIONS_RUNTIME = 22900
CROOT_LINE = 88


def shared_runtime(text: str) -> int:
    """The estimate of the runtime code of the implementation of `text`."""
    i = text.find("\nfunction croot(uint256 id)")
    lines = text[i:text.index("\n}\n", i)].count("if (id < ") if i >= 0 else 0
    regimes, versions = "function setRegime(" in text, "function setVersion(" in text
    base = (SHARED_REGIMES_VERSIONS_RUNTIME if regimes and versions else SHARED_REGIMES_RUNTIME if regimes
            else SHARED_VERSIONS_RUNTIME if versions else SHARED_RUNTIME)
    return base + CROOT_LINE * lines


def shared_report(text: str) -> str:
    """One line on a monitor with a shared model: its data contracts and
    the estimate of the runtime code of its implementation."""
    sizes = [len(m.group(1)) // 2 - 1 for m in re.finditer(r'bytes memory b = hex"([0-9a-f]*)";', text)]
    return (f"shared model: {sum(sizes)} B in {len(sizes)} data contract(s) "
            f"({', '.join(str(x) for x in sizes)} B; at most {CHUNK} each, EIP-170); "
            f"implementation runtime code {shared_runtime(text)} B of 24576 (estimate); compiled "
            f"contents and terms in {len(re.findall(r'^library CadlNormsCompiled', text, re.M))} + "
            f"{len(re.findall(r'^library CadlNormsTerms', text, re.M))} libraries; a clone per "
            f"instance: CadlNormsMonitorFactory.create(reporter"
            f"{', orchestrator' if 'function setRegime(' in text or 'function setVersion(' in text else ''})")
