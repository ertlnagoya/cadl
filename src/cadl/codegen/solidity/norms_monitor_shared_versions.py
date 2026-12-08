"""The Solidity norms monitor with a shared model, for a contract that
follows the versions of a run (cadl 0.3.55; Appendix K, K.11; F.6).

See docs/design/solidity-shared-model.md, "Versions". The model holds the
definitions of the contract in every version, one version after the
other, as the constructor of the per-instance monitor with versions
(`generate_norms_monitor_sol_versions`, norms_monitor_versions.sol) fills
them; the versions (names, transitional rules, bounds, in_states) are kind
17 and, per definition of a norm, the slot of its temporal content, its
on_amendment and the numbers of its id, transform target and reparation
are kind 18 (VDef). An instance keeps its own list of norms: norm i follows
definition `dbase + i` (the first definition of the version it started
with or was last amended to), or the definition in `dpx[i]` when bit 11 of
its bits is set; its temporal content keeps its candidates in the slot of
the definition, which the definitions of a norm with the same content
share across versions. The amendments are those of the per-instance
monitor (CadlNormsVersions); NormChanged, ItemChanged, the verdicts and the
commitments are the same. Versions with regimes: see _RV_STATE.
"""

from __future__ import annotations

import re

from ...ast_nodes import ContractDef, SoSDefinition
from .norms_monitor_shared import (
    _one, blob, chunks, data_contract, fixed_bases, model_of, records, regime_edits, shared_base,
)
from .norms_monitor_compiled import compiled, compiled_terms


