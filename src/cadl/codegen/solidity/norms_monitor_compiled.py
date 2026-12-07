"""Compiled contents for the Solidity norms monitor with a shared model.

The interpreter of the monitor (CadlNormsEval.ev) reads every node of a
predicate from the model, builds the key of every quantity it reads
(`string.concat` and keccak256) and calls CadlNormsValues.binop for every
comparison. For the nodes that only read values (literals, names,
quantities, the request, NOT, AND, OR, comparisons, IN) this module
writes one Solidity function per node instead, with the keys hashed at
compile time, into the libraries `CadlNormsCompiled<k>`. CadlNormsEval.ev
calls them for the roots of such subtrees (`croot`); the other nodes
(temporal operators, the values of a General content, actor references
with an index variable) stay interpreted, and so do the subtrees below
them that cannot be compiled.

A compiled node gives the value the interpreter gives (the same order of
the cases of `nameVal`, `memVal`, `andOr`, `inVals`, `binop`); AND and OR
stop at a decisive left operand, which changes nothing since the
compiled nodes only read storage.
"""
from __future__ import annotations

# operators and kinds, as in norms_monitor_base.sol
OP_LIT, OP_NAME, OP_SYM, OP_MEM, OP_REQ, OP_NOT, OP_AND, OP_OR, OP_BIN, OP_IN = range(10)
I_NONE, I_LIT, I_VAR, I_ANY = range(4)

# The nodes of one library CadlNormsCompiled<k>: its runtime code stays
# well below EIP-170 (at most 85 B a node and 4 kB for the helpers with
# solc 0.8.24 and 0.8.37, 1 and 200 optimizer runs, on the test contracts
# and the IW3IP disclosure contract). A root with more nodes is interpreted.
NODES_PER_LIBRARY = 120


def _str(b: bytes) -> str:
    return f'string(hex"{b.hex()}")' if b else '""'


def _hash(b: bytes) -> str:
    return f'keccak256(hex"{b.hex()}")'


def _compilable(md: dict) -> list[bool]:
    nodes = md["nodes"]
    memo: dict[int, bool] = {}

    def ok(i: int) -> bool:
        if i in memo:
            return memo[i]
        op, _bop, a, b, _d, ik = nodes[i][:6]
        if op in (OP_LIT, OP_NAME, OP_REQ):
            r = True
        elif op in (OP_SYM, OP_MEM):
            r = ik in (I_NONE, I_LIT)
        elif op == OP_NOT:
            r = ok(a)
        elif op in (OP_AND, OP_OR, OP_BIN):
            r = ok(a) and ok(b)
        elif op == OP_IN:
            r = ok(a) and all(ok(x) for x in nodes[i][9])
        else:
            r = False
        memo[i] = r
        return r

    return [ok(i) for i in range(len(nodes))]


def roots(md: dict) -> list[int]:
    """The compiled nodes that no compiled node reads: the ones the
    interpreter hands over."""
    nodes = md["nodes"]
    can = _compilable(md)
    child = set()
    for i, x in enumerate(nodes):
        if not can[i]:
            continue
        op = x[0]
        if op == OP_NOT:
            child.add(x[2])
        elif op in (OP_AND, OP_OR, OP_BIN):
            child.update((x[2], x[3]))
        elif op == OP_IN:
            child.add(x[2])
            child.update(x[9])
    return [i for i in range(len(nodes)) if can[i] and i not in child]


def _subtree(md: dict, i: int) -> list[int]:
    x = md["nodes"][i]
    op = x[0]
    kids = [x[2]] if op == OP_NOT else [x[2], x[3]] if op in (OP_AND, OP_OR, OP_BIN) else \
        [x[2], *x[9]] if op == OP_IN else []
    out = [i]
    for k in kids:
        out += _subtree(md, k)
    return out


