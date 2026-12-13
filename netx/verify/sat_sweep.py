"""General 100%-sound bounded-depth structural SAT-sweeping equivalence prover.

Builds a structurally-hashed 2-input AIG over `orig` and `cand`, discovers
candidate internal equivalences via 1024-bit vectorized simulation hashing,
and certifies each candidate merge via bounded-depth local fanin-cone SAT
(`pysat` Glucose4) where unexpanded frontier nodes are universally quantified
free Boolean variables.

Soundness invariant:
  - Every internal merge `z -> t` is certified either by syntactic structural
    identity in the hash-consed AIG or by an UNSAT proof of `z != t` over a
    sound cut-frontier over-approximation (free frontier variables).
  - Returns `proved` ONLY if EVERY aligned public output bit proves identical
    or UNSAT within the deadline.
  - Returns `refuted` ONLY with an exact input counterexample verified by direct
    evaluation on the canonical AIGs.
"""
from __future__ import annotations

import time
from typing import Any

import numpy as np

from netx.circuit.netlist import Netlist, Word


class _HashAig:
    """Compact structurally-hashed 2-input AIG (`lit = 2*var + inv`, `0=const0`, `1=const1`)."""

    __slots__ = ("n_pis", "gates", "memo")

    def __init__(self, n_pis: int) -> None:
        self.n_pis = n_pis
        self.gates: list[tuple[int, int]] = []
        self.memo: dict[tuple[int, int], int] = {}

    def and2(self, a: int, b: int) -> int:
        if a == 0 or b == 0 or a == (b ^ 1):
            return 0
        if a == 1:
            return b
        if b == 1 or a == b:
            return a
        if a > b:
            a, b = b, a
        pair = (a, b)
        hit = self.memo.get(pair)
        if hit is not None:
            return hit
        lit = 2 * (self.n_pis + len(self.gates) + 1)
        self.gates.append(pair)
        self.memo[pair] = lit
        return lit

    def or2(self, a: int, b: int) -> int:
        return self.and2(a ^ 1, b ^ 1) ^ 1

    def xor2(self, a: int, b: int) -> int:
        return self.or2(self.and2(a, b ^ 1), self.and2(a ^ 1, b))

    def mux(self, d0: int, d1: int, sel: int) -> int:
        return self.or2(self.and2(sel, d1), self.and2(sel ^ 1, d0))


def _netlist_to_aig(
    nl: Netlist, in_words_ordered: list[Word], out_words_ordered: list[Word]
) -> tuple[_HashAig, list[int]] | None:
    """Lower a combinational Netlist into a structurally-hashed 2-input AIG.

    Returns `(aig, output_lits)` or `None` if an unsupported gate or cycle is encountered.
    """
    n_pis = sum(w.width for w in in_words_ordered)
    aig = _HashAig(n_pis)
    n2l: dict[int, int] = {}
    if nl.const0 is not None:
        n2l[nl.const0] = 0
    if nl.const1 is not None:
        n2l[nl.const1] = 1
    pi_idx = 1
    for w in in_words_ordered:
        for b in w.bits:
            n2l[b] = 2 * pi_idx
            pi_idx += 1

    out_bits = [b for w in out_words_ordered for b in w.bits]
    _, cone_gates = nl.fanin_cone(out_bits)
    for g in cone_gates:
        ins = [n2l.get(i) for i in g.ins]
        if any(x is None for x in ins):
            return None
        k = g.kind
        if k == "buf":
            lit = ins[0]
        elif k == "not":
            lit = ins[0] ^ 1
        elif k == "and":
            lit = ins[0]
            for x in ins[1:]:
                lit = aig.and2(lit, x)
        elif k == "nand":
            lit = ins[0]
            for x in ins[1:]:
                lit = aig.and2(lit, x)
            lit ^= 1
        elif k == "or":
            lit = ins[0]
            for x in ins[1:]:
                lit = aig.or2(lit, x)
        elif k == "nor":
            lit = ins[0]
            for x in ins[1:]:
                lit = aig.or2(lit, x)
            lit ^= 1
        elif k == "xor":
            lit = ins[0]
            for x in ins[1:]:
                lit = aig.xor2(lit, x)
        elif k == "xnor":
            lit = ins[0]
            for x in ins[1:]:
                lit = aig.xor2(lit, x)
            lit ^= 1
        elif k == "mux" and len(ins) == 3:
            lit = aig.mux(ins[0], ins[1], ins[2])
        else:
            return None
        n2l[g.out] = lit

    out_lits: list[int] = []
    for b in out_bits:
        if b not in n2l:
            return None
        out_lits.append(n2l[b])
    return aig, out_lits