# The model of the versions, the definition and slot of a norm of the
# instance, and the amendments (free functions and CadlNormsVersions).
_VLIB = r"""
// --- the versions of a run in the shared model (cadl 0.3.55; K.11, F.6;
// docs/design/solidity-shared-model.md, "Versions")

/// A definition of a norm across versions: the slot of its temporal content
/// (that of the same norm with the same content in an earlier version, or
/// its own), on_amendment (0 carry_over, 1 discharge, 2 transform), and the
/// numbers of its id, of the norm a transform activates and of its
/// reparation (0: none); the numbers are only compared with each other.
struct VDef { uint256 slot; uint8 onAm; uint256 idn; uint256 tfn; uint256 repn; }

/// The versions in the order of the sequence by previous:, the transitional
/// rule of the contract in each (0 keep, 1 switch, 2 switch with in_states),
/// the first definition of a norm, of an assume: item, of a guarantee: item
/// and of a counts-as rule of each (and the end), and the in_states of each.
struct MVersions {
    string[] names; uint256[] rules; uint256[] vnlo; uint256[] valo; uint256[] vglo; uint256[] vrlo;
    string[][] states;
}

function mvdef(EvalData storage data, uint256 i) view returns (VDef memory) {
    return abi.decode(mread(data, MB_VDEF + 160 * i, 160), (VDef));
}

function mversions(EvalData storage data) view returns (MVersions memory) {
    return abi.decode(mrec(data, 17, 0), (MVersions));
}

/// Item i of kind k (5 assume, 6 guarantee).
function mitem(EvalData storage data, uint256 k, uint256 i) view returns (Item memory) {
    return abi.decode(mrec(data, k, i), (Item));
}

/// The definition that norm i of the instance follows.
function ndef(Monitor storage m, uint256 i) view returns (uint256) {
    return nget(m, i) >> 11 & 1 == 1 ? m.dpx[i] : m.dbase + i;
}

/// The slot of the temporal content of norm i of the instance.
function nslot(Monitor storage m, uint256 i) view returns (uint256) {
    return mvdef(m.data, ndef(m, i)).slot;
}

/// The norm of the instance whose id has the number x (x > 0), or -1.
function vfind(Monitor storage m, uint256 x) view returns (int256) {
    if (x == 0) return -1;
    for (uint256 i = 0; i < m.recs.length; i++) if (mvdef(m.data, ndef(m, i)).idn == x) return int256(i);
    return -1;
}

// The marks of the instance before an observation (norms by the number of
// their id, items by identity).
struct VMarks { uint256[] ids; uint256[] defs; uint8[] ns; uint8[] nv; uint256[] au; uint8[] am; uint256[] gu; uint8[] gm; }

library CadlNormsVersions {
    event NormChanged(uint256 index, string id, uint8 state, uint8 verdict, uint8 previousState, uint8 previousVerdict, int256 t);
    event ItemChanged(bool guarantee, uint256 index, uint8 mark, uint8 previous, int256 t);

    uint256 internal constant R_SWITCH = 1;
    uint256 internal constant R_IN_STATES = 2;
    uint8 internal constant A_DISCHARGE = 1;
    uint8 internal constant A_TRANSFORM = 2;

    /// Before the observation is recorded: the version the instance starts
    /// with (the first observation), or the versions it is amended to at
    /// this observation, from the lifecycle state before it.
    function plan(Monitor storage m) public {
        if (m.observations == 0) {
            start(m, mversions(m.data), m.vin);
            return;
        }
        track(m, m.vin, keccak256(bytes(m.lc)));
    }

    /// Version k is in force at an observation of a started instance whose
    /// lifecycle state (as the instance sees it) has the hash h: the
    /// versions it is amended to are added to vpath (norms_eval.VersionTracker).
    function track(Monitor storage m, uint256 k, bytes32 h) public {
        MVersions memory vs = mversions(m.data);
        if (m.vpendSet && inStates(vs, m.vpend, h)) {
            m.vpath.push(m.vpend);
            m.vfol = m.vpend;
            m.vpendSet = false;
        }
        for (uint256 v = m.vcur + 1; v <= k; v++) {
            m.vpendSet = false;           // a waiting switch is dropped
            uint256 rule = vs.rules[v];
            if (rule == R_SWITCH || (rule == R_IN_STATES && inStates(vs, v, h))) {
                m.vpath.push(v);
                m.vfol = uint64(v);
            } else if (rule == R_IN_STATES) {
                m.vpend = uint64(v);
                m.vpendSet = true;
            }
        }
        m.vcur = uint64(k);
    }

    function inStates(MVersions memory vs, uint256 v, bytes32 h) internal pure returns (bool) {
        for (uint256 i = 0; i < vs.states[v].length; i++) if (keccak256(bytes(vs.states[v][i])) == h) return true;
        return false;
    }

    /// The instance of version k: its norms (every bit zero), items and rules.
    function start(Monitor storage m, MVersions memory vs, uint256 k) internal {
        m.vcur = uint64(k);
        m.vfol = uint64(k);
        m.dbase = uint64(vs.vnlo[k]);
        NormRec[] storage rs = m.recs;
        uint256 c = vs.vnlo[k + 1] - vs.vnlo[k];
        assembly { sstore(rs.slot, c) }
        for (uint256 q = vs.valo[k]; q < vs.valo[k + 1]; q++) {
            m.assumeRecs.push(ItemRec(0, false, V_PENDING, false, 0, uint64(q), m.uid++));
        }
        for (uint256 q = vs.vglo[k]; q < vs.vglo[k + 1]; q++) {
            m.guaranteeRecs.push(ItemRec(0, false, V_PENDING, false, 0, uint64(q), m.uid++));
        }
        m.rlo = uint64(vs.vrlo[k]);
        m.rhi = uint64(vs.vrlo[k + 1]);
    }

    /// The index of version `name` (reverts for one that is not of the run).
    function index(Monitor storage m, string calldata name) public view returns (uint256 k) {
        string[] memory names = mversions(m.data).names;
        bytes32 h = keccak256(bytes(name));
        while (k < names.length && keccak256(bytes(names[k])) != h) k++;
        require(k < names.length, "'version' must name a version of the run");
    }

    function names(Monitor storage m) public view returns (string[] memory) {
        return mversions(m.data).names;
    }

    function marks(Monitor storage m) public view returns (VMarks memory b) {
        uint256 c = m.recs.length;
        b.ids = new uint256[](c);
        b.defs = new uint256[](c);
        b.ns = new uint8[](c);
        b.nv = new uint8[](c);
        for (uint256 i = 0; i < c; i++) {
            b.defs[i] = ndef(m, i);
            b.ids[i] = mvdef(m.data, b.defs[i]).idn;
            b.ns[i] = uint8(nget(m, i) & 7);
            b.nv[i] = uint8(nget(m, i) >> 3 & 3);
        }
        (b.au, b.am) = itemMarks(m.assumeRecs, false);
        (b.gu, b.gm) = itemMarks(m.guaranteeRecs, true);
    }

    function itemMark(ItemRec storage r, bool guarantee) internal view returns (uint8) {
        if (guarantee) return r.verdict;
        return r.value == 1 ? 1 : r.value == 2 ? 2 : 0;
    }

    function itemMarks(ItemRec[] storage rs, bool guarantee) internal view returns (uint256[] memory u, uint8[] memory k) {
        u = new uint256[](rs.length);
        k = new uint8[](rs.length);
        for (uint256 i = 0; i < rs.length; i++) { u[i] = rs[i].uid; k[i] = itemMark(rs[i], guarantee); }
    }

    /// The changes since `b`: a norm by its id (255: none, for a norm new in
    /// the version or removed by it), an item by its identity.
    function changes(Monitor storage m, VMarks memory b, int256 t) public {
        bool[] memory seen = new bool[](b.ids.length);
        for (uint256 i = 0; i < m.recs.length; i++) {
            uint256 d = ndef(m, i);
            uint256 h = mvdef(m.data, d).idn;
            uint8 ps = 255;
            uint8 pv = 255;
            for (uint256 k = 0; k < b.ids.length; k++) {
                if (b.ids[k] == h) { ps = b.ns[k]; pv = b.nv[k]; seen[k] = true; break; }
            }
            uint256 x = nget(m, i);
            if (uint8(x & 7) != ps || uint8(x >> 3 & 3) != pv) {
                emit NormChanged(i, mnormId(m.data, d), uint8(x & 7), uint8(x >> 3 & 3), ps, pv, t);
            }
        }
        for (uint256 k = 0; k < b.ids.length; k++) {
            if (!seen[k]) emit NormChanged(k, mnormId(m.data, b.defs[k]), 255, 255, b.ns[k], b.nv[k], t);
        }
        itemChanges(false, m.assumeRecs, b.au, b.am, t);
        itemChanges(true, m.guaranteeRecs, b.gu, b.gm, t);
    }

    function itemChanges(bool guarantee, ItemRec[] storage rs, uint256[] memory u, uint8[] memory mk, int256 t) internal {
        for (uint256 i = 0; i < rs.length; i++) {
            uint8 now_ = itemMark(rs[i], guarantee);
            uint8 prev = 0;
            for (uint256 k = 0; k < u.length; k++) if (u[k] == rs[i].uid) { prev = mk[k]; break; }
            if (now_ != prev) emit ItemChanged(guarantee, i + 1, now_, prev, t);
        }
    }

    /// The norms violated by the amendments of this observation (F.6), then
    /// those of step 4.
    function first(Monitor storage m, uint256[] memory later) public returns (uint256[] memory out) {
        uint256 c = m.amendViolated.length;
        out = new uint256[](c + later.length);
        for (uint256 i = 0; i < c; i++) out[i] = uint256(vfind(m, m.amendViolated[i]));
        for (uint256 i = 0; i < later.length; i++) out[c + i] = later[i];
        delete m.amendViolated;
    }

    /// The amendments of observation n (F.6, before step 1), to the
    /// versions that plan() found, in order.
    function amendPath(Monitor storage m, uint256 n, int256 t) public {
        MVersions memory vs = mversions(m.data);
        for (uint256 i = 0; i < m.vpath.length; i++) amend(m, vs, m.vpath[i], n, t);
        delete m.vpath;
    }

    // the new lists of an amendment
    struct Lists {
        uint256 lb; uint256 cb; uint256[] ids;           // the definitions of the new version, their ids
        uint256[] nb; NormRec[] nr; uint256[] nd; bool[] have;   // its norms, from the old instances
        uint256[] rb; NormRec[] rr; uint256[] rd; uint256 nret;  // the norms kept after them
        uint256[] tfd; int256[] tfe; uint256 ntf;        // the transforms: definition, elapsed time
    }

    /// The amendment of the instance to version b at observation n.
    function amend(Monitor storage m, MVersions memory vs, uint256 b, uint256 n, int256 t) internal {
        Lists memory x;
        x.lb = vs.vnlo[b];
        x.cb = vs.vnlo[b + 1] - x.lb;
        x.ids = new uint256[](x.cb);
        for (uint256 j = 0; j < x.cb; j++) x.ids[j] = mvdef(m.data, x.lb + j).idn;
        uint256 old = m.recs.length;
        x.nb = new uint256[](x.cb);
        x.nr = new NormRec[](x.cb);
        x.nd = new uint256[](x.cb);
        x.have = new bool[](x.cb);
        x.rb = new uint256[](old);
        x.rr = new NormRec[](old);
        x.rd = new uint256[](old);
        x.tfd = new uint256[](old);
        x.tfe = new int256[](old);
        for (uint256 o = 0; o < old; o++) instance(m, x, o, n, t);
        m.dbase = uint64(x.lb);
        NormRec[] storage rs = m.recs;
        uint256 len = x.cb + x.nret;
        assembly { sstore(rs.slot, len) }
        for (uint256 j = 0; j < x.cb; j++) {
            if (x.have[j]) put(m, j, x.nb[j], x.nr[j], x.nd[j]);
            else put(m, j, 0, NormRec(0, 0, 0, 0, 0), x.lb + j);      // new in the version
        }
        for (uint256 k = 0; k < x.nret; k++) put(m, x.cb + k, x.rb[k], x.rr[k], x.rd[k]);
        // the transforms, then the new norms without trigger
        for (uint256 k = 0; k < x.ntf; k++) {
            uint256 tf = mvdef(m.data, x.tfd[k]).tfn;
            uint256 w = 0;
            while (w < x.cb && x.ids[w] != tf) w++;
            if (tf == 0 || w == x.cb || nget(m, w) & 7 != INACTIVE) continue;
            uint8 kind = mhead(m.data, ndef(m, w)).kind;
            if ((kind == OBLIGATION || kind == PROHIBITION) && x.tfe[k] != 0) {
                m.recs[w].before = int96(x.tfe[k]);
                m.sw[w >> 4] |= uint256(1 << 8) << ((w & 15) << 4);
            }
            setSt(m, w, ACTIVE, n, t);
        }
        for (uint256 j = 0; j < x.cb; j++) {
            if (x.have[j]) continue;
            NormHead memory d = mhead(m.data, x.lb + j);
            if (nget(m, j) & 7 == INACTIVE && d.trigger < 0 && !d.target) setSt(m, j, ACTIVE, n, t);
        }
        amendItems(m, false, vs.valo[b], vs.valo[b + 1], n);
        amendItems(m, true, vs.vglo[b], vs.vglo[b + 1], n);
        m.rlo = uint64(vs.vrlo[b]);
        m.rhi = uint64(vs.vrlo[b + 1]);
    }

    /// Norm j of the instance: its bits, record and definition (bit 11 and
    /// dpx when it is not dbase + j).
    function put(Monitor storage m, uint256 j, uint256 bits, NormRec memory r, uint256 def) internal {
        bits &= ~uint256(1 << 11);
        if (def != m.dbase + j) {
            bits |= 1 << 11;
            m.dpx[j] = def;
        }
        uint256 sh = (j & 15) << 4;
        m.sw[j >> 4] = m.sw[j >> 4] & ~(uint256(0xffff) << sh) | bits << sh;
        m.recs[j] = r;
    }

    /// Old norm instance o: kept, discharged, carried over or removed.
    function instance(Monitor storage m, Lists memory x, uint256 o, uint256 n, int256 t) internal {
        uint256 def = ndef(m, o);
        VDef memory od = mvdef(m.data, def);
        // the definition with this id in the new version, plus one
        uint256 q = 0;
        for (uint256 j = 0; j < x.cb; j++) if (x.ids[j] == od.idn) { q = x.lb + j + 1; break; }
        uint256 st = nget(m, o) & 7;
        bool fresh = false;
        if (st == INACTIVE) {
            if (q == 0) return;                        // removed
            fresh = true;                              // a new instance of the new definition
            def = q - 1;
        } else if (st < FULFILLED) {
            if (od.onAm == A_TRANSFORM) {
                x.tfd[x.ntf] = def;
                x.tfe[x.ntf++] = elapsed(m, o, t);
                setSt(m, o, DISCHARGED, n, t);
            } else if (od.onAm == A_DISCHARGE || q == 0 || mhead(m.data, q - 1).kind != mhead(m.data, def).kind) {
                setSt(m, o, DISCHARGED, n, t);
            } else {
                carry(m, o, def, q - 1, n, t);
                def = q - 1;
            }
        }
        uint256 bits = fresh ? 0 : nget(m, o);
        NormRec memory r;
        if (!fresh) r = m.recs[o];
        if (q != 0) {
            x.nb[q - 1 - x.lb] = bits;
            x.nr[q - 1 - x.lb] = r;
            x.nd[q - 1 - x.lb] = def;
            x.have[q - 1 - x.lb] = true;
        } else {
            x.rb[x.nret] = bits;
            x.rr[x.nret] = r;
            x.rd[x.nret++] = def;
        }
    }

    /// Norm instance o, in force, continued under definition nd: its state
    /// and elapsed time are kept; its candidates when the content is the
    /// same (the same slot). A window that the new deadline has closed
    /// without a pending candidate decides it now.
    function carry(Monitor storage m, uint256 o, uint256 od, uint256 nd, uint256 n, int256 t) internal {
        uint256 s = mvdef(m.data, nd).slot;
        uint256 so = mvdef(m.data, od).slot;
        bool same = so == s;
        if (!same) {
            CadlNormsWindows.clear(m.windows[so]);
            CadlNormsMulti.clear(m.multis[so]);
            if (m.hasGeneral) CadlNormsMulti.gclear(m.generals[so]);
        }
        NormHead memory d = mhead(m.data, nd);
        if ((d.kind != OBLIGATION && d.kind != PROHIBITION) || !d.hasDeadline
            || elapsed(m, o, t) <= d.deadline) return;
        if (same && (CadlNormsWindows.pending(m.windows[s]) || m.multis[s].pend
                     || (m.hasGeneral && m.generals[s].pend))) return;
        if (d.kind == OBLIGATION) {
            setSt(m, o, VIOLATED, n, t);
            m.amendViolated.push(mvdef(m.data, nd).idn);
        } else {
            setSt(m, o, FULFILLED, n, t);
        }
    }

    /// The items of version b (norms_eval._Engine._amend_items): an item
    /// continues an open one with the same text, the others start at n; an
    /// old item left over is closed when it is not decided, and kept at the end.
    // the items of an amendment: the old ones, the hashes of their texts and
    // whether each is broken, and the hashes of the texts of the new ones
    struct Olds { ItemRec[] o; bytes32[] oh; bool[] broken; bytes32[] nh; uint256 lo; uint256 n; }

    function amendItems(Monitor storage m, bool guarantee, uint256 lo, uint256 hi, uint256 n) internal {
        ItemRec[] storage recs = guarantee ? m.guaranteeRecs : m.assumeRecs;
        Olds memory x = olds(m, recs, guarantee ? 6 : 5, lo, hi);
        x.n = n;
        (ItemRec[] memory out, uint64 uid) = merge(x, m.uid);
        m.uid = uid;
        while (recs.length > out.length) recs.pop();
        while (recs.length < out.length) recs.push();
        for (uint256 i = 0; i < out.length; i++) recs[i] = out[i];
    }

    function olds(Monitor storage m, ItemRec[] storage recs, uint256 kind, uint256 lo, uint256 hi)
            internal view returns (Olds memory x) {
        x.o = new ItemRec[](recs.length);
        x.oh = new bytes32[](recs.length);
        x.broken = new bool[](recs.length);
        for (uint256 i = 0; i < recs.length; i++) {
            x.o[i] = recs[i];
            Item memory it = mitem(m.data, kind, x.o[i].def);
            x.oh[i] = keccak256(bytes(it.text));
            x.broken[i] = it.broken;
        }
        x.nh = new bytes32[](hi - lo);
        for (uint256 q = lo; q < hi; q++) x.nh[q - lo] = keccak256(bytes(mitem(m.data, kind, q).text));
        x.lo = lo;
    }

    /// The items of the new version: each continues the first open old item
    /// with its text, or starts at n (identities from uid); then the old
    /// items left over, closed when they are not decided.
    function merge(Olds memory x, uint64 uid) internal pure returns (ItemRec[] memory out, uint64) {
        ItemRec[] memory o = x.o;
        bool[] memory taken = new bool[](o.length);
        out = new ItemRec[](x.nh.length + o.length);
        uint256 c = 0;
        for (uint256 q = 0; q < x.nh.length; q++) {
            uint256 f = open(o, x.oh, taken, x.nh[q]);
            out[c++] = f < o.length ? o[f] : ItemRec(0, false, V_PENDING, false, uint64(x.n), uint64(x.lo + q), uid++);
        }
        for (uint256 i = 0; i < o.length; i++) {
            if (taken[i]) continue;
            if (!o[i].closed && !x.broken[i] && (o[i].value == 0 || o[i].value == 3)) {
                o[i].closed = true;
                o[i].value = 0;
            }
            out[c++] = o[i];
        }
        assembly { mstore(out, c) }
        return (out, uid);
    }

    /// The first open old item with text h that is not taken (taking it), or o.length.
    function open(ItemRec[] memory o, bytes32[] memory oh, bool[] memory taken, bytes32 h)
            internal pure returns (uint256) {
        for (uint256 i = 0; i < o.length; i++) {
            if (!taken[i] && !o[i].closed && oh[i] == h) { taken[i] = true; return i; }
        }
        return o.length;
    }
}
"""

