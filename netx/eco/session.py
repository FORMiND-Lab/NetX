"""ECO session: two netlists (implementation to patch + golden spec) and the
atomic operations that turn a functional difference into a minimal patch.

The single-target flow (one patch net, the common ECO base case):
  1. `diff_outputs()`  — which POs differ (localization signal).
  2. `rectify(net)`    — the target signal's required value (onset / offset /
     don't-care) as a function of the primary inputs, computed by forcing the
     net to 0 vs 1 and comparing the patched implementation to the golden.
  3. `synthesize(net)` — the smallest patch over existing implementation
     signals that realises that function on its care set (tiered: constant →
     wire/inverter → one 2-input gate → SOP over a candidate pool).
  4. `verify(patch)`   — splice the patch and CEC the result against golden.

Patch.cost counts added gates as a diagnostic. ICCAD2017 uses support weights;
ICCAD2021 uses a separate audit of the actual exported patch.
"""

from __future__ import annotations

import itertools
import os
import random
import subprocess
import tempfile
from dataclasses import dataclass, field

import numpy as np

from ..circuit.netlist import Gate, Netlist
from ..circuit.sim import simulate
from ..circuit.verilog import parse_verilog_file
from ..verify.cec import _abc_cec, _to_aig, netlist_to_verilog

_ALL1 = np.uint64(0xFFFFFFFFFFFFFFFF)


@dataclass
class Patch:
    """A synthesized patch for one target net, as a small gate DAG over
    existing implementation nets (referenced by name).  `ops` lists added
    gates in order; the last drives the target.  `cost` = len(ops)."""
    target: str
    kind: str                       # const|wire|gate|sop|unpatched
    expr: str                       # human-readable, over signal names
    ops: list = field(default_factory=list)   # [(gatekind, [in_names], out_name)]
    const: int | None = None
    feasible: bool = True
    support: tuple = ()             # base (existing) signals the patch reads
    resource_cost: int = 0          # ICCAD-2017 metric: weight sum of support

    @property
    def cost(self) -> int:          # added gate count (secondary metric)
        return len(self.ops)