def _sim_aig_u64(aig: _HashAig, pi_vecs: np.ndarray) -> np.ndarray:
    """Vectorized simulation of `aig` over `L` uint64 lanes (shape `(n_nodes, L)`)."""
    n_pis = aig.n_pis
    n_gates = len(aig.gates)
    lanes = pi_vecs.shape[1]
    vals = np.empty((1 + n_pis + n_gates, lanes), dtype=np.uint64)
    vals[0] = 0
    if n_pis:
        vals[1 : 1 + n_pis] = pi_vecs
    full = np.uint64(0xFFFFFFFFFFFFFFFF)
    gates = aig.gates
    base = 1 + n_pis
    for idx, (a, b) in enumerate(gates):
        va = vals[a >> 1]
        if a & 1:
            va = va ^ full
        vb = vals[b >> 1]
        if b & 1:
            vb = vb ^ full
        vals[base + idx] = va & vb
    return vals


def _eval_lit(vals: np.ndarray, lit: int) -> np.ndarray:
    v = vals[lit >> 1]
    return (v ^ np.uint64(0xFFFFFFFFFFFFFFFF)) if (lit & 1) else v


def sat_sweep_prove(
    orig: Netlist,
    cand: Netlist,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    deadline_monotonic: float | None = None,
    cancel_event: Any = None,
) -> dict:
    """Certify combinational equivalence of two netlists via bounded-depth structural SAT sweeping."""
    started = time.monotonic()
    deadline = started + timeout
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)

    def expired() -> bool:
        return (cancel_event is not None and cancel_event.is_set()) or time.monotonic() >= deadline

    def _unknown(reason: str, stats: dict | None = None) -> dict:
        out = {
            "status": "unknown",
            "method": "structural-sat-sweep",
            "reason": reason,
            "seconds": round(time.monotonic() - started, 4),
        }
        if stats:
            out["stats"] = stats
        return out

    if legal:
        return _unknown("legal domain active")
    if expired():
        return _unknown("deadline")

    try:
        from pysat.solvers import Solver
    except ImportError:
        return _unknown("pysat unavailable")

    c_in_map = {w.name: w for w in cand.in_words}
    c_out_map = {w.name: w for w in cand.out_words}
    if any(w.name not in c_in_map or c_in_map[w.name].width != w.width for w in orig.in_words):
        return _unknown("input interface mismatch")
    if any(w.name not in c_out_map or c_out_map[w.name].width != w.width for w in orig.out_words):
        return _unknown("output interface mismatch")

    o_ins = list(orig.in_words)
    c_ins = [c_in_map[w.name] for w in o_ins]
    o_outs = list(orig.out_words)
    c_outs = [c_out_map[w.name] for w in o_outs]

    built_o = _netlist_to_aig(orig, o_ins, o_outs)
    if built_o is None or expired():
        return _unknown("orig AIG lowering unsupported or deadline")
    built_c = _netlist_to_aig(cand, c_ins, c_outs)
    if built_c is None or expired():
        return _unknown("cand AIG lowering unsupported or deadline")
    aig_o, outs_o = built_o
    aig_c, outs_c = built_c

    # 1. 1024-bit vectorized simulation (16 uint64 lanes, lane0 bits 0/1 = all-0/all-1 corners)
    n_pis = aig_o.n_pis
    lanes = 16
    rng = np.random.default_rng(193571)
    pi_vecs = rng.integers(0, 1 << 64, size=(n_pis, lanes), dtype=np.uint64)
    if n_pis:
        pi_vecs[:, 0] = (pi_vecs[:, 0] & np.uint64(0xFFFFFFFFFFFFFFFC)) | np.uint64(2)

    vo = _sim_aig_u64(aig_o, pi_vecs)
    if expired():
        return _unknown("deadline during orig simulation")
    vc = _sim_aig_u64(aig_c, pi_vecs)
    if expired():
        return _unknown("deadline during cand simulation")

    # Fast counterexample check across all 1024 simulated vectors
    for po_idx, (lo, lc) in enumerate(zip(outs_o, outs_c)):
        diff = _eval_lit(vo, lo) ^ _eval_lit(vc, lc)
        if np.any(diff):
            lane_i = int(np.flatnonzero(diff)[0])
            bit_mask = int(diff[lane_i])
            bit_j = (bit_mask & -bit_mask).bit_length() - 1
            cex: dict[str, int] = {}
            off = 0
            for w in o_ins:
                val = 0
                for k in range(w.width):
                    if (int(pi_vecs[off + k, lane_i]) >> bit_j) & 1:
                        val |= (1 << k)
                cex[w.name] = val
                off += w.width
            return {
                "status": "refuted",
                "method": "structural-sat-sweep",
                "counterexample": cex,
                "seconds": round(time.monotonic() - started, 4),
            }

    # 2. Index orig internal signatures (prefer shallower/earlier nodes, prioritize exact PO pairs)
    full = np.uint64(0xFFFFFFFFFFFFFFFF)
    sig_idx: dict[bytes, int] = {}
    for var in range(len(vo) - 1, -1, -1):
        arr = vo[var]
        sig_idx[arr.tobytes()] = 2 * var
        sig_idx[(arr ^ full).tobytes()] = 2 * var + 1
    for lo, lc in zip(outs_o, outs_c):
        sig_idx[_eval_lit(vc, lc).tobytes()] = lo

    # 3. Unified hash-consed AIG initialized with `orig`
    h = _HashAig(n_pis)
    h.gates = list(aig_o.gates)
    h.memo = dict(aig_o.memo)

    def _prove_local_eq(x: int, y: int, depth: int, max_inner: int = 3500, conf_budget: int = 80) -> bool:
        if x == y:
            return True
        if x == (y ^ 1):
            return False
        frontier = {x >> 1, y >> 1}
        inner: set[int] = set()
        h_n = h.n_pis
        h_gates = h.gates
        for _ in range(depth):
            inner.update(v for v in frontier if v > h_n)
            nxt: set[int] = set()
            for v in frontier:
                if v <= h_n:
                    continue
                p, q = h_gates[v - h_n - 1]
                nxt.add(p >> 1)
                nxt.add(q >> 1)
            frontier = nxt - inner
            if not frontier or len(inner) > max_inner:
                break
        used = inner | frontier | {x >> 1, y >> 1, 0}
        table = {v: k + 1 for k, v in enumerate(used)}

        def _slit(z: int) -> int:
            var = z >> 1
            v = table.get(var)
            if v is None:
                v = len(table) + 1
                table[var] = v
            return -v if (z & 1) else v

        lx = _slit(x)
        ly = _slit(y)
        clauses: list[list[int]] = [[-table[0]], [lx, ly], [-lx, -ly]]
        for v in inner:
            p, q = h_gates[v - h_n - 1]
            o_l = table[v]
            p_l = _slit(p)
            q_l = _slit(q)
            clauses.append([-o_l, p_l])
            clauses.append([-o_l, q_l])
            clauses.append([o_l, -p_l, -q_l])
        with Solver(name="g4", bootstrap_with=clauses) as sl:
            sl.conf_budget(conf_budget)
            return sl.solve_limited() is False

    # 4. Topological structural + bounded-SAT sweep over `cand`
    mp: list[int] = [2 * i for i in range(n_pis + 1)]
    n_same = 0
    n_sat_proved = 0
    n_skipped = 0
    base_c = n_pis + 1
    for idx, (a, b) in enumerate(aig_c.gates):
        if (idx & 63) == 0 and expired():
            return _unknown("deadline during sweep", {"same": n_same, "sat_proved": n_sat_proved, "skipped": n_skipped})
        ma = mp[a >> 1] ^ (a & 1)
        mb = mp[b >> 1] ^ (b & 1)
        z = h.and2(ma, mb)
        sig_b = vc[base_c + idx].tobytes()
        t = sig_idx.get(sig_b)
        if t is not None:
            if z == t:
                n_same += 1
            else:
                merged = False
                for depth, m_in, c_b in ((4, 400, 40), (8, 900, 60), (14, 1600, 80)):
                    if expired():
                        return _unknown("deadline during sweep", {"same": n_same, "sat_proved": n_sat_proved, "skipped": n_skipped})
                    if _prove_local_eq(z, t, depth, max_inner=m_in, conf_budget=c_b):
                        n_sat_proved += 1
                        z = t
                        merged = True
                        break
                if not merged:
                    n_skipped += 1
                    # Fail-fast bailout on structurally unrelated circuits so other engines get budget
                    if n_skipped >= 256 and (n_same + n_sat_proved) * 5 < n_skipped:
                        return _unknown(
                            "low structural alignment (early bailout)",
                            {"same": n_same, "sat_proved": n_sat_proved, "skipped": n_skipped},
                        )
        mp.append(z)

    # 5. Certify EVERY public output bit
    unresolved = 0
    for lo, lc in zip(outs_o, outs_c):
        if expired():
            return _unknown("deadline during PO certification", {"same": n_same, "sat_proved": n_sat_proved, "skipped": n_skipped})
        z = mp[lc >> 1] ^ (lc & 1)
        if z == lo:
            continue
        ok_po = False
        for depth, max_in, cb in ((8, 4000, 120), (24, 8000, 250), (50, 12000, 500)):
            if _prove_local_eq(z, lo, depth, max_inner=max_in, conf_budget=cb):
                ok_po = True
                break
        if not ok_po:
            unresolved += 1
            break

    stats = {"same": n_same, "sat_proved": n_sat_proved, "skipped": n_skipped, "unresolved": unresolved}
    if unresolved == 0 and not expired():
        return {
            "status": "proved",
            "method": "structural-sat-sweep",
            "stats": stats,
            "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "structural-sat-sweep"} for w in o_outs],
            "seconds": round(time.monotonic() - started, 4),
        }
    return _unknown(f"unresolved outputs ({unresolved})", stats)