# The items of the instance, each with its definition (def), the
# observation it starts at (start) and whether an amendment closed it.
_VITEMS = """    /// assume: before guarantee: (an assumption that fails excuses a
    /// guarantee that fails at the same observation). Returns whether an
    /// assumption has failed, now or before.
    function step(Monitor storage m, uint256 n, bool failed) public returns (bool) {
        for (uint256 i = 0; i < m.assumeRecs.length; i++) {
            ItemRec storage r = m.assumeRecs[i];
            if (itemStep(mitem(m.data, 5, r.def), r, m.data, n) == 2) failed = true;
        }
        for (uint256 i = 0; i < m.guaranteeRecs.length; i++) {
            ItemRec storage r = m.guaranteeRecs[i];
            if (itemStep(mitem(m.data, 6, r.def), r, m.data, n) == 2) r.verdict = failed ? 3 : 2;
        }
        return failed;
    }

    /// 2 when the item has just been found false
    function itemStep(Item memory it, ItemRec storage r, EvalData storage data, uint256 n) internal returns (uint8) {
        if (it.broken || it.unsupported || r.closed || r.value != 0) return 0;
        if (it.temporal) {
            Val memory v = CadlNormsEval.evaluate(data, it.root, r.start, n);
            if (v.k == K_D) return 0;
            if (v.k != K_B && v.k != K_N) { r.value = 3; return 0; }
            r.value = v.n != 0 ? 1 : 2;
            return r.value;
        }
        Val memory w = CadlNormsEval.evaluate(data, it.root, n, n);
        if ((w.k == K_B || w.k == K_N) && w.n != 0) { r.seen = true; return 0; }
        if (w.k == K_B || w.k == K_N) { r.value = 2; return 2; }
        return 0;
    }

    function finish(Monitor storage m, bool endHere) public {
        for (uint256 i = 0; i < m.assumeRecs.length; i++) finishItem(mitem(m.data, 5, m.assumeRecs[i].def), m.assumeRecs[i], endHere);
        for (uint256 i = 0; i < m.guaranteeRecs.length; i++) finishItem(mitem(m.data, 6, m.guaranteeRecs[i].def), m.guaranteeRecs[i], endHere);
    }

    function finishItem(Item memory it, ItemRec storage r, bool endHere) internal {
        if (it.broken || it.unsupported || r.closed) return;
        if (r.value == 0 && !it.temporal && endHere && r.seen) r.value = 1;
        if (r.value == 1) r.verdict = 1;
    }

    /// The first observation that a temporal item not decided reads (its
    /// start), or n.
    function low(Monitor storage m, uint256 n) public view returns (uint256) {
        n = lowIn(m.data, 5, m.assumeRecs, n);
        return lowIn(m.data, 6, m.guaranteeRecs, n);
    }

    function lowIn(EvalData storage data, uint256 k, ItemRec[] storage rs, uint256 n) internal view returns (uint256) {
        for (uint256 i = 0; i < rs.length; i++) {
            if (rs[i].closed || rs[i].value != 0 || rs[i].start >= n) continue;
            Item memory it = mitem(data, k, rs[i].def);
            if (it.temporal && !it.broken && !it.unsupported) n = rs[i].start;
        }
        return n;
    }
}
"""