class EcoSession:
    def __init__(self, impl_path: str, golden_path: str, seed: int = 0,
                 n_patterns: int = 4096, weight_path: str | None = None):
        self.impl = parse_verilog_file(impl_path, allow_undriven=True)
        self.golden = parse_verilog_file(golden_path)
        self.rng = random.Random(seed)
        # ICCAD-2017 resource cost = weight sum of the base (support) signals
        # a patch uses; each used signal counts once. Default weight 1.
        self.weights: dict[str, int] = {}
        if weight_path is None:
            cand = os.path.join(os.path.dirname(impl_path), "weight.txt")
            weight_path = cand if os.path.exists(cand) else None
        if weight_path:
            for line in open(weight_path):
                p = line.split()
                if len(p) == 2:
                    self.weights[p[0]] = int(p[1])
        self._check_boundary()
        self.pi_names = [w.name for w in self.impl.in_words]
        self.po_names = [w.name for w in self.impl.out_words]
        # shared PI stimulus (random + corner), packed once
        self.n_pat = n_patterns
        self.n_lanes = (self.n_pat + 63) // 64
        self._gen_stimulus()
        # ICCAD-2017 style: the patch points are the nets used but not driven
        # in the implementation (F); the flow synthesizes a function for each.
        self.targets = self._undriven_targets()
        self._golden_po = self._sim_po_bits(self.golden, {})
        self._name_net = {}          # impl: net id -> readable name
        for w in self.impl.in_words + self.impl.out_words:
            for i, b in enumerate(w.bits):
                self._name_net[b] = w.name if w.width == 1 else f"{w.name}[{i}]"
        for nid, nm in self.impl.net_names.items():
            self._name_net.setdefault(nid, nm)

    # ------------------------------------------------------------ boundary
    def _check_boundary(self):
        pi_i = {(w.name, w.width) for w in self.impl.in_words}
        pi_g = {(w.name, w.width) for w in self.golden.in_words}
        po_i = {(w.name, w.width) for w in self.impl.out_words}
        po_g = {(w.name, w.width) for w in self.golden.out_words}
        if pi_i != pi_g or po_i != po_g:
            raise ValueError("impl and golden must share PI/PO names+widths; "
                             f"PI diff {pi_i ^ pi_g}, PO diff {po_i ^ po_g}")

    # ---------------------------------------------------------- simulation
    def _gen_stimulus(self):
        # per-PI-bit 0/1 lists (extensible with CEGIS counterexamples).
        # Few enough PIs -> exhaustive stimulus = the EXACT care set, so the
        # synthesized patch is provably correct without CEGIS refinement.
        pi_bits = [(w.name, i) for w in self.impl.in_words
                   for i in range(w.width)]
        n_pi = len(pi_bits)
        self.exhaustive = n_pi <= 16
        self._pi_bits: dict[tuple, list[int]] = {}
        if self.exhaustive:
            self.n_pat = 1 << n_pi
            for j, key in enumerate(pi_bits):
                period = 1 << j
                self._pi_bits[key] = [((p // period) & 1) for p in range(self.n_pat)]
        else:
            for key in pi_bits:
                col = [self.rng.getrandbits(1) for _ in range(self.n_pat)]
                col[0] = 0
                if self.n_pat > 1:
                    col[1] = 1
                self._pi_bits[key] = col
        self._repack()

    def _repack(self):
        self.n_pat = len(next(iter(self._pi_bits.values())))
        self.n_lanes = (self.n_pat + 63) // 64
        stim = {}
        for w in self.impl.in_words:
            for i, b in enumerate(w.bits):
                arr = np.zeros(self.n_lanes, np.uint64)
                for p, bit in enumerate(self._pi_bits[(w.name, i)]):
                    if bit:
                        arr[p >> 6] |= np.uint64(1) << np.uint64(p & 63)
                stim[(w.name, i)] = arr
        self._stim_by_name = stim
        self._stim = {}                          # impl PI net -> packed
        for w in self.impl.in_words:
            for i, b in enumerate(w.bits):
                self._stim[b] = stim[(w.name, i)]

    def _add_patterns(self, pats: list[dict]):
        """Append counterexample PI patterns (dict PI-word-name -> int) and
        recompute the golden reference."""
        for pat in pats:
            for w in self.impl.in_words:
                v = pat.get(w.name, 0)
                for i in range(w.width):
                    self._pi_bits[(w.name, i)].append((v >> i) & 1)
        self._repack()
        self._golden_po = self._sim_po_bits(self.golden, {})

    def _pi_vals(self, nl: Netlist) -> dict[int, np.ndarray]:
        # map impl PI nets to the shared stimulus by NAME (golden reuses it)
        by_name = {}
        for w in self.impl.in_words:
            for i, b in enumerate(w.bits):
                by_name[(w.name, i)] = self._stim[b]
        out = {}
        for w in nl.in_words:
            for i, b in enumerate(w.bits):
                out[b] = by_name[(w.name, i)]
        return out

    def _sim(self, nl: Netlist, forced_named=None) -> dict[int, np.ndarray]:
        forced = {}
        if forced_named:
            for nm, arr in forced_named.items():
                forced[self._net_by_name(nl, nm)] = arr
        return self._sim_all(nl, forced)

    def _undriven_targets(self) -> list[str]:
        driven = {g.out for g in self.impl.gates} | set(self.impl.pis)
        for c in (self.impl.const0, self.impl.const1):
            if c is not None:
                driven.add(c)
        used = set(self.impl.pos)
        for g in self.impl.gates:
            used |= set(g.ins)
        return [self.impl.net_names.get(n, str(n)) for n in used - driven]

    def _sim_all(self, nl: Netlist, forced: dict) -> dict:
        """Evaluate EVERY gate (not just the PO cone) so dangling internal
        signals are still readable as patch-reuse candidates.  Undriven target
        nets baseline to 0 unless the caller forces them."""
        vals = dict(self._pi_vals(nl))
        z = np.zeros(self.n_lanes, np.uint64)
        if nl.const0 is not None:
            vals[nl.const0] = z
        if nl.const1 is not None:
            vals[nl.const1] = z ^ _ALL1
        if nl is self.impl:
            for t in self.targets:
                tid = self._net_by_name(nl, t)
                if tid not in forced:
                    vals[tid] = z
        vals.update(forced)
        for g in self._full_topo(nl):
            if g.out in forced:
                continue
            ins = [vals[i] for i in g.ins]
            k = g.kind
            if k == "not":
                v = ins[0] ^ _ALL1
            elif k == "buf":
                v = ins[0].copy()
            elif k in ("and", "nand"):
                v = ins[0]
                for x in ins[1:]:
                    v = v & x
                if k == "nand":
                    v = v ^ _ALL1
            elif k in ("or", "nor"):
                v = ins[0]
                for x in ins[1:]:
                    v = v | x
                if k == "nor":
                    v = v ^ _ALL1
            else:                              # xor/xnor
                v = ins[0]
                for x in ins[1:]:
                    v = v ^ x
                if k == "xnor":
                    v = v ^ _ALL1
            vals[g.out] = v
        return vals

    @staticmethod
    def _full_topo(nl: Netlist) -> list[Gate]:
        driver = {g.out: g for g in nl.gates}
        order, state = [], {}
        for root in list(driver):
            stack = [root]
            while stack:
                n = stack[-1]
                st = state.get(n, 0)
                if st == 2 or n not in driver:
                    stack.pop()
                    if st == 1:
                        state[n] = 2
                        order.append(driver[n])
                    continue
                if st == 0:
                    state[n] = 1
                    for i in driver[n].ins:
                        if state.get(i, 0) == 0 and i in driver:
                            stack.append(i)
                else:
                    stack.pop()
                    state[n] = 2
                    order.append(driver[n])
        return order

    def _po_bits(self, vals: dict[int, np.ndarray], nl: Netlist) -> np.ndarray:
        """Concatenate all PO bits into one (n_bits, n_lanes) array for
        exact per-pattern equality checks."""
        rows = []
        for w in nl.out_words:
            for b in w.bits:
                rows.append(vals[b])
        return np.stack(rows) if rows else np.zeros((0, self.n_lanes), np.uint64)

    def _sim_po_bits(self, nl: Netlist, forced_named) -> np.ndarray:
        return self._po_bits(self._sim(nl, forced_named), nl)

    def _net_by_name(self, nl: Netlist, name: str) -> int:
        for nid, nm in nl.net_names.items():
            if nm == name:
                return nid
        for w in nl.in_words + nl.out_words:
            for i, b in enumerate(w.bits):
                if name == (w.name if w.width == 1 else f"{w.name}[{i}]"):
                    return b
        raise KeyError(name)

    # -------------------------------------------------------- localization
    def diff_outputs(self) -> list[str]:
        """PO words whose bits differ between impl and golden on the stimulus."""
        gv = self._sim(self.golden)
        iv = self._sim(self.impl)
        diff = []
        for w in self.impl.out_words:
            gw = next(x for x in self.golden.out_words if x.name == w.name)
            if any(np.any(iv[bi] != gv[bg]) for bi, bg in zip(w.bits, gw.bits)):
                diff.append(w.name)
        return diff

    def candidate_nets(self, target: str) -> list[str]:
        """Impl nets usable as patch inputs: every net not in the target's
        transitive fanout (avoids combinational loops). When a weight file is
        given, it lists the usable base nodes; an unlisted net has infinite
        cost (ICCAD 2017 marks such nets W:INF) and is not a candidate."""
        tnet = self._net_by_name(self.impl, target)
        fanout = self._fanout(tnet)
        names = []
        seen = set()
        for w in self.impl.in_words:
            for i, b in enumerate(w.bits):
                nm = w.name if w.width == 1 else f"{w.name}[{i}]"
                names.append(nm); seen.add(b)
        for g in self.impl.gates:
            if g.out not in fanout and g.out not in seen and \
                    g.out in self._name_net:
                names.append(self._name_net[g.out]); seen.add(g.out)
        if self.weights:
            names = [n for n in names if n in self.weights]
        return names

    def _fanout(self, net: int) -> set[int]:
        users: dict[int, list[Gate]] = {}
        for g in self.impl.gates:
            for i in g.ins:
                users.setdefault(i, []).append(g)
        seen = {net}
        stack = [net]
        while stack:
            n = stack.pop()
            for g in users.get(n, []):
                if g.out not in seen:
                    seen.add(g.out)
                    stack.append(g.out)
        return seen

    # ------------------------------------------------------ rectification
    def rectify(self, target: str) -> dict:
        """Required value of `target` per pattern to make impl match golden.
        Returns onset/offset/dc bit-masks (packed) and their sizes; a target
        is single-patch-feasible iff no pattern is infeasible (both forcings
        wrong)."""
        z = np.zeros(self.n_lanes, np.uint64)
        po0 = self._sim_po_bits(self.impl, {target: z})
        po1 = self._sim_po_bits(self.impl, {target: z ^ _ALL1})
        g = self._golden_po
        # per-pattern (per-lane-bit) equality across all PO bits
        m0 = np.all(po0 == g, axis=0) if g.shape[0] else np.ones(self.n_lanes, bool)
        m1 = np.all(po1 == g, axis=0) if g.shape[0] else np.ones(self.n_lanes, bool)
        # note: m0/m1 are (n_lanes,) uint bit-vectors are lane-packed; compute
        # bitwise via popcount over the packed equality of every bit-row
        eq0 = self._all_bits_equal(po0, g)
        eq1 = self._all_bits_equal(po1, g)
        onset = eq1 & ~eq0        # target must be 1
        offset = eq0 & ~eq1       # target must be 0
        dc = eq0 & eq1
        infeasible = ~eq0 & ~eq1
        return {"target": target,
                "onset": onset, "offset": offset, "dc": dc,
                "n_on": self._popcount(onset), "n_off": self._popcount(offset),
                "n_dc": self._popcount(dc),
                "n_infeasible": self._popcount(infeasible),
                "feasible": self._popcount(infeasible) == 0}

    @staticmethod
    def _all_bits_equal(a: np.ndarray, b: np.ndarray) -> np.ndarray:
        """(n_bits,n_lanes) x2 -> (n_lanes,) packed: 1 where ALL bit-rows equal."""
        if a.shape[0] == 0:
            return np.full(a.shape[1] if a.ndim > 1 else 0, _ALL1, np.uint64)
        eq = _ALL1
        acc = np.full(a.shape[1], _ALL1, np.uint64)
        for r in range(a.shape[0]):
            acc = acc & ~(a[r] ^ b[r])       # bit set where a==b
        return acc

    @staticmethod
    def _popcount(packed: np.ndarray) -> int:
        return int(sum(bin(int(x)).count("1") for x in np.atleast_1d(packed)))

    # -------------------------------------------------------- synthesis
    def _signal_bits(self, names: list[str]) -> dict[str, np.ndarray]:
        vals = self._sim(self.impl)
        out = {}
        for nm in names:
            out[nm] = vals[self._net_by_name(self.impl, nm)]
        return out

    def w(self, name: str) -> int:
        return self.weights.get(name, 1)

    def _eval_two(self, x1: dict, x2: dict) -> dict:
        """Value of every candidate signal on two specific PI patterns (for
        the formal distinguisher: which signal separates a conflict pair)."""
        v1 = self._sim(self.impl, self._forced_from_pat(x1))
        v2 = self._sim(self.impl, self._forced_from_pat(x2))
        # only 2 patterns needed; reuse the 2-lane sim via a tiny stimulus
        out = {}
        cands = self.candidate_nets(self._cur_target) if getattr(
            self, "_cur_target", None) else []
        for nm in cands:
            nid = self._net_by_name(self.impl, nm)
            out[nm] = (int(v1[nid][0]) & 1, int(v2[nid][0]) & 1)
        return out

    def _pattern_at(self, idx: int) -> dict:
        """The PI-word-value dict for sampled-stimulus index `idx` (inverse of
        `_forced_from_pat`: reads the shared per-bit stimulus columns instead
        of writing them)."""
        pat = {}
        for w in self.impl.in_words:
            val = 0
            for i in range(w.width):
                if self._pi_bits[(w.name, i)][idx]:
                    val |= 1 << i
            pat[w.name] = val
        return pat

    def _first_bad_pattern(self, eqmask: np.ndarray) -> dict | None:
        """The first sampled-stimulus PI pattern where `eqmask` (packed,
        `_all_bits_equal`'s output) has a 0 bit, as a PI-word-value dict --
        a genuine simulation-level counterexample, for CEGIS loops that need
        one even when the mismatch is caught before reaching abc CEC."""
        bits = np.unpackbits((eqmask ^ _ALL1).view(np.uint8), bitorder="little")
        idx = np.argmax(bits[:self.n_pat])
        if not bits[idx]:
            return None
        return self._pattern_at(int(idx))

    def _forced_from_pat(self, pat: dict) -> dict:
        """A 1-lane forced-PI map from a PI-word-value dict (for _sim)."""
        z = np.zeros(self.n_lanes, np.uint64)
        forced = {}
        for w_ in self.impl.in_words:
            val = pat.get(w_.name, 0)
            for i, b in enumerate(w_.bits):
                arr = z.copy()
                if (val >> i) & 1:
                    arr[0] = np.uint64(1)
                forced[self._name_net[b]] = arr
        return forced

    def _finish(self, patch: Patch) -> Patch:
        patch.support = tuple(sorted(set(patch.support)))
        patch.resource_cost = sum(self.w(s) for s in patch.support)
        return patch

    def synthesize(self, target: str, candidates: list[str] | None = None,
                   max_sop_terms: int = 6, rec: dict | None = None,
                   max_support: int = 16, support_pool: int = 800) -> Patch:
        """Patch realizing the target's care set with MINIMUM resource cost
        (weight sum of the base signals it reads -- the ICCAD-2017 metric).
        Tiers: constant -> single signal / complement -> one 2-input gate ->
        small SOP.  Cheapest support wins across tiers (a single high-weight
        PI can cost more than two low-weight internal nets); don't-cares free.

        `rec` (optional): a precomputed onset/offset/dc/feasible dict in the
        same shape as `rectify()`'s return value, letting a caller substitute
        a different care model (e.g. `netx.eco.marginal`'s multi-target
        existential-over-other-targets onset/offset) without forcing the
        other undriven targets to a fixed baseline the way `rectify()` does."""
        rec = rec if rec is not None else self.rectify(target)
        if not rec["feasible"]:
            return Patch(target, "unpatched",
                         f"target {target} not single-patch feasible "
                         f"({rec['n_infeasible']} infeasible patterns)",
                         feasible=False)
        on, off = rec["onset"], rec["offset"]
        if rec["n_on"] == 0:
            return self._finish(Patch(target, "const", "0", const=0))
        if rec["n_off"] == 0:
            return self._finish(Patch(target, "const", "1", const=1))
        cands = candidates or self.candidate_nets(target)
        cands = sorted(cands, key=self.w)     # cheap signals first
        sig = self._signal_bits(cands)

        def covers(fn) -> bool:
            return self._packed_zero((fn & on) ^ on) and \
                self._packed_zero(fn & off)

        best: Patch | None = None

        def consider(p):
            nonlocal best
            p = self._finish(p)
            if best is None or p.resource_cost < best.resource_cost:
                best = p

        # tier 1: one existing signal or its complement (support = {s})
        for nm in cands:
            if best is not None and self.w(nm) >= best.resource_cost:
                break
            s = sig[nm]
            if covers(s):
                consider(Patch(target, "wire", nm, support=(nm,)))
            elif covers(s ^ _ALL1):
                out = self._fresh("eco_n")
                consider(Patch(target, "gate", f"~{nm}",
                               ops=[("not", [nm], out)], support=(nm,)))
        # tier 2: one 2-input gate of two signals (support = {a,b})
        forms = [("and", False, False), ("and", True, False),
                 ("and", False, True), ("and", True, True),
                 ("or", False, False), ("or", True, False),
                 ("or", False, True), ("or", True, True),
                 ("xor", False, False), ("xor", True, False)]
        wmin = self.w(cands[0]) if cands else 1
        for a, b in itertools.combinations(cands[:80], 2):
            if best is not None and self.w(a) + wmin >= best.resource_cost:
                break
            if best is not None and self.w(a) + self.w(b) >= best.resource_cost:
                continue
            sa, sb = sig[a], sig[b]
            for k, ina, inb in forms:
                va = sa ^ _ALL1 if ina else sa
                vb = sb ^ _ALL1 if inb else sb
                if covers(self._gate_eval(k, va, vb)):
                    consider(self._two_input_patch(target, k, a, ina, b, inb))
                    break
        # tier 3: minimum-weight support (rectification-signal validation) +
        # a function over it — the general case the simple tiers miss
        p = self._min_support_patch(target, cands, sig, on, off,
                                    max_support=max_support, pool=support_pool)
        if p is not None:
            consider(p)
        if best is not None:
            return best
        return Patch(target, "unpatched",
                     "no single-net patch found", feasible=False)

    def _min_support_patch(self, target, cands, sig, on, off,
                           max_support: int = 16, pool: int = 800) -> Patch | None:
        """Greedy minimum-weight *distinguishing* support: pick base signals
        (cheapest / best split first) until every onset care pattern is
        separated from every offset one; then realize any function over that
        support. Resource cost = weight sum of the chosen support — the
        ICCAD-2017 objective and the crux of 'rectification signal validation'."""
        # unpack the care patterns (onset target=1, offset target=0)
        care = on | off
        idx = [p for p in range(self.n_pat)
               if (int(care[p >> 6]) >> (p & 63)) & 1]
        if not idx:
            return None
        tgt = np.array([(int(on[p >> 6]) >> (p & 63)) & 1 for p in idx], bool)
        use = cands[:pool]                     # cheapest `pool` candidates
        col = {nm: np.array([(int(sig[nm][p >> 6]) >> (p & 63)) & 1
                             for p in idx], bool) for nm in use}
        # feasibility: two care rows equal on ALL candidates but different
        # target -> unfixable by any single-net patch
        S: list[str] = []
        sig_id = np.zeros(len(idx), np.int64)
        def conflicts(sid):
            """Number of (onset,offset) pattern pairs still in the same group
            — monotonically non-increasing as the support grows, so greedy on
            its reduction converges."""
            order = np.argsort(sid, kind="stable")
            total = 0
            i = 0
            while i < len(order):
                j = i
                while j < len(order) and sid[order[j]] == sid[order[i]]:
                    j += 1
                grp = order[i:j]
                n1 = int(tgt[grp].sum())
                total += n1 * (len(grp) - n1)
                i = j
            return total
        cur_bad = conflicts(sig_id)
        for _ in range(max_support):
            if cur_bad == 0:
                break
            pick = None
            for nm in use:
                if nm in S:
                    continue
                cand_sid = sig_id * 2 + col[nm]
                b = conflicts(cand_sid)
                gain = cur_bad - b
                if gain <= 0:
                    continue
                score = gain / self.w(nm)
                if pick is None or score > pick[0]:
                    pick = (score, nm, cand_sid, b)
            if pick is None:
                return None                    # infeasible with this pool
            _sc, nm, sig_id, cur_bad = pick
            S.append(nm)
        if cur_bad != 0:
            return None
        # S is a valid support: realize the exact function as one full-literal
        # cube per distinct ONSET signature over S (canonical; gate count is
        # irrelevant to the resource metric, only the support weight matters)
        rows = {int(s): int(t) for s, t in zip(sig_id, tgt)}  # sig -> target
        cube_sigs = sorted(s for s, t in rows.items() if t)
        if not cube_sigs:
            return self._finish(Patch(target, "const", "0", const=0))
        colmat = [col[nm] for nm in S]
        # signature bit order matches how sig_id was accumulated (sig*2+col)
        cubes = []
        for cs in cube_sigs:
            bits = [(cs >> (len(S) - 1 - j)) & 1 for j in range(len(S))]
            lits = [(S[j], bits[j] == 0) for j in range(len(S))]   # inv if bit 0
            # packed value of this cube over all patterns
            packed = _ALL1
            for nm, inv in lits:
                packed = packed & (sig[nm] ^ _ALL1 if inv else sig[nm])
            cubes.append((packed, "&".join(f"{'~' if i else ''}{n}"
                                            for n, i in lits), lits))
        return self._build_sop_patch(target, cubes)

    @staticmethod
    def _gate_eval(k, a, b):
        if k == "and":
            return a & b
        if k == "or":
            return a | b
        if k == "xor":
            return a ^ b
        raise ValueError(k)

    @staticmethod
    def _packed_zero(packed: np.ndarray) -> bool:
        return not np.any(packed)

    def _fresh(self, prefix: str) -> str:
        i = getattr(self, "_fresh_i", 0)
        self._fresh_i = i + 1
        return f"{prefix}{i}"

    def _two_input_patch(self, target, k, a, ina, b, inb) -> Patch:
        ops = []
        na, nb = a, b
        if ina:
            na = self._fresh("eco_n"); ops.append(("not", [a], na))
        if inb:
            nb = self._fresh("eco_n"); ops.append(("not", [b], nb))
        out = self._fresh("eco_g")
        ops.append((k, [na, nb], out))
        ea = f"~{a}" if ina else a
        eb = f"~{b}" if inb else b
        return Patch(target, "gate", f"({ea} {k} {eb})", ops=ops,
                     support=(a, b))

    def _sop(self, target, cands, sig, on, off, max_terms) -> Patch | None:
        """Greedy sum-of-products over up-to-2-literal cubes covering onset
        without hitting offset (don't-cares free)."""
        care_on = on
        lits = []
        for nm in cands:
            lits.append((nm, sig[nm], False))
            lits.append((nm, sig[nm] ^ _ALL1, True))
        cubes = []                            # (packed, desc, literal list)
        for (n1, v1, i1) in lits:
            cubes.append((v1, (f"~{n1}" if i1 else n1), [(n1, i1)]))
        for (n1, v1, i1), (n2, v2, i2) in itertools.combinations(lits, 2):
            if n1 == n2:
                continue
            cubes.append((v1 & v2,
                          f"{'~' if i1 else ''}{n1}&{'~' if i2 else ''}{n2}",
                          [(n1, i1), (n2, i2)]))
        # keep only cubes that never hit the offset
        cubes = [c for c in cubes if self._packed_zero(c[0] & off)]
        chosen = []
        remaining = care_on
        for _ in range(max_terms):
            if self._packed_zero(remaining):
                break
            best = None
            for c in cubes:
                gain = self._popcount(c[0] & remaining)
                cheap = len(c[2])
                if gain and (best is None or (gain, -cheap) > best[0]):
                    best = ((gain, -cheap), c)
            if best is None:
                return None
            chosen.append(best[1])
            remaining = remaining & ~best[1][0]
        if not self._packed_zero(remaining):
            return None
        return self._build_sop_patch(target, chosen)

    def _build_sop_patch(self, target, cubes) -> Patch:
        # An empty cover is false; an empty product covers every assignment.
        # Joint synthesis can discover either even with an empty support.
        if not cubes:
            return Patch(target, "const", "0", const=0)
        if any(not lits for _packed, _desc, lits in cubes):
            return Patch(target, "const", "1", const=1)
        ops = []
        term_outs = []
        descs = []
        support = set()
        shared = {}

        def gate(kind, inputs, prefix):
            key = kind, tuple(sorted(inputs))
            if key not in shared:
                output = self._fresh(prefix)
                shared[key] = output
                ops.append((kind, inputs, output))
            return shared[key]

        def balanced(kind, inputs, prefix):
            # Wide Verilog primitives become deeply recursive ASTs in Yosys.
            # Binary trees preserve Boolean semantics and the published cost:
            # N-2 extra wires replace the N-2 cost of one N-input primitive.
            while len(inputs) > 1:
                level = []
                for i in range(0, len(inputs), 2):
                    if i + 1 == len(inputs):
                        level.append(inputs[i])
                    else:
                        level.append(gate(kind, inputs[i:i+2], prefix))
                inputs = level
            return inputs[0]

        for packed, desc, lits in cubes:
            ins = []
            for nm, inv in lits:
                support.add(nm)
                if inv:
                    ins.append(gate("not", [nm], "eco_n"))
                else:
                    ins.append(nm)
            term_outs.append(balanced("and", ins, "eco_a"))
            descs.append(desc)
        root = balanced("or", list(dict.fromkeys(term_outs)), "eco_o")
        if not ops:
            return Patch(target, "wire", root, support=tuple(support))
        # Patch consumers connect the final operation to the physical target.
        if ops[-1][2] != root:
            ops.append(("buf", [root], self._fresh("eco_o")))
        return Patch(target, "sop", " | ".join(descs), ops=ops,
                     support=tuple(support))

    # ---------------------------------------------------------- verify
    def _patched_netlist(self, patch: Patch) -> Netlist:
        """A copy of impl with the target's driver replaced by the patch."""
        import copy
        nl = copy.deepcopy(self.impl)
        tnet = self._net_by_name(nl, patch.target)
        nl.gates = [g for g in nl.gates if g.out != tnet]
        name2net = {}

        def net_of(nm: str) -> int:
            if nm in name2net:
                return name2net[nm]
            return self._net_by_name(nl, nm)
        if patch.kind == "const":
            src = nl.get_const(patch.const)
            nl.add_gate("buf", tnet, (src,))
        elif patch.kind == "wire":
            nl.add_gate("buf", tnet, (net_of(patch.expr),))
        else:
            for k, ins, out in patch.ops[:-1]:
                nid = nl.new_net(out)
                name2net[out] = nid
                nl.add_gate(k, nid, tuple(net_of(i) for i in ins))
            k, ins, _out = patch.ops[-1]
            nl.add_gate(k, tnet, tuple(net_of(i) for i in ins))
        object.__setattr__(nl, "_topo_cache", None)
        object.__setattr__(nl, "_driver_map", None)
        return nl

    def verify(self, patch: Patch, abc_timeout: float = 60.0) -> dict:
        """Simulation + abc CEC of the patched implementation vs golden."""
        if not patch.feasible:
            return {"ok": False, "reason": "infeasible patch"}
        nl = self._patched_netlist(patch)
        pv = self._po_bits(simulate(nl, self._pi_vals(nl), self.n_lanes), nl)
        sim_ok = bool(np.all(self._all_bits_equal(pv, self._golden_po) == _ALL1)) \
            if pv.shape[0] else True
        res = {"ok": sim_ok, "sim_equiv": sim_ok, "cost": patch.cost,
               "patch": patch.expr, "target": patch.target}
        if not sim_ok:
            return res
        tmp = tempfile.mkdtemp(prefix="netxeco_")
        try:
            vp = os.path.join(tmp, "patched.v")
            gp = os.path.join(tmp, "golden.v")
            open(vp, "w").write(netlist_to_verilog(nl, nl.out_words, "top"))
            open(gp, "w").write(netlist_to_verilog(self.golden,
                                                   self.golden.out_words, "top"))
            ap = os.path.join(tmp, "p.aig"); ag = os.path.join(tmp, "g.aig")
            _to_aig(vp, ap, "top", max(120.0, abc_timeout))
            _to_aig(gp, ag, "top", max(120.0, abc_timeout))
            status, out = _abc_cec(ap, ag, abc_timeout)
            res["cec"] = status
            res["ok"] = status in ("equiv", "presumed")
            if status == "cex":
                from ..verify.cec import _parse_cex
                res["cex"] = _parse_cex(out, self.impl.in_words)
        except subprocess.SubprocessError as e:
            res["cec"] = f"error:{e}"
        return res

    def _patched_netlist_multi(self, patches: dict[str, Patch]) -> Netlist:
        """A copy of impl with EVERY target's driver replaced by its patch —
        the multi-target generalization of `_patched_netlist`, one net-name
        scope shared across all splices (so a later patch may not accidentally
        reuse an earlier patch's fresh internal names)."""
        import copy
        nl = copy.deepcopy(self.impl)
        name2net: dict[str, int] = {}

        def net_of(nm: str) -> int:
            if nm in name2net:
                return name2net[nm]
            return self._net_by_name(nl, nm)
        for target, patch in patches.items():
            tnet = self._net_by_name(nl, target)
            nl.gates = [g for g in nl.gates if g.out != tnet]
            if patch.kind == "const":
                nl.add_gate("buf", tnet, (nl.get_const(patch.const),))
            elif patch.kind == "wire":
                nl.add_gate("buf", tnet, (net_of(patch.expr),))
            else:
                for k, ins, out in patch.ops[:-1]:
                    nid = nl.new_net(out)
                    name2net[out] = nid
                    nl.add_gate(k, nid, tuple(net_of(i) for i in ins))
                k, ins, _out = patch.ops[-1]
                nl.add_gate(k, tnet, tuple(net_of(i) for i in ins))
        object.__setattr__(nl, "_topo_cache", None)
        object.__setattr__(nl, "_driver_map", None)
        return nl

    def verify_multi(self, patches: dict[str, Patch],
                     abc_timeout: float = 60.0) -> dict:
        """Simulation + abc CEC of the implementation with ALL of `patches`
        spliced in simultaneously — the multi-target counterpart of `verify`,
        needed whenever targets are patched independently (e.g.
        `netx.eco.marginal`) rather than by one joint synthesis call."""
        if any(not p.feasible for p in patches.values()):
            bad = [t for t, p in patches.items() if not p.feasible]
            return {"ok": False, "reason": f"infeasible patch(es): {bad}"}
        nl = self._patched_netlist_multi(patches)
        pv = self._po_bits(simulate(nl, self._pi_vals(nl), self.n_lanes), nl)
        eqmask = self._all_bits_equal(pv, self._golden_po) if pv.shape[0] else None
        sim_ok = bool(np.all(eqmask == _ALL1)) if eqmask is not None else True
        cost = sum(p.resource_cost for p in patches.values())
        res = {"ok": sim_ok, "sim_equiv": sim_ok,
               "targets": list(patches), "cost": cost}
        if not sim_ok:
            res["cex"] = self._first_bad_pattern(eqmask)
            return res
        tmp = tempfile.mkdtemp(prefix="netxeco_")
        try:
            vp = os.path.join(tmp, "patched.v")
            gp = os.path.join(tmp, "golden.v")
            open(vp, "w").write(netlist_to_verilog(nl, nl.out_words, "top"))
            open(gp, "w").write(netlist_to_verilog(self.golden,
                                                   self.golden.out_words, "top"))
            ap = os.path.join(tmp, "p.aig"); ag = os.path.join(tmp, "g.aig")
            _to_aig(vp, ap, "top", max(120.0, abc_timeout))
            _to_aig(gp, ag, "top", max(120.0, abc_timeout))
            status, out = _abc_cec(ap, ag, abc_timeout)
            res["cec"] = status
            res["ok"] = status in ("equiv", "presumed")
            if status == "cex":
                from ..verify.cec import _parse_cex
                res["cex"] = _parse_cex(out, self.impl.in_words)
        except subprocess.SubprocessError as e:
            res["cec"] = f"error:{e}"
        return res

    def _realize(self, target: str, S: list[str]) -> Patch:
        """Build a function over a GIVEN (validated) support S from the
        simulation care set — one full-literal cube per distinct onset
        signature; gate count is free, only support weight is the cost."""
        rec = self.rectify(target)
        on, off = rec["onset"], rec["offset"]
        if rec["n_on"] == 0:
            return self._finish(Patch(target, "const", "0", const=0))
        if rec["n_off"] == 0:
            return self._finish(Patch(target, "const", "1", const=1))
        sig = self._signal_bits(S)
        idx = [p for p in range(self.n_pat)
               if (int((on | off)[p >> 6]) >> (p & 63)) & 1]
        tgt = {}
        for p in idx:
            key = tuple(int((sig[n][p >> 6]) >> (p & 63)) & 1 for n in S)
            t = (int(on[p >> 6]) >> (p & 63)) & 1
            tgt[key] = t
        cubes = []
        for key, t in tgt.items():
            if not t:
                continue
            lits = [(S[j], key[j] == 0) for j in range(len(S))]
            packed = _ALL1
            for nm, inv in lits:
                packed = packed & (sig[nm] ^ _ALL1 if inv else sig[nm])
            cubes.append((packed, "&".join(f"{'~' if i else ''}{n}"
                                           for n, i in lits), lits))
        if not cubes:
            return self._finish(Patch(target, "const", "0", const=0))
        return self._finish(self._build_sop_patch(target, cubes))

    def solve_formal(self, target: str, abc_timeout: float = 60.0,
                     sat_timeout_ms: int = 20000, max_support: int = 48,
                     verbose: bool = False) -> dict:
        """Formal (SAT) + simulation ECO for one target: a SAT-validated
        minimum-weight rectification support, then a simulation-built function
        over it, CEC-refined. Exact regardless of PI count — the formal
        complement that fixes sampling incompleteness."""
        import time
        from .formal import RectifyFormal
        t0 = time.time()
        self._cur_target = target
        rf = RectifyFormal(self, target)
        feas, cex = rf.feasible(sat_timeout_ms)
        if feas is None:
            return {"ok": False, "target": target, "reason": "feasibility TO",
                    "seconds": round(time.time() - t0, 1)}
        if feas is False:
            return {"ok": False, "target": target,
                    "reason": "single-target infeasible (needs multi-net)",
                    "seconds": round(time.time() - t0, 1)}
        # complementary support search: SAT guarantees progress (each conflict
        # pair has a distinguishing signal), SIMULATION ranks the choice by
        # global conflict-reduction / weight over the enriched bank. Never
        # plateaus (unlike pure-sim greedy), stays weight-aware (unlike
        # pure-SAT greedy).
        cands = sorted(self.candidate_nets(target), key=self.w)
        S: list[str] = []
        for _ in range(max_support):
            valid, pair = rf.validate(S, sat_timeout_ms)
            if valid is True:
                break
            if valid is None:
                return {"ok": False, "target": target, "iters": len(S),
                        "reason": "support-validation TO",
                        "seconds": round(time.time() - t0, 1)}
            self._add_patterns([pair[0], pair[1]])
            best = self._pick_support_signal(target, S, cands, pair)
            if best is None:
                return {"ok": False, "target": target, "support": S,
                        "reason": "no distinguisher", "iters": len(S),
                        "seconds": round(time.time() - t0, 1)}
            S.append(best)
            if verbose:
                print(f"    +{best} (|S|={len(S)}, w={sum(self.w(x) for x in S)})",
                      flush=True)
        else:
            return {"ok": False, "target": target, "support": S,
                    "reason": "max_support", "seconds": round(time.time() - t0, 1)}
        # minimize the validated support: drop the highest-weight signals that
        # are not needed (S\{s} still SAT-valid) — greedy toward min resource
        for s in sorted(S, key=self.w, reverse=True):
            trial = [x for x in S if x != s]
            v, _p = rf.validate(trial, sat_timeout_ms)
            if v is True:
                S = trial
        # realize the function over the validated support; CEC-refine. Each
        # cex (plus jittered neighbours) fills an unsampled S-combo; S stays
        # valid so this converges in |distinct care combos| steps.
        for _ in range(40):
            patch = self._realize(target, S)
            res = self.verify(patch, abc_timeout)
            if res["ok"]:
                return {"ok": True, "target": target, "patch": patch,
                        "resource_cost": sum(self.w(x) for x in S),
                        "support": list(S), "gates": patch.cost,
                        "cec": res.get("cec"),
                        "seconds": round(time.time() - t0, 1)}
            if not res.get("cex"):
                return {"ok": False, "target": target,
                        "reason": f"cec {res.get('cec')}",
                        "seconds": round(time.time() - t0, 1)}
            pats = [res["cex"]]
            for _j in range(16):
                p = dict(res["cex"])
                for w_ in self.impl.in_words:
                    if self.rng.random() < 0.25:
                        p[w_.name] = p.get(w_.name, 0) ^ \
                            (1 << self.rng.randrange(w_.width))
                pats.append(p)
            self._add_patterns(pats)
        return {"ok": False, "target": target, "reason": "function refine TO",
                "seconds": round(time.time() - t0, 1)}

    def _pick_support_signal(self, target, S, cands, pair):
        """Among candidates that distinguish the SAT conflict pair, pick the
        one with the best sampled-conflict reduction per unit weight."""
        v1 = self._eval_two(pair[0], pair[1])          # {name: (b1,b2)}
        distinguishers = [c for c in cands
                          if c in v1 and v1[c][0] != v1[c][1]]
        if not distinguishers:
            return None
        # conflict-pair count over the current bank, projected on S (+cand)
        on = self.rectify(target)
        onset, offset = on["onset"], on["offset"]
        idx = [p for p in range(self.n_pat)
               if (int((onset | offset)[p >> 6]) >> (p & 63)) & 1]
        if not idx:
            return distinguishers[0]
        tgt = np.array([(int(onset[p >> 6]) >> (p & 63)) & 1 for p in idx], bool)
        sigS = self._signal_bits(S) if S else {}
        base_sid = np.zeros(len(idx), np.int64)
        for nm in S:
            col = np.array([(int(sigS[nm][p >> 6]) >> (p & 63)) & 1
                            for p in idx], bool)
            base_sid = base_sid * 2 + col
        sigc = self._signal_bits(distinguishers)

        def conflicts(sid):
            order = np.argsort(sid, kind="stable")
            tot = i = 0
            while i < len(order):
                j = i
                while j < len(order) and sid[order[j]] == sid[order[i]]:
                    j += 1
                grp = order[i:j]
                n1 = int(tgt[grp].sum())
                tot += n1 * (len(grp) - n1)
                i = j
            return tot
        cur = conflicts(base_sid)
        best = None
        for c in distinguishers:
            col = np.array([(int(sigc[c][p >> 6]) >> (p & 63)) & 1
                            for p in idx], bool)
            gain = cur - conflicts(base_sid * 2 + col)
            score = (gain + 1) / self.w(c)             # +1: break ties by weight
            if best is None or score > best[0]:
                best = (score, c)
        return best[1]

    def solve(self, target: str, max_iters: int = 24,
              abc_timeout: float = 60.0, verbose: bool = False) -> dict:
        """CEGIS for one target: synthesize the minimum-resource patch on the
        current stimulus, CEC it; on a counterexample add the pattern to the
        stimulus and re-synthesize until proven equivalent (the 'rectification
        signal validation' loop — the same cex refinement NetX extraction
        uses, retargeted to ECO patch validation)."""
        import time
        t0 = time.time()
        for it in range(max_iters):
            patch = self.synthesize(target)
            if not patch.feasible:
                return {"ok": False, "target": target, "reason": patch.expr,
                        "iters": it, "seconds": round(time.time() - t0, 1)}
            res = self.verify(patch, abc_timeout)
            if verbose:
                print(f"    iter {it}: |S|={len(patch.support)} "
                      f"cost={patch.resource_cost} cec={res.get('cec')}",
                      flush=True)
            if res["ok"]:
                return {"ok": True, "target": target, "patch": patch,
                        "resource_cost": patch.resource_cost,
                        "support": list(patch.support), "gates": patch.cost,
                        "cec": res.get("cec"), "iters": it + 1,
                        "seconds": round(time.time() - t0, 1)}
            cex = res.get("cex")
            if not cex:
                return {"ok": False, "target": target,
                        "reason": f"cec {res.get('cec')} without cex",
                        "iters": it, "seconds": round(time.time() - t0, 1)}
            # add the cex plus jittered neighbours (bit flips) to better pin
            # down the care set, as NetX extraction enriches its sample bank
            pats = [cex]
            for _ in range(8):
                p = dict(cex)
                for w in self.impl.in_words:
                    if self.rng.random() < 0.2:
                        p[w.name] = p.get(w.name, 0) ^ (1 << self.rng.randrange(w.width))
                pats.append(p)
            self._add_patterns(pats)
        return {"ok": False, "target": target, "reason": "max_iters",
                "iters": max_iters, "seconds": round(time.time() - t0, 1)}