def _fn(md: dict, i: int) -> str:
    """The function of node i."""
    op, bop, a, b, _d, ik, s1, s2, s3, items, lit = md["nodes"][i]
    head = f"    function n{i}(EvalData storage data, uint256 p) private view returns (Val memory) {{\n"
    if op == OP_LIT:
        body = f"        return Val({lit[0]}, {lit[1]}, {_str(lit[2])});\n"
    elif op == OP_NAME:
        body = f"        bytes32 h = {_hash(s1)};\n"
        body += "        if (data.hasBinding[h]) return CadlNormsEval.stored(data.bindings[h]);\n"
        if s1 == b"now":
            body += "        return Val(K_N, data.obsT[p], \"\");\n"
        else:
            if s1 == b"state":
                body += "        if (data.hasLifecycle) return Val(K_T, 0, data.obsSt[p]);\n"
            body += ("        if (data.known[h]) { (Val memory v, ) = lk(data, h, p); return v; }\n"
                     f"        return Val(K_S, 0, {_str(s1)});\n")
    elif op == OP_SYM:
        text = s1 if ik == I_NONE else s1 + b"[" + s2 + b"]"
        body = f"        return Val(K_S, 0, {_str(text)});\n"
    elif op == OP_MEM:
        if ik == I_NONE:
            body = f"        (Val memory v, ) = lk(data, {_hash(s1 + b'.' + s3)}, p);\n        return v;\n"
        else:
            body = (f"        (Val memory w, bool found) = lk(data, {_hash(s1 + b'[' + s2 + b'].' + s3)}, p);\n"
                    "        if (found) return w;\n"
                    f"        (Val memory x, ) = lk(data, {_hash(s1 + b'.' + s3)}, p);\n        return x;\n")
    elif op == OP_REQ:
        body = (f"        bytes32 h = {_hash(s1)};\n"
                "        if (!data.hasRequest[h]) return Val(K_U, 0, \"\");\n"
                "        return CadlNormsEval.stored(data.request[h]);\n")
    elif op == OP_NOT:
        body = (f"        Val memory v = CadlNormsEval.truth(n{a}(data, p));\n"
                "        if (v.k != K_B) return v;\n"
                "        return CadlNormsEval.boolVal(v.n == 0);\n")
    elif op in (OP_AND, OP_OR):
        stop = 1 if op == OP_OR else 0
        body = (f"        Val memory l = CadlNormsEval.truth(n{a}(data, p));\n"
                f"        if (l.k == K_B && l.n == {stop}) return l;\n"
                f"        return CadlNormsEval.andOr({'true' if op == OP_OR else 'false'}, l, "
                f"CadlNormsEval.truth(n{b}(data, p)));\n")
    elif op == OP_BIN:
        body = f"        return bin({bop}, n{a}(data, p), n{b}(data, p));\n"
    else:  # OP_IN
        body = (f"        Val memory l = n{a}(data, p);\n"
                "        if (l.k == K_U || l.k == K_D) return l;\n"
                f"        Val[] memory items = new Val[]({len(items)});\n"
                + "".join(f"        items[{k}] = n{x}(data, p);\n" for k, x in enumerate(items))
                + "        return CadlNormsEval.inVals(l, items);\n")
    return head + body + "    }\n"


_HELPERS = """    /// CadlNormsEval.lookup with the key hashed.
    function lk(EvalData storage data, bytes32 k, uint256 p) private view returns (Val memory v, bool found) {
        Stored[] storage h = data.history[k];
        uint256 lo = data.head[k];
        uint256 hi = h.length;
        if (lo >= hi || h[lo].idx > p) return (Val(K_U, 0, ""), false);
        while (hi - lo > 1) {
            uint256 mid = (lo + hi) / 2;
            if (h[mid].idx <= p) lo = mid; else hi = mid;
        }
        return (CadlNormsEval.stored(h[lo]), true);
    }

    /// CadlNormsValues.binop, inside the library (no call).
    function bin(uint8 bop, Val memory l, Val memory r) private pure returns (Val memory) {
        if (l.k == K_U || r.k == K_U) return Val(K_U, 0, "");
        if (l.k == K_D || r.k == K_D) return Val(K_D, 0, "");
        if (CadlNormsValues.symBad(bop, l, r) || CadlNormsValues.symBad(bop, r, l)) return Val(K_U, 0, "");
        if (bop == B_EQ) return CadlNormsValues.boolVal(CadlNormsValues.eqVal(l, r));
        if (bop == B_NE) return CadlNormsValues.boolVal(!CadlNormsValues.eqVal(l, r));
        bool ln = l.k == K_N || l.k == K_B;
        bool rn = r.k == K_N || r.k == K_B;
        if (bop <= B_GE) {
            if (ln && rn) {
                int256 a = l.k == K_B ? l.n * SCALE : l.n;
                int256 b = r.k == K_B ? r.n * SCALE : r.n;
                return CadlNormsValues.order(bop, a < b ? int256(-1) : a > b ? int256(1) : int256(0));
            }
            if (l.k == K_T && r.k == K_T) return CadlNormsValues.order(bop, CadlNormsValues.compareText(l.s, r.s));
            return Val(K_U, 0, "");
        }
        if (l.k != K_N || r.k != K_N) return Val(K_U, 0, "");
        if (bop == B_ADD) return Val(K_N, l.n + r.n, "");
        return Val(K_N, l.n - r.n, "");
    }
"""