MVREGIMES = """/// The regimes of the versions: the initial regime of each ("" for a version
/// without regimes:), its regimes and whether each has the contract out of force.
struct MVRegimes { string[] initials; string[][] names; bool[][] outs; }

function mvregimes(EvalData storage data) view returns (MVRegimes memory) {
    return abi.decode(mrec(data, 16, 0), (MVRegimes));
}

"""

# The interface of the versions (as norms_monitor_versions.sol).
_VCONTRACT = r"""    // =========================================================================
    // Versions of a run (K.11; F.6), as in norms_monitor_versions.sol; the
    // versions are in the model (kinds 17 and 18)
    // =========================================================================

    /// Only this address may call setVersion.
    address public orchestrator;

    modifier onlyOrchestrator() {
        require(msg.sender == orchestrator, "only the orchestrator");
        _;
        _commit();
    }

    /// The version in force from the next observation on (K.11). Reverts for
    /// a name that is not a version of the run, and, until the instance has
    /// ended, for a version before the one in force at the last observation.
    function setVersion(string calldata name) external onlyOrchestrator {
        uint256 k = CadlNormsVersions.index(m, name);
        require(m.ended || m.observations == 0 || k >= m.vcur,
                "the version comes before the version in force (Appendix K, K.11)");
        m.vin = uint64(k);
    }

    /// The versions of the run, in the order of the sequence by previous:.
    function versions() external view returns (string[] memory) { return CadlNormsVersions.names(m); }

    /// The version in force, and the version whose contract the instance
    /// follows (the one in force before the first observation).
    function version() external view returns (string memory inForce, string memory follows) {
        string[] memory names = CadlNormsVersions.names(m);
        inForce = names[m.vin];
        follows = names[m.observations == 0 ? m.vin : m.vfol];
    }

"""


# Versions with regimes (K.11, "Versions and regimes"), as
# norms_monitor_regimes_versions.sol: the regimes of every version are in the
# model (kind 16: the initial regime of each version, its regimes and whether
# each has the contract out of force); the state of the regimes is in the
# Monitor (so that CadlNormsVersions reads it), and the regime, the clock and
# the settlement out of force are in CadlNormsVersions.
_RV_STATE = """    // --- versions with regimes (see CadlNormsVersions.enter)
    string regime;                     // the current regime ("" for a run in no regime)
    bool regimeSet;                    // setRegime was called
    bool stepped;                      // an observation of the instance has been made
    bool isOut;                        // the contract is not in force since outSince
    bool held;                         // the last observation was left out
    bool hasTraceT;
    bool rout;                         // the contract is out of force in rkey
    int96 offset;                      // time not in force, before outSince
    int96 outSince;
    int96 traceT;
    uint64 vk;                         // the version in force at the last observation
    uint256 usedVersions;              // the versions in force at some observation, a bit each
    bytes32 frozen;                    // the lifecycle state the instance saw last
    bytes32 rkey;                      // keccak256(version, regime hash) of the last observation
    bytes32[] seenRegimes;             // the regimes current at some observation
"""

_RV_LIB = """
    // --- versions with regimes (K.11, "Versions and regimes"; A.7.1)

    function regimeOf(MVRegimes memory rg, uint256 v, bytes32 h) internal pure returns (bool) {
        if (bytes(rg.initials[v]).length == 0 && h == keccak256("")) return true;
        for (uint256 j = 0; j < rg.names[v].length; j++) if (keccak256(bytes(rg.names[v][j])) == h) return true;
        return false;
    }

    function outOf(MVRegimes memory rg, uint256 v, bytes32 h) internal pure returns (bool) {
        for (uint256 j = 0; j < rg.names[v].length; j++) {
            if (keccak256(bytes(rg.names[v][j])) == h) return rg.outs[v][j];
        }
        return false;
    }

    /// The regime that is current from the next observation on (A.7.1).
    function setRegime(Monitor storage m, string calldata r) public {
        MVRegimes memory rg = mvregimes(m.data);
        bytes32 h = keccak256(bytes(r));
        bool found = false;
        for (uint256 v = 0; v < rg.names.length && !found; v++) {
            for (uint256 j = 0; j < rg.names[v].length; j++) if (keccak256(bytes(rg.names[v][j])) == h) found = true;
        }
        require(found, "'regime' must name a regime of a version of the run");
        m.regime = r;
        m.regimeSet = true;
    }

    /// The regime and the version of an observation at time t: whether the
    /// contract is in force, and the clock of the contract.
    function enter(Monitor storage m, int256 t) public returns (bool inF, int256 c) {
        uint256 k = m.vin;
        MVRegimes memory rg;
        bool read = false;
        if (!m.stepped) {
            m.stepped = true;
            rg = mvregimes(m.data);
            read = true;
            if (!m.regimeSet) m.regime = rg.initials[k];
        }
        m.vk = uint64(k);
        bytes32 rh = keccak256(bytes(m.regime));
        bytes32 key = keccak256(abi.encode(k, rh));
        if (key != m.rkey) {
            if (!read) rg = mvregimes(m.data);
            checkRun(m, rg, k, rh);
            m.rkey = key;
            m.rout = outOf(rg, k, rh);
        }
        inF = !m.rout;
        if (inF) {
            if (m.isOut) { m.offset += int96(t - m.outSince); m.isOut = false; }
            c = t - m.offset;
        } else {
            if (!m.isOut) { m.outSince = int96(t); m.isOut = true; }
            c = m.outSince - m.offset;
        }
        m.shift = t - c;
    }

    /// A regime current at some observation is a regime of every version in
    /// force at some observation (K.11).
    function checkRun(Monitor storage m, MVRegimes memory rg, uint256 k, bytes32 rh) internal {
        bool fresh = true;
        for (uint256 j = 0; j < m.seenRegimes.length; j++) if (m.seenRegimes[j] == rh) fresh = false;
        if (fresh) m.seenRegimes.push(rh);
        if (m.usedVersions >> k & 1 == 0) { m.usedVersions |= 1 << k; fresh = true; }
        if (!fresh) return;
        for (uint256 v = 0; v < rg.names.length; v++) {
            if (m.usedVersions >> v & 1 == 0) continue;
            for (uint256 j = 0; j < m.seenRegimes.length; j++) {
                require(regimeOf(rg, v, m.seenRegimes[j]),
                        "a regime of a run with versions must be a regime of every version that the run uses (Appendix K, K.11)");
            }
        }
    }

    /// The settlement (F.5, item 6) at an observation at which the
    /// contract is not in force: the amendments that waited for it first,
    /// then nothing else of the observation applies.
    function settleOut(Monitor storage m, int256 c) public {
        uint256 n = m.observations;
        if (n == 0) start(m, mversions(m.data), m.vin);
        VMarks memory before = marks(m);
        string memory st = n == 0 && bytes(m.lc).length == 0 ? mheader(m.data).lcInitial : m.lc;
        opush(m.data, n, c, c + m.shift, st);
        m.observations = uint64(n + 1);
        m.lastT = int96(c);
        m.hasLastT = true;
        if (n == 0) {
            for (uint256 i = 0; i < m.recs.length; i++) {
                NormHead memory d = mhead(m.data, ndef(m, i));
                if (d.trigger < 0 && !d.target) setSt(m, i, ACTIVE, n, c);
            }
        } else if (m.vpath.length > 0) {
            amendPath(m, n, c);
        }
        // the norms that the amendment violated: reported, without
        // reparation or transition (the instance ends here)
        if (m.amendViolated.length > 0) {
            uint256[] memory v = first(m, new uint256[](0));
            for (uint256 i = 0; i < v.length; i++) CadlNormsActs.onViolation(m, v[i], n, c, false);
        }
        CadlNormsActs.settle(m, n, c);
        m.ended = true;
        CadlNormsItems.finish(m, true);
        changes(m, before, c);
    }
"""