def _dispatch(ids: list[int], indent: str = "        ") -> str:
    """A balanced tree of comparisons that calls n<id> for the id."""
    if len(ids) == 1:
        return f"{indent}return n{ids[0]}(data, p);\n"
    mid = len(ids) // 2
    return (f"{indent}if (id < {ids[mid]}) {{\n" + _dispatch(ids[:mid], indent + "    ")
            + f"{indent}}}\n" + _dispatch(ids[mid:], indent))


def _croot(lib_of: dict[int, int], fn: str = "croot") -> str:
    """`croot(id)`: 1 + the library of a compiled root, 0 for the others;
    32 nodes of one byte per constant word."""
    if not lib_of:
        return f"function {fn}(uint256) pure returns (uint256) {{ return 0; }}\n"
    words: dict[int, int] = {}
    for i, k in lib_of.items():
        words[i // 32] = words.get(i // 32, 0) | ((k + 1) << (8 * (i % 32)))
    out = [f"function {fn}(uint256 id) pure returns (uint256) {{"]
    for w in sorted(words):
        out.append(f"    if (id < {32 * (w + 1)}) return id < {32 * w} ? 0 : "
                   f"(0x{words[w]:064x} >> (8 * (id - {32 * w}))) & 0xff;")
    out.append("    return 0;")
    out.append("}")
    return "\n".join(out) + "\n"


def compiled(md: dict) -> tuple[str, int]:
    """The Solidity text of `croot`, the libraries CadlNormsCompiled<k> and
    `cev` (the call of the library of a root), and the number of
    libraries."""
    rs = roots(md)
    groups: list[list[int]] = []
    size = NODES_PER_LIBRARY
    for r in rs:
        n = len(_subtree(md, r))
        if n > NODES_PER_LIBRARY:
            continue  # interpreted: its library would be above EIP-170
        if size + n > NODES_PER_LIBRARY:
            groups.append([])
            size = 0
        groups[-1].append(r)
        size += n
    lib_of = {r: k for k, g in enumerate(groups) for r in g}
    out = ["// Compiled contents (norms_monitor_compiled.py): the roots of the subtrees",
           "// that read only values, one function per node, keys hashed at compile time.",
           _croot(lib_of)]
    for k, g in enumerate(groups):
        out.append(f"library CadlNormsCompiled{k} {{")
        out.append("    function ev(EvalData storage data, uint256 id, uint256 p) public view returns (Val memory) {")
        out.append(_dispatch(sorted(g)).rstrip("\n"))
        out.append("    }\n")
        out.append(_HELPERS)
        for i in sorted({i for r in g for i in _subtree(md, r)}):
            out.append(_fn(md, i))
        out.append("}\n")
    out.append("/// The value of the compiled root id (croot(id) == k + 1) at observation p.")
    out.append("function cev(EvalData storage data, uint256 k, uint256 id, uint256 p) view returns (Val memory) {")
    for k in range(len(groups)):
        out.append(f"    if (k == {k + 1}) return CadlNormsCompiled{k}.ev(data, id, p);")
    out.append("    revert();")
    out.append("}")
    return "\n".join(out) + "\n", len(groups)


# --- terms: the message and event terms of CadlNormsActs.occurs --------------------

T_EVENT, T_MESSAGE = 1, 2


def _term_ok(md: dict, term: list) -> bool:
    kind = term[0]
    if kind == T_EVENT:
        return True
    if kind != T_MESSAGE:
        return False
    can = _compilable(md)
    return all(can[a] for a in term[7])


def _pattern(md: dict, pat: list, fn: str) -> str:
    """`fn(data, actual)`: CadlNormsActs.actorMatches for the pattern pat,
    with the declaration of its actor read at compile time."""
    name, ik, idx, has_range, lo, hi = pat
    decl = md["actors"].get(name)
    out = [f"    function {fn}(EvalData storage data, string calldata actual) private view returns (bool) {{"]
    if decl is None or not decl[0]:
        out.append("        data; actual;")
        out.append("        return false;")
        out.append("    }\n")
        return "\n".join(out)
    _declared, indexed, has_lo, dlo, has_hi, dhi = decl
    out.append("        (bytes32 nh, bool hasIdx, uint256 i) = split(actual);")
    out.append(f"        if (nh != {_hash(name)}) return false;")
    if not indexed:
        # isMember: an actor without index matches only without index; I_ANY needs one
        out.append("        if (hasIdx) return false;")
        if ik == I_ANY:
            out.append("        data; i;")
            out.append("        return false;")
        elif ik == I_VAR:
            out.append("        i;")
            out.append(_var_tail(name, idx))
        else:
            out.append("        data; i;")
            text = name if ik == I_NONE else name + b"[" + idx + b"]"
            out.append(f"        return keccak256(bytes(actual)) == {_hash(text)};")
        out.append("    }\n")
        return "\n".join(out)
    out.append("        if (!hasIdx) return false;")
    out.append("        bytes calldata ix = bytes(actual)[i + 1:bytes(actual).length - 1];")
    out.append("        if (!digits(ix)) return false;")
    out.append("        int256 v = parse(ix);")
    if has_lo:
        out.append(f"        if (v < {dlo}) return false;")
    if has_hi:
        out.append(f"        if (v > {dhi}) return false;")
    if ik == I_ANY:
        out.append("        data;")
        out.append(f"        return v >= {lo} && v <= {hi};" if has_range else "        v;\n        return true;")
    elif ik == I_VAR:
        out.append(_var_tail(name, idx))
    else:
        out.append("        data;")
        text = name if ik == I_NONE else name + b"[" + idx + b"]"
        out.append(f"        return keccak256(bytes(actual)) == {_hash(text)};")
    out.append("    }\n")
    return "\n".join(out)


def _var_tail(name: bytes, idx: bytes) -> str:
    """actorText of an index variable: bound, the text with its value; else any."""
    return (f"        bytes32 hv = {_hash(idx)};\n"
            "        if (!data.hasBinding[hv]) return true;\n"
            "        Stored storage b = data.bindings[hv];\n"
            "        string memory text = b.k == K_T ? b.s : itext(b.n / SCALE);\n"
            f"        return keccak256(bytes(actual)) == keccak256(bytes(string.concat({_str(name)}, \"[\", text, \"]\")));")


_TERM_HELPERS = """    /// CadlNormsValues.splitActor: the hash of the name, whether an index
    /// follows, and where the name ends.
    function split(string calldata actual) private pure returns (bytes32 nh, bool hasIdx, uint256 i) {
        bytes calldata b = bytes(actual);
        while (i < b.length && b[i] != "[") i++;
        nh = keccak256(b[0:i]);
        hasIdx = i < b.length && b[b.length - 1] == "]";
    }

    function digits(bytes calldata b) private pure returns (bool) {
        if (b.length == 0) return false;
        for (uint256 i = 0; i < b.length; i++) if (b[i] < "0" || b[i] > "9") return false;
        return true;
    }

    function parse(bytes calldata b) private pure returns (int256 v) {
        for (uint256 i = 0; i < b.length; i++) v = v * 10 + int256(uint256(uint8(b[i])) - 48);
    }

    function itext(int256 v) private pure returns (string memory) {
        if (v == 0) return "0";
        bool neg = v < 0;
        uint256 u = neg ? uint256(-v) : uint256(v);
        bytes memory out;
        while (u > 0) { out = abi.encodePacked(bytes1(uint8(48 + u % 10)), out); u /= 10; }
        return neg ? string.concat("-", string(out)) : string(out);
    }

    /// CadlNormsActs.eqRaw.
    function eqRaw(Val memory w, ValIn calldata a) private pure returns (bool) {
        if (w.k == K_U || w.k == K_D || a.k == K_U) return false;
        if ((w.k == K_B) != (a.k == K_B)) return false;
        if (w.k == K_T || w.k == K_S) return a.k == K_T && keccak256(bytes(w.s)) == keccak256(bytes(a.s));
        if (a.k == K_T) return false;
        return w.n == a.n;
    }
"""


def _term_fn(md: dict, j: int) -> str:
    term = md["terms"][j]
    kind, text = term[0], term[1]
    if kind == T_EVENT:
        return (f"    function t{j}(EvalData storage data, uint256 n, Msg[] calldata msgs, Ev[] memory created)"
                " private view returns (bool) {\n"
                "        data; n; msgs;\n"
                + "".join([f"        bytes32 h = {_hash(text)};\n",
                           "        for (uint256 e = 0; e < created.length; e++)"
                           " if (keccak256(bytes(created[e].name)) == h) return true;\n",
                           "        return false;\n    }\n"]))
    _k, _t, _root, sender, receiver, msg, has_args, args = term
    out = [f"    function t{j}(EvalData storage data, uint256 n, Msg[] calldata msgs, Ev[] memory created)"
           " private view returns (bool) {",
           "        created;",
           f"        bytes32 h = {_hash(msg)};",
           "        for (uint256 k = 0; k < msgs.length; k++) {",
           "            Msg calldata x = msgs[k];",
           "            if (keccak256(bytes(x.name)) != h) continue;",
           f"            if (!t{j}s(data, x.from) || !t{j}r(data, x.to)) continue;"]
    if has_args:
        out.append(f"            if (x.args.length != {len(args)}) continue;")
        out.append("            bool same = true;")
        for a_i, a in enumerate(args):
            out.append(f"            if (same && !eqRaw(cev(data, croot({a}), {a}, n), x.args[{a_i}])) same = false;")
        out.append("            if (!same) continue;")
    else:
        out.append("            n;")
    out.append("            return true;")
    out.append("        }")
    out.append("        return false;")
    out.append("    }\n")
    out.append(_pattern(md, sender, f"t{j}s"))
    out.append(_pattern(md, receiver, f"t{j}r"))
    return "\n".join(out)


# The terms of one library CadlNormsTerms<k> (at most about 550 B of
# runtime code a term and 2 kB for the helpers, measured as above).
TERMS_PER_LIBRARY = 30


def compiled_terms(md: dict) -> tuple[str, int]:
    """`ctroot(j)` (1 + the library of the term j, 0 when it is not
    compiled), the libraries CadlNormsTerms<k> and `tocc` (the call of
    the library): CadlNormsActs.occurs for the event and message terms."""
    ok = [j for j, t in enumerate(md["terms"]) if _term_ok(md, t)] if TERMS_PER_LIBRARY > 0 else []
    groups = [ok[k:k + TERMS_PER_LIBRARY] for k in range(0, len(ok), max(1, TERMS_PER_LIBRARY))]
    lib_of = {j: k for k, g in enumerate(groups) for j in g}
    out = ["// Compiled terms: the event and message terms that CadlNormsActs.occurs matches.",
           _croot(lib_of, "ctroot")]
    for k, g in enumerate(groups):
        out.append(f"library CadlNormsTerms{k} {{")
        out.append("    function occurs(EvalData storage data, uint256 id, uint256 n, Msg[] calldata msgs,"
                   " Ev[] memory created) public view returns (bool) {")
        out.append(_dispatch(g).replace("return n", "return t").replace("(data, p)", "(data, n, msgs, created)")
                   .rstrip("\n"))
        out.append("    }\n")
        out.append(_TERM_HELPERS)
        for j in g:
            out.append(_term_fn(md, j))
        out.append("}\n")
    out.append("/// CadlNormsActs.occurs of the compiled term j (ctroot(j) == k + 1).")
    out.append("function tocc(EvalData storage data, uint256 k, uint256 j, uint256 n, Msg[] calldata msgs,"
               " Ev[] memory created) view returns (bool) {")
    for k in range(len(groups)):
        out.append(f"    if (k == {k + 1}) return CadlNormsTerms{k}.occurs(data, j, n, msgs, created);")
    out.append("    revert();")
    out.append("}")
    return "\n".join(out) + "\n", len(groups)