_RV_CONTRACT = r"""    // =========================================================================
    // Versions with regimes (K.11, "Versions and regimes"; A.7.1), as in
    // norms_monitor_regimes_versions.sol; the versions and their regimes are
    // in the model (kinds 16, 17 and 18)
    // =========================================================================

    /// Only this address may call setRegime and setVersion.
    address public orchestrator;

    modifier onlyOrchestrator() {
        require(msg.sender == orchestrator, "only the orchestrator");
        _;
        _commit();
    }

    /// The current regime ("" for a run in no regime, and before the first
    /// observation until setRegime).
    function regime() external view returns (string memory) { return m.regime; }

    /// The regime that is current from the next observation on (A.7.1).
    function setRegime(string calldata r) external onlyOrchestrator {
        CadlNormsVersions.setRegime(m, r);
    }

    /// The version in force from the next observation on (K.11). Reverts for
    /// a name that is not a version of the run, and, until the instance has
    /// ended, for a version before the one in force at the last observation.
    function setVersion(string calldata name) external onlyOrchestrator {
        uint256 k = CadlNormsVersions.index(m, name);
        require(m.ended || !m.stepped || k >= m.vk,
                "the version comes before the version in force (Appendix K, K.11)");
        m.vin = uint64(k);
    }

    /// The versions of the run, in the order of the sequence by previous:.
    function versions() external view returns (string[] memory) { return CadlNormsVersions.names(m); }

    /// The version in force, and the version whose contract the instance
    /// follows (the one in force before the first observation).
    function version() external view returns (string memory inForce, string memory follows) {
        string[] memory names = CadlNormsVersions.names(m);
        inForce = names[m.vin];
        follows = names[m.observations == 0 ? m.vin : m.vfol];
    }

    /// Whether the contract is in force at the last observation.
    function inForce() public view returns (bool) {
        return !m.isOut;
    }

    /// The time of the last observation (seconds * SCALE); lastT() is the
    /// clock of the contract at the last observation in force.
    function lastTraceT() external view returns (int256) { return m.traceT; }

    function observe(int256 t, ValIn[] calldata values, Msg[] calldata msgs,
                     bool hasState, string calldata state, bool end) external onlyReporter {
        require(t >= -MAX_T && t <= MAX_T, "'t' must be a finite number of at most 2**53 in absolute value");
        require(!m.hasTraceT || t >= m.traceT, "time is before the previous observation");
        m.traceT = int96(t);
        m.hasTraceT = true;
        if (m.ended) {
            CadlNormsValues.checkObservation(values, msgs);
            m.ignored += 1;
            return;
        }
        (bool inF, int256 c) = CadlNormsVersions.enter(m, t);
        // a started instance follows the versions also while not in force
        if (m.observations > 0 && (m.vin != m.vcur || m.vpendSet)) {
            CadlNormsVersions.track(m, m.vin, inF ? keccak256(bytes(m.lc)) : m.frozen);
        }
        if (inF) {
            m.held = false;
            observeCore(c, values, msgs, hasState, state, end);
            m.frozen = keccak256(bytes(m.lc));
            return;
        }
        // not in force: the values wait for the next observation in force
        CadlNormsValues.checkObservation(values, msgs);
        m.held = !CadlNormsItems.hold(m, values, hasState, state, end);
        if (!m.held) CadlNormsVersions.settleOut(m, c);
    }

    /// The end of the instance at its last observation; when the contract
    /// was not in force there, on the stopped clock.
    function finish() external onlyReporter {
        if (m.held && !m.ended) {
            m.held = false;
            int256 c = m.outSince - m.offset;
            m.shift = m.traceT - c;
            CadlNormsVersions.settleOut(m, c);
            return;
        }
        finishCore();
    }

    /// As in the base; none while the contract is not in force.
    function nextDeadline() external view returns (bool has, int256 due) {
        if (m.isOut) return (false, 0);
        (has, due) = nextDeadlineCore();
        if (has) due += m.offset;
    }

"""


def shared_versions(t: str, regimes: bool = False) -> str:
    """The shared base `t` (shared_base) with the versions of a run; with
    `regimes`, versions with regimes (see _RV_CONTRACT)."""
    if regimes:
        t = regime_edits(t)
    t = _one(t, "struct ItemRec { uint8 value; bool seen; uint8 verdict; }",
             "struct ItemRec { uint8 value; bool seen; uint8 verdict; bool closed; uint64 start; uint64 def; uint64 uid; }")
    t = _one(t, "    mapping(uint256 => uint256) sw;\n    mapping(uint256 => bool) loaded;\n}\n",
             "    mapping(uint256 => uint256) sw;\n    mapping(uint256 => bool) loaded;\n"
             "    // --- the versions of the run (see CadlNormsVersions)\n"
             "    mapping(uint256 => uint256) dpx;   // the definition of norm i, when bit 11 of its bits is set\n"
             "    uint64 vin;                        // the version in force (set by the orchestrator)\n"
             "    uint64 vcur;                       // the version in force at the last observation\n"
             "    uint64 vfol;                       // the version the instance follows\n"
             "    uint64 vpend;                      // a waiting switch (when vpendSet)\n"
             "    bool vpendSet;\n"
             "    uint64 dbase;                      // norm i follows definition dbase + i (see ndef)\n"
             "    uint64 rlo;                        // the counts-as rules of the version followed\n"
             "    uint64 rhi;\n"
             "    uint64 uid;                        // the items created so far\n"
             "    uint256[] vpath;                   // the versions of the amendments of an observation\n"
             "    uint256[] amendViolated;           // the norms violated by the amendments (id numbers)\n"
             + (_RV_STATE if regimes else "") + "}\n")
    # the items, by their definitions
    i = t.index("    /// assume: before guarantee:", t.index("library CadlNormsItems {"))
    j = t.index("\n}\n", i) + len("\n}\n")
    t = t[:i] + _VITEMS + t[j:]
    items = ("mitems(m.data, 5, m.assumeRecs.length), m.assumeRecs, "
             "mitems(m.data, 6, m.guaranteeRecs.length), m.guaranteeRecs")
    t = _one(t, f"CadlNormsItems.step({items}, m.data, n, was)", "CadlNormsItems.step(m, n, was)")
    t = _one(t, f"CadlNormsItems.finish({items}, endHere)", "CadlNormsItems.finish(m, endHere)")
    t = _one(t, f"        uint256 keep = n > 0 && CadlNormsItems.pending({items}) ? 0 : n;\n",
             "        uint256 keep = CadlNormsItems.low(m, n);\n")
    # the version, and the amendments of the observation
    t = _one(t, "        bool endHere = CadlNormsItems.record(",
             ("        if (m.observations == 0) CadlNormsVersions.plan(m);\n" if regimes else
              "        if (m.observations == 0 || m.vin != m.vcur || m.vpendSet) CadlNormsVersions.plan(m);\n")
             + "        bool endHere = CadlNormsItems.record(")
    t = _one(t, """    function runStep(uint256 n, int256 t, Msg[] calldata msgs, bool endHere) internal {
        (uint8[] memory ns, uint8[] memory nv, uint8[] memory am, uint8[] memory gm) = marks();
        step(n, t, msgs, endHere);
        emitChanges(ns, nv, am, gm, t);
""", """    function runStep(uint256 n, int256 t, Msg[] calldata msgs, bool endHere) internal {
        if (m.vpath.length > 0) {
            // the norms and items of the instance change: by id and identity
            VMarks memory before = CadlNormsVersions.marks(m);
            CadlNormsVersions.amendPath(m, n, t);
            step(n, t, msgs, endHere);
            CadlNormsVersions.changes(m, before, t);
        } else {
            (uint8[] memory ns, uint8[] memory nv, uint8[] memory am, uint8[] memory gm) = marks();
            step(n, t, msgs, endHere);
            emitChanges(ns, nv, am, gm, t);
        }
""")
    t = _one(t, "        uint256[] memory violated = judge(n, t, msgs, created);\n",
             "        uint256[] memory violated = judge(n, t, msgs, created);\n"
             "        if (m.amendViolated.length > 0) violated = CadlNormsVersions.first(m, violated);\n")
    # the counts-as rules of the version followed
    t = _one(t, "new Ev[](m.nRules * (msgs.length + 1));", "new Ev[]((m.rhi - m.rlo) * (msgs.length + 1));")
    t = _one(t, "for (uint256 i = 0; i < m.nRules; i++) {", "for (uint256 i = m.rlo; i < m.rhi; i++) {")
    # the reparation by its id, among the norms of the instance (F.5)
    t = _one(t, """        NormDef memory d = mnorm(m.data, i);
        bool repActivated = false;
        if (activate && d.reparation >= 0) {
            uint256 rp = uint256(d.reparation);""", """        bool repActivated = false;
        int256 rep = activate ? vfind(m, mvdef(m.data, ndef(m, i)).repn) : int256(-1);
        if (rep >= 0) {
            uint256 rp = uint256(rep);""")
    t = _one(t, """        if (repActivated) {
            uint256 rp = uint256(d.reparation);""", """        if (repActivated) {
            uint256 rp = uint256(rep);""")
    # the operators of a content are copied into its slot
    t = _one(t, "    function load(Monitor storage m, uint256 i) public {\n        m.loaded[i] = true;\n",
             "    function load(Monitor storage m, uint256 s) public {\n        m.loaded[s] = true;\n")
    t = _one(t, "abi.decode(mrec(m.data, 11, i), (uint256, uint256, MOpM[]));\n        Multi storage mu = m.multis[i];",
             "abi.decode(mrec(m.data, 11, s), (uint256, uint256, MOpM[]));\n        Multi storage mu = m.multis[s];")
    t = _one(t, "    function gload(Monitor storage m, uint256 i) public {\n        m.loaded[i] = true;\n",
             "    function gload(Monitor storage m, uint256 s) public {\n        m.loaded[s] = true;\n")
    t = _one(t, "abi.decode(mrec(m.data, 12, i), (uint256, GOpM[], uint256[]));\n        General storage g = m.generals[i];",
             "abi.decode(mrec(m.data, 12, s), (uint256, GOpM[], uint256[]));\n        General storage g = m.generals[s];")
    t = _one(t, """            if (d.tmode == 1) CadlNormsWindows.note(m.windows[i], m.data, mtemporal(m.data, i), n, t);
            else if (d.tmode == 2) { if (!m.loaded[i]) CadlNormsMulti.load(m, i); CadlNormsMulti.note(m.multis[i], m.data, n, t); }
            else { if (!m.loaded[i]) CadlNormsMulti.gload(m, i); CadlNormsMulti.gnote(m.generals[i], m.data, n); }""",
             """            uint256 s = nslot(m, i);
            if (d.tmode == 1) CadlNormsWindows.note(m.windows[s], m.data, mtemporal(m.data, s), n, t);
            else if (d.tmode == 2) { if (!m.loaded[s]) CadlNormsMulti.load(m, s); CadlNormsMulti.note(m.multis[s], m.data, n, t); }
            else { if (!m.loaded[s]) CadlNormsMulti.gload(m, s); CadlNormsMulti.gnote(m.generals[s], m.data, n); }""")
    t = _one(t, """        if (mhead(m.data, i).tmode == 1) (hit, empty) = CadlNormsWindows.judge(m.windows[i], m.data, mtemporal(m.data, i), n, t, open);
        else if (mhead(m.data, i).tmode == 2) (hit, empty) = CadlNormsMulti.judge(m.multis[i], m.data, n, t, open);
        else (hit, empty) = CadlNormsMulti.gjudge(m.generals[i], m.data, n, open);""",
             """        uint256 s = nslot(m, i);
        uint8 mode = mhead(m.data, i).tmode;
        if (mode == 1) (hit, empty) = CadlNormsWindows.judge(m.windows[s], m.data, mtemporal(m.data, s), n, t, open);
        else if (mode == 2) (hit, empty) = CadlNormsMulti.judge(m.multis[s], m.data, n, t, open);
        else (hit, empty) = CadlNormsMulti.gjudge(m.generals[s], m.data, n, open);""")
    t = _one(t, """        m.nNorms = h.nNorms;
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
""", """        m.data.hasLifecycle = h.hasLifecycle;
        m.hasGeneral = h.hasGeneral;
        orchestrator = orchestrator_ == address(0) ? msg.sender : orchestrator_;
        // the norms, items and rules of the instance: those of the version
        // in force at its first observation (CadlNormsVersions.plan)
""")
    t = _one(t, "    function initialize(address reporter_, address[] calldata model_) external {\n",
             "    function initialize(address reporter_, address orchestrator_, address[] calldata model_) external {\n")
    t = _one(t, "    /// A monitor whose reporter is reporter_ (the caller when zero).\n"
                "    function create(address reporter_) external returns (address monitor) {\n",
             "    /// A monitor whose reporter is reporter_ and whose orchestrator (setVersion)\n"
             "    /// is orchestrator_ (the caller when zero).\n"
             "    function create(address reporter_, address orchestrator_) external returns (address monitor) {\n")
    t = _one(t, "CadlNormsMonitorBase(monitor).initialize(r, model);",
             "CadlNormsMonitorBase(monitor).initialize(r, orchestrator_ == address(0) ? msg.sender : orchestrator_, model);")
    # the norms of the instance, by their definitions and the slots of their contents
    t = t.replace("m.nNorms", "m.recs.length")
    t, c = re.subn(r"\b(mhead|mnorm|mnormId)\(m\.data, (\w+)\)", r"\1(m.data, ndef(m, \2))", t)
    assert c >= 19, c
    t, c = re.subn(r"\bm\.(windows|multis|generals|loaded)\[(?!s\])(\w+)\]", r"m.\1[nslot(m, \2)]", t)
    assert c >= 7, c
    assert "mtemporal(m.data, i)" not in t
    # the instance: the version in force and the orchestrator
    t = _one(t, "    // =========================================================================\n"
                "    // The instance (cadl 0.3.55)",
             (_RV_CONTRACT if regimes else _VCONTRACT)
             + "    // =========================================================================\n"
                          "    // The instance (cadl 0.3.55)")
    lib = _VLIB
    if regimes:
        lib = _one(lib, "    uint8 internal constant A_TRANSFORM = 2;\n",
                   "    uint8 internal constant A_TRANSFORM = 2;\n" + _RV_LIB)
        # the times of the changes are times of the trace
        lib = _one(lib, "    function changes(Monitor storage m, VMarks memory b, int256 t) public {\n",
                   "    function changes(Monitor storage m, VMarks memory b, int256 t) public {\n"
                   "        t += m.shift;\n")
        lib = _one(lib, "function mversions(", MVREGIMES + "function mversions(")
    return _one(t, "library CadlNormsItems {\n", lib + "\nlibrary CadlNormsItems {\n")


def generate_shared_versions(sos: SoSDefinition, contract: ContractDef, versions: list,
                             name: str | None = None) -> str:
    """The Solidity text of the monitor of one contract that follows the
    versions of a run (`sos` and `versions`, as for
    generate_norms_monitor_sol_versions), with a shared model: the
    libraries, the implementation, the data contracts and
    CadlNormsMonitorFactory, whose create(reporter, orchestrator) creates
    the monitor of an instance."""
    from . import norms_monitor_sol as M
    from .norms_monitor_shared import refuse_periods, shared_runtime
    refuse_periods([c for v in [sos, *versions] for c in v.contracts if c.id == contract.id])
    sol_name = name or M.monitor_name(contract.id)
    text = M.generate_norms_monitor_sol_versions(sos, contract, versions, sol_name, check=False)
    regimes = " is CadlNormsMonitorRegimesVersions {" in text
    md = model_of(text)
    recs = records(md)
    data = blob(recs)
    parts = chunks(data)
    bases = fixed_bases(recs)
    base = shared_versions(shared_base(M._base(None)), regimes)
    ctext, nlibs = compiled(md)
    ttext, ntlibs = compiled_terms(md)
    names = [x.decode("utf-8") for x in md["versions"]["names"]]
    lines = [
        "// SPDX-License-Identifier: Apache-2.0",
        f"// Norms monitor of contract {contract.id} (Appendix F of the CADL specification,",
        "// norms 0.1) that follows the versions of a run (Appendix K, K.11): versions",
        f"// {', '.join(names)}; with a shared model. Generated by `cadl codegen -t solidity",
        "// --shared-model --version ...`. Do not edit.",
        f"// Compile with solc {M.SOLC_CHECKED[0]} to {M.SOLC_CHECKED[1]} and --optimize. Deploy once: the",
        "// libraries CadlNormsValues, "
        + "".join(f"CadlNormsCompiled{k}, " for k in range(nlibs))
        + "".join(f"CadlNormsTerms{k}, " for k in range(ntlibs))
        + "CadlNormsEval, CadlNormsWindows, CadlNormsMulti,",
        "// CadlNormsItems, CadlNormsActs and CadlNormsVersions (in this order, linked), the data",
        f"// contracts {', '.join(f'{sol_name}Data{k}' for k in range(len(parts)))}, the implementation {sol_name},",
        "// and CadlNormsMonitorFactory(implementation, [data contracts in order]). Then",
        "// factory.create(reporter, orchestrator) creates the monitor of each contract instance.",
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
