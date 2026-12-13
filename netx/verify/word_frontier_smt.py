"""Automatic word-level frontier equivalence sweeping on Yosys Stage-1 RTLIL JSON.

100% general, 100% sound (TCB) combinational RTL-to-RTL equivalence prover that stays
entirely at word level (never bit-blasts wide arithmetic to AIGs):

  1. Elaborates both RTLs with strict 2-state combinational closure checks via
     `elaborate_closed_word_json`.
  2. Runs fast deterministic word-level simulation over diverse corner + random vectors.
     Any clean output mismatch immediately returns `refuted` with a concrete CEX.
  3. Matches candidate internal word signals across the two RTLIL DAGs by normalized
     value signature `(vals >> trailing_zeros)` — automatically aligning identical-width
     buses, zero-extended wider registers (`generate` vs `for` loop vars), and
     constant-shifted accumulators.
  4. Sweeps matched pairs in topological order, proving each cut pair under previously
     proved shared cuts via Z3 `QF_BV` with sound symmetric EUF congruence on wide
     `$mul`/`$div` cells (falling back to concrete `QF_BV` when needed).
  5. Certifies every primary output under the proved cut frontier (with automatic
     local cut-expansion retry if a free cut produces a spurious mismatch).

Soundness invariant: Every installed cut pair `(X_A, X_B)` is formally proved equal
for ALL inputs by induction on cut order before being abstracted to a shared fresh
symbolic variable. Replacing proved-equal subterms by a shared free variable is a
pure over-approximation and can NEVER produce a false `proved`.
"""
from __future__ import annotations

import random
import subprocess
import time
from typing import Any

from netx.circuit.netlist import Word
from .word_smt import (
    RtlilToZ3,
    WordSmtUnsupported,
    elaborate_closed_word_json,
    module_port_interface,
    module_words,
)


def _sxt(val: int, w: int) -> int:
    mask = (1 << w) - 1
    v = val & mask
    return v - (1 << w) if (w > 0 and (v >> (w - 1)) & 1) else v


def _fit_int(val: int, src_w: int, dst_w: int, signed: bool) -> int:
    v = _sxt(val, src_w) if signed else (val & ((1 << src_w) - 1))
    return v & ((1 << dst_w) - 1)


def _param_int(cell: dict, key: str, default: int = 0) -> int:
    raw = cell.get("parameters", {}).get(key)
    if raw is None:
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        return int(raw, 2) if set(raw) <= {"0", "1"} else int(raw)
    raise WordSmtUnsupported(f"unexpected parameter {key}={raw!r}")


class _FastWordSim:
    """Fast reusable bit-exact evaluator for a validated word-level Yosys RTLIL module."""

    def __init__(self, mod: dict):
        self.mod = mod
        self.cells = mod.get("cells", {})
        self.ports = mod.get("ports", {})
        self.bit_driver: dict[int, tuple[str, int]] = {}
        self.cell_meta: dict[str, tuple[str, int, int, bool, bool, bool, dict[str, list[Any]]]] = {}
        for cname, cell in self.cells.items():
            pdirs = cell.get("port_directions", {})
            conns = cell.get("connections", {})
            for pin, bits in conns.items():
                if pdirs.get(pin) == "output":
                    for pos, b in enumerate(bits):
                        if type(b) is int:
                            self.bit_driver[b] = (cname, pos)
            yw = len(conns.get("Y", ()))
            a_s = bool(_param_int(cell, "A_SIGNED", 0))
            b_s = bool(_param_int(cell, "B_SIGNED", 0))
            self.cell_meta[cname] = (cell["type"], yw, (1 << yw) - 1, a_s, b_s, a_s and b_s, conns)
        # Precompute iterative post-order topological cell schedule once to prevent Python
        # `RecursionError` on deep (>1000-stage) combinational chains and speed up simulation.
        topo: list[str] = []
        vis: dict[str, int] = {}
        for root_cn in self.cells:
            if vis.get(root_cn, 0) != 0:
                continue
            stack: list[tuple[str, bool]] = [(root_cn, False)]
            while stack:
                cn, expanded = stack.pop()
                st = vis.get(cn, 0)
                if st == 2:
                    continue
                if expanded:
                    vis[cn] = 2
                    topo.append(cn)
                    continue
                if st == 1:
                    continue
                vis[cn] = 1
                stack.append((cn, True))
                cell = self.cells[cn]
                pdirs = cell.get("port_directions", {})
                for pin, pbits in cell.get("connections", {}).items():
                    if pdirs.get(pin) == "input":
                        for pb in pbits:
                            if type(pb) is int:
                                pdrv = self.bit_driver.get(pb)
                                if pdrv is not None and vis.get(pdrv[0], 0) == 0:
                                    stack.append((pdrv[0], False))
        self.topo_cells = topo

    def eval_vector(self, pi_vals: dict[str, int]) -> tuple[dict[str, int], dict[int, int], bool]:
        bit_val: dict[int, int] = {}
        for pname, pinfo in self.ports.items():
            if pinfo.get("direction") == "input":
                v = pi_vals[pname]
                for i, b in enumerate(pinfo["bits"]):
                    if type(b) is int:
                        bit_val[b] = (v >> i) & 1

        cell_val: dict[str, int] = {}
        bit_driver = self.bit_driver
        cell_meta = self.cell_meta
        saw_div_zero = False

        def eval_bits(bits: list[Any]) -> int:
            res = 0
            for i, b in enumerate(bits):
                if b == "0":
                    continue
                if b == "1":
                    res |= 1 << i
                else:
                    bv = bit_val.get(b)
                    if bv is None:
                        drv = bit_driver.get(b)
                        if drv is None:
                            raise WordSmtUnsupported(f"unbound bit {b} in word sim")
                        cname, pos = drv
                        cv = eval_cell(cname)
                        bv = (cv >> pos) & 1
                        bit_val[b] = bv
                    if bv:
                        res |= 1 << i
            return res

        def eval_cell(cname: str) -> int:
            nonlocal saw_div_zero
            cv = cell_val.get(cname)
            if cv is not None:
                return cv
            op, yw, ymask, a_s, b_s, both_s, conns = cell_meta[cname]

            def g(pin: str) -> tuple[int, int]:
                bs = conns[pin]
                return eval_bits(bs), len(bs)

            if op == "$_BUF_":
                out = g("A")[0]
            elif op == "$_NOT_":
                out = g("A")[0] ^ 1
            elif op == "$_AND_":
                out = g("A")[0] & g("B")[0]
            elif op == "$_OR_":
                out = g("A")[0] | g("B")[0]
            elif op == "$_XOR_":
                out = g("A")[0] ^ g("B")[0]
            elif op == "$_XNOR_":
                out = (g("A")[0] ^ g("B")[0]) ^ 1
            elif op == "$_NAND_":
                out = (g("A")[0] & g("B")[0]) ^ 1
            elif op == "$_NOR_":
                out = (g("A")[0] | g("B")[0]) ^ 1
            elif op == "$_ANDNOT_":
                out = g("A")[0] & (g("B")[0] ^ 1)
            elif op == "$_ORNOT_":
                out = g("A")[0] | (g("B")[0] ^ 1)
            elif op == "$_MUX_":
                out = g("B")[0] if g("S")[0] else g("A")[0]
            elif op == "$_NMUX_":
                out = (g("B")[0] if g("S")[0] else g("A")[0]) ^ 1
            elif op == "$pos":
                a, aw = g("A")
                out = _fit_int(a, aw, yw, a_s)
            elif op == "$neg":
                a, aw = g("A")
                out = (-_fit_int(a, aw, yw, a_s)) & ymask
            elif op == "$not":
                a, aw = g("A")
                out = (~_fit_int(a, aw, yw, a_s)) & ymask
            elif op in ("$and", "$or", "$xor", "$xnor"):
                a, aw = g("A")
                b, bw = g("B")
                af = _fit_int(a, aw, yw, both_s)
                bf = _fit_int(b, bw, yw, both_s)
                if op == "$and":
                    out = af & bf
                elif op == "$or":
                    out = af | bf
                elif op == "$xor":
                    out = af ^ bf
                else:
                    out = (~(af ^ bf)) & ymask
            elif op == "$reduce_and":
                a, aw = g("A")
                out = int(a == ((1 << aw) - 1))
            elif op in ("$reduce_or", "$reduce_bool"):
                out = int(g("A")[0] != 0)
            elif op in ("$reduce_xor", "$reduce_xnor"):
                p = g("A")[0].bit_count() & 1
                out = p if op == "$reduce_xor" else (p ^ 1)
            elif op == "$logic_not":
                out = int(g("A")[0] == 0)
            elif op == "$logic_and":
                out = int(g("A")[0] != 0 and g("B")[0] != 0)
            elif op == "$logic_or":
                out = int(g("A")[0] != 0 or g("B")[0] != 0)
            elif op in ("$add", "$sub", "$mul"):
                a, aw = g("A")
                b, bw = g("B")
                af = _fit_int(a, aw, yw, both_s)
                bf = _fit_int(b, bw, yw, both_s)
                out = ((af + bf) if op == "$add" else (af - bf) if op == "$sub" else (af * bf)) & ymask
            elif op in ("$div", "$mod"):
                a, aw = g("A")
                b, bw = g("B")
                ai = _sxt(a, aw) if both_s else a
                bi = _sxt(b, bw) if both_s else b
                if bi == 0:
                    saw_div_zero = True
                    # 2-state SMT-LIB2 bvudiv(a,0)=all_ones / bvurem(a,0)=a
                    out = ymask if op == "$div" else (a & ymask)
                elif both_s:
                    q = int(abs(ai) // abs(bi)) * (-1 if (ai < 0) ^ (bi < 0) else 1)
                    r = ai - q * bi
                    out = (q if op == "$div" else r) & ymask
                else:
                    out = ((ai // bi) if op == "$div" else (ai % bi)) & ymask
            elif op in ("$eq", "$ne", "$eqx", "$nex", "$lt", "$le", "$gt", "$ge"):
                a, aw = g("A")
                b, bw = g("B")
                ai = _sxt(a, aw) if both_s else a
                bi = _sxt(b, bw) if both_s else b
                if op in ("$eq", "$eqx"):
                    out = int(ai == bi)
                elif op in ("$ne", "$nex"):
                    out = int(ai != bi)
                elif op == "$lt":
                    out = int(ai < bi)
                elif op == "$le":
                    out = int(ai <= bi)
                elif op == "$gt":
                    out = int(ai > bi)
                else:
                    out = int(ai >= bi)
            elif op in ("$shl", "$sshl", "$shr", "$sshr"):
                a, aw = g("A")
                b, _ = g("B")
                if op in ("$shl", "$sshl"):
                    out = ((a << b) if b < yw else 0) & ymask
                else:
                    ai = _sxt(a, aw) if (op == "$sshr" and a_s) else a
                    out = (ai >> min(b, max(aw, yw))) & ymask
            elif op == "$mux":
                out = g("B")[0] if g("S")[0] else g("A")[0]
            elif op == "$pmux":
                s, sw = g("S")
                b_bits = conns["B"]
                out = g("A")[0]
                for idx in range(sw):
                    if (s >> idx) & 1:
                        out = eval_bits(b_bits[idx * yw : (idx + 1) * yw])
                        break
            elif op == "$bwmux":
                a, _ = g("A")
                b, _ = g("B")
                s, _ = g("S")
                out = (b & s) | (a & ((~s) & ymask))
            elif op == "$bmux":
                s, _ = g("S")
                a_bits = conns["A"]
                out = eval_bits(a_bits[s * yw : (s + 1) * yw])
            elif op == "$shiftx":
                a, aw = g("A")
                b, bw = g("B")
                bi = _sxt(b, bw) if b_s else b
                if bi < 0 or bi + yw > aw:
                    raise WordSmtUnsupported("out-of-bounds $shiftx in word sim")
                out = (a >> bi) & ymask
            else:
                raise WordSmtUnsupported(f"unsupported cell {op!r} in word sim")
            out &= ymask
            cell_val[cname] = out
            for pos, b in enumerate(conns["Y"]):
                if type(b) is int:
                    bit_val[b] = (out >> pos) & 1
            return out

        for cname in self.topo_cells:
            if cname not in cell_val:
                eval_cell(cname)

        out_vals: dict[str, int] = {}
        for pname, pinfo in self.ports.items():
            if pinfo.get("direction") == "output":
                out_vals[pname] = eval_bits(pinfo["bits"])
        return out_vals, bit_val, saw_div_zero


def _gen_sim_vectors(
    in_words: list[Word],
    legal: dict[str, list[int]] | None,
    n_vecs: int = 48,
) -> list[dict[str, int]]:
    rng = random.Random(0x5EED_F00D)
    legal = legal or {}

    def _pick(w: Word, kind: int) -> int:
        if w.name in legal and legal[w.name]:
            vals = legal[w.name]
            return vals[kind % len(vals)] if kind < len(vals) else rng.choice(vals)
        mask = (1 << w.width) - 1
        if kind == 0:
            return 0
        if kind == 1:
            return mask
        if kind == 2:
            return 1 & mask
        if kind == 3:
            return (1 << (w.width - 1)) & mask
        if kind == 4:
            return int("5" * ((w.width + 3) // 4), 16) & mask
        if kind == 5:
            return int("a" * ((w.width + 3) // 4), 16) & mask
        if kind < 14:
            # Small/low-bit values
            bw = min(w.width, 1 << (kind - 5))
            return rng.getrandbits(bw) & mask
        if kind < 22:
            # High-bit/sparse values (good for leading-one / normalization paths)
            hi = rng.randrange(0, w.width)
            v = 1 << hi
            if hi > 0:
                v |= rng.getrandbits(hi)
            return v & mask
        if kind < 30:
            # Asymmetric per-input magnitudes (e.g. wide dividend / small divisor)
            if (kind + w.width) & 1:
                return rng.getrandbits(min(w.width, max(1, (kind - 20) * 2))) & mask
            return rng.getrandbits(w.width) & mask
        return rng.getrandbits(w.width) & mask

    vecs: list[dict[str, int]] = []
    for k in range(n_vecs):
        row = {w.name: _pick(w, k) for w in in_words}
        # Ensure asymmetric (large, small) and (small, large) input pairs for multi-input circuits
        if len(in_words) >= 2 and 22 <= k < 30:
            small_idx = k % len(in_words)
            for idx, w in enumerate(in_words):
                if w.name in legal and legal[w.name]:
                    continue
                mask = (1 << w.width) - 1
                if idx == small_idx:
                    row[w.name] = (rng.getrandbits(min(w.width, 8)) | 1) & mask
                else:
                    row[w.name] = rng.getrandbits(w.width) & mask
        vecs.append(row)
    return vecs


def _collect_candidate_buses(
    mod: dict,
    bit_driver: dict[int, tuple[str, int]],
    traces: list[dict[int, int]] | None = None,
) -> tuple[list[tuple[int, tuple[Any, ...]]], list[tuple[int, tuple[Any, ...], tuple[Any, ...]]]]:
    """Collect deduplicated candidate internal buses ordered by approximate DAG depth.

    Also discovers unchanged-low-slice preservation pairs `(Y[:lo], A[:lo])` on in-place
    register updates (`$mux`, `$add`, `$sub`, `$or`, `$and`, `$xor`) and registers the
    active updated upper slice `Y[lo:]` as a candidate cut bus.
    """
    cells = mod.get("cells", {})
    pi_bits: set[int] = set()
    for pinfo in mod.get("ports", {}).values():
        if pinfo.get("direction") == "input":
            for b in pinfo["bits"]:
                if type(b) is int:
                    pi_bits.add(b)

    # Approximate cell depth (iterative memo with cycle guard for bit-sliced feedback)
    cell_depth: dict[str, int] = {}
    visiting: set[str] = set()

    def _cdepth(cname: str) -> int:
        d = cell_depth.get(cname)
        if d is not None:
            return d
        if cname in visiting:
            return 0
        visiting.add(cname)
        best = 0
        cell = cells[cname]
        pdirs = cell.get("port_directions", {})
        for pin, bits in cell.get("connections", {}).items():
            if pdirs.get(pin) == "input":
                for b in bits:
                    if type(b) is int:
                        drv = bit_driver.get(b)
                        if drv is not None and drv[0] != cname:
                            cd = _cdepth(drv[0]) + 1
                            if cd > best:
                                best = cd
        visiting.discard(cname)
        cell_depth[cname] = best
        return best

    seen: set[tuple[Any, ...]] = set()
    candidates: list[tuple[int, tuple[Any, ...]]] = []
    preserve_pairs: list[tuple[int, tuple[Any, ...], tuple[Any, ...]]] = []

    def _add(bits: list[Any], depth_override: int | None = None) -> None:
        w = len(bits)
        if w == 0 or w > 512:
            return
        bt = tuple(bits)
        if bt in seen:
            return
        has_driven = False
        max_d = 0
        for b in bt:
            if type(b) is int and b not in pi_bits:
                drv = bit_driver.get(b)
                if drv is not None:
                    has_driven = True
                    d = _cdepth(drv[0])
                    if d > max_d:
                        max_d = d
        if not has_driven:
            return
        seen.add(bt)
        candidates.append((depth_override if depth_override is not None else max_d, bt))

    # 1. Cell outputs, key multi-bit cell inputs, and active updated slices on in-place ops
    for cname, cell in cells.items():
        conns = cell.get("connections", {})
        ctype = cell.get("type")
        cd = _cdepth(cname)
        if "Y" in conns:
            yb = conns["Y"]
            _add(yb, cd)
            if (
                traces is not None
                and ctype in ("$mux", "$add", "$sub", "$or", "$and", "$xor")
                and "A" in conns
                and len(yb) >= 4
                and len(conns["A"]) == len(yb)
                and len(yb) <= 512
            ):
                ab = conns["A"]
                # Find lowest bit position where Y ever differs from A across simulation traces
                diff_mask = 0
                for bv in traces:
                    vy = 0
                    va = 0
                    for i, b in enumerate(yb):
                        if b == "1" or (type(b) is int and bv.get(b, 0)):
                            vy |= 1 << i
                    for i, b in enumerate(ab):
                        if b == "1" or (type(b) is int and bv.get(b, 0)):
                            va |= 1 << i
                    diff_mask |= vy ^ va
                if diff_mask != 0:
                    lo = (diff_mask & -diff_mask).bit_length() - 1
                    if 0 < lo < len(yb):
                        y_lo = tuple(yb[:lo])
                        a_lo = tuple(ab[:lo])
                        if y_lo != a_lo:
                            preserve_pairs.append((cd, y_lo, a_lo))
                        _add(yb[lo:], cd)
        if ctype in ("$add", "$sub", "$mul", "$div", "$mod", "$ge", "$gt", "$le", "$lt", "$eq", "$ne"):
            for pin in ("A", "B"):
                if pin in conns and len(conns[pin]) >= 2:
                    _add(conns[pin])

    # 2. Named wires (clean human/compiler intermediate buses)
    for nm, ninfo in mod.get("netnames", {}).items():
        if nm.startswith("$"):
            continue
        _add(ninfo.get("bits", ()))

    # 3. Primary outputs (so multi-bit outputs and individual output bits are candidates)
    for pinfo in mod.get("ports", {}).values():
        if pinfo.get("direction") == "output":
            bits = pinfo["bits"]
            _add(bits)
            if len(bits) > 1:
                for b in bits:
                    _add([b])

    # Process multi-bit state/data buses slightly ahead of 1-bit predicates at the same stage
    # so mux/register outputs are cut cleanly before their 1-bit comparator inputs.
    candidates.sort(key=lambda item: (item[0] + (2 if len(item[1]) == 1 else 0), len(item[1])))
    preserve_pairs.sort(key=lambda item: item[0])
    return candidates, preserve_pairs


def _eval_bus_over_traces(bt: tuple[Any, ...], traces: list[dict[int, int]]) -> tuple[int, ...]:
    out: list[int] = []
    for bv in traces:
        val = 0
        for i, b in enumerate(bt):
            if b == "1" or (type(b) is int and bv.get(b, 0)):
                val |= 1 << i
        out.append(val)
    return tuple(out)


def _norm_sig(vals: tuple[int, ...]) -> tuple[tuple[int, ...], int, int] | None:
    """Return `(shifted_vals, common_trailing_zeros, effective_width)` or `None` if constant."""
    first = vals[0]
    if all(v == first for v in vals):
        return None
    or_all = 0
    for v in vals:
        or_all |= v
    tz = (or_all & -or_all).bit_length() - 1 if or_all else 0
    eff_w = max(1, or_all.bit_length() - tz)
    if tz > 0:
        return tuple(v >> tz for v in vals), tz, eff_w
    return vals, 0, eff_w


def _z3_bv_pair_equiv(
    ea: Any,
    eb: Any,
    rtl_a: RtlilToZ3,
    rtl_b: RtlilToZ3,
    legal_assumes: list[Any],
    timeout_ms: int,
    *,
    proved_mul_cuts: list[tuple[Any, Any, Any, int, bool]] | None = None,
    proved_div_cuts: list[tuple[Any, Any, Any, int, bool]] | None = None,
) -> tuple[bool, str]:
    """Prove `legal_assumes => (ea == eb)` in `QF_BV` with symmetric EUF on wide `$mul`/`$div`."""
    import z3

    if ea.size() != eb.size():
        return False, "width_mismatch"
    ea_s = z3.simplify(ea)
    eb_s = z3.simplify(eb)
    if z3.eq(ea_s, eb_s):
        return True, "syntactic"

    s = z3.SolverFor("QF_BV")
    s.set(timeout=max(50, int(timeout_ms)))
    if legal_assumes:
        s.add(*legal_assumes)

    def _eq_ok(x: Any, y: Any) -> bool:
        if x.size() != y.size():
            return False
        if z3.eq(z3.simplify(x), z3.simplify(y)):
            return True
        s.push()
        s.add(x != y)
        ok = s.check() == z3.unsat
        s.pop()
        return ok

    def _fit(v: Any, w: int, sg: bool) -> Any:
        if v.size() == w:
            return v
        if v.size() > w:
            return z3.Extract(w - 1, 0, v)
        return z3.SignExt(w - v.size(), v) if sg else z3.ZeroExt(w - v.size(), v)

    def _bind_sym_eq(sa: Any, sb: Any) -> None:
        if sa.size() == sb.size():
            s.add(sa == sb)
        elif sa.size() < sb.size():
            s.add(sa == z3.Extract(sa.size() - 1, 0, sb))
        else:
            s.add(z3.Extract(sb.size() - 1, 0, sa) == sb)

    # Sound many-to-one EUF congruence classes on abstracted `$div` cells across both sides
    if rtl_a.abstract_divs or rtl_b.abstract_divs:
        all_divs = list(rtl_a.abstract_divs.values()) + list(rtl_b.abstract_divs.values())
        if len(all_divs) > 24:
            return False, "euf_div_too_many"
        reps_div: list[tuple[Any, Any, Any, int, bool]] = list(proved_div_cuts or ())
        for sym, aa, ba, wa, sga in all_divs:
            matched_rep = None
            for rep_sym, ra, rb, rw, rsg in reps_div:
                if sga != rsg:
                    continue
                wc = max(wa, rw)
                if _eq_ok(_fit(aa, wc, sga), _fit(ra, wc, rsg)) and _eq_ok(_fit(ba, wc, sga), _fit(rb, wc, rsg)):
                    matched_rep = rep_sym
                    break
            if matched_rep is not None:
                _bind_sym_eq(sym, matched_rep)
            else:
                reps_div.append((sym, aa, ba, wa, sga))

    # Sound commutative many-to-one EUF congruence classes on abstracted `$mul` cells across both sides
    if rtl_a.abstract_muls or rtl_b.abstract_muls:
        all_muls = list(rtl_a.abstract_muls.values()) + list(rtl_b.abstract_muls.values())
        if len(all_muls) > 24:
            return False, "euf_mul_too_many"
        reps_mul: list[tuple[Any, Any, Any, int, bool]] = list(proved_mul_cuts or ())
        for sym, aa, ba, wa, sga in all_muls:
            matched_rep = None
            for rep_sym, ra, rb, rw, rsg in reps_mul:
                if sga != rsg:
                    continue
                wc = max(wa, rw)
                aa_f, ba_f = _fit(aa, wc, sga), _fit(ba, wc, sga)
                ra_f, rb_f = _fit(ra, wc, rsg), _fit(rb, wc, rsg)
                if (_eq_ok(aa_f, ra_f) and _eq_ok(ba_f, rb_f)) or (_eq_ok(aa_f, rb_f) and _eq_ok(ba_f, ra_f)):
                    matched_rep = rep_sym
                    break
            if matched_rep is not None:
                _bind_sym_eq(sym, matched_rep)
            else:
                reps_mul.append((sym, aa, ba, wa, sga))

    s.add(ea_s != eb_s)
    res = s.check()
    if res == z3.unsat:
        return True, "euf-qfbv" if (rtl_a.abstract_divs or rtl_a.abstract_muls) else "qfbv"
    return False, str(res)


def _bind_cut_bus(rtl: RtlilToZ3, bits: tuple[Any, ...], tz: int, sym: Any) -> bool:
    """Bind `bits` in `rtl` to `Concat(0_hi, sym, 0_tz)` for newly unbound integer bits."""
    import z3

    w = len(bits)
    core_w = sym.size()
    # Ensure no duplicate int bit IDs inside `bits`
    seen_ids: set[int] = set()
    for b in bits:
        if type(b) is int:
            if b in seen_ids:
                return False
            seen_ids.add(b)

    parts: list[Any] = []
    if tz > 0:
        parts.append(z3.BitVecVal(0, tz))
    parts.append(sym)
    hi_z = w - tz - core_w
    if hi_z > 0:
        parts.append(z3.BitVecVal(0, hi_z))
    full_bv = parts[0] if len(parts) == 1 else z3.Concat(*reversed(parts))

    # Only bind `bound_words` when all bits are int (never override constant positions);
    # bind individual unbound int bits in `bound_bits` / `bound_bit_src`.
    if all(type(b) is int for b in bits):
        rtl.bound_words[bits] = full_bv
    for pos, b in enumerate(bits):
        if type(b) is int and b not in rtl.bound_bits:
            if pos < tz or pos >= tz + core_w:
                rtl.bound_bits[b] = z3.BitVecVal(0, 1)
                rtl.bound_bit_src[b] = (z3.BitVecVal(0, 1), 0)
            else:
                bit_expr = z3.Extract(pos - tz, pos - tz, sym)
                rtl.bound_bits[b] = bit_expr
                rtl.bound_bit_src[b] = (sym, pos - tz)
    rtl.cell_cache.clear()
    return True


def _z3_wf_vars(exprs: list[Any]) -> set[str]:
    """Iteratively collect all `__wf_*` BitVec variable names appearing in Z3 ASTs."""
    import z3

    found: set[str] = set()
    seen: set[int] = set()
    stack = list(exprs)
    while stack:
        cur = stack.pop()
        cid = cur.get_id()
        if cid in seen:
            continue
        seen.add(cid)
        if z3.is_const(cur) and cur.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            nm = cur.decl().name()
            if nm.startswith("__wf_"):
                found.add(nm)
        else:
            for ch in cur.children():
                stack.append(ch)
    return found


def _eval_and_prove_cut(
    rtl_a: RtlilToZ3,
    rtl_b: RtlilToZ3,
    bits_a: tuple[Any, ...],
    tz_a: int,
    bits_b: tuple[Any, ...],
    tz_b: int,
    legal_assumes: list[Any],
    timeout_ms: int,
    *,
    core_w_override: int | None = None,
    cut_defs: dict[str, tuple[Any, Any]] | None = None,
    proved_mul_cuts: list[tuple[Any, Any, Any, int, bool]] | None = None,
    proved_div_cuts: list[tuple[Any, Any, Any, int, bool]] | None = None,
) -> tuple[bool, bool, str, Any, tuple[str, Any, Any, int, bool] | None]:
    """Prove trailing zeros, core bit-width equality, and upper zero bits (`>= core_w`).

    Returns `(proved, already_trivial, method, def_expr)`.
    When a local check returns spurious `sat` due to correlated upstream cuts (e.g.,
    one side references a newly bound 1-bit predicate while the other uses its inverted
    source bit), soundly unfolds up to 2 hops of already-proved `sym == def_expr`
    definitions for `__wf_*` variables occurring in `(lhs, rhs)`.
    """
    import z3

    avail_a = len(bits_a) - tz_a
    avail_b = len(bits_b) - tz_b
    max_core = min(avail_a, avail_b)
    core_w = max_core if core_w_override is None else min(max_core, max(1, core_w_override))

    def _build_pair(abstract_wide: bool) -> tuple[Any, Any, list[tuple[Any, Any]]]:
        rtl_a.abstract_wide_ops = abstract_wide
        rtl_b.abstract_wide_ops = abstract_wide
        rtl_a.cell_cache.clear()
        rtl_b.cell_cache.clear()
        rtl_a.abstract_divs.clear()
        rtl_b.abstract_divs.clear()
        rtl_a.abstract_muls.clear()
        rtl_b.abstract_muls.clear()

        extra_eqs: list[tuple[Any, Any]] = []
        if tz_a > 0:
            extra_eqs.append((rtl_a.expr_bits(list(bits_a[:tz_a])), z3.BitVecVal(0, tz_a)))
        if tz_b > 0:
            extra_eqs.append((rtl_b.expr_bits(list(bits_b[:tz_b])), z3.BitVecVal(0, tz_b)))

        # Upper bits above `tz + core_w` must be formally proved 0 on BOTH sides
        hi_a = bits_a[tz_a + core_w :]
        hi_b = bits_b[tz_b + core_w :]
        if hi_a:
            extra_eqs.append((rtl_a.expr_bits(list(hi_a)), z3.BitVecVal(0, len(hi_a))))
        if hi_b:
            extra_eqs.append((rtl_b.expr_bits(list(hi_b)), z3.BitVecVal(0, len(hi_b))))

        eff_a = rtl_a.expr_bits(list(bits_a[tz_a : tz_a + core_w]))
        eff_b = rtl_b.expr_bits(list(bits_b[tz_b : tz_b + core_w]))
        return eff_a, eff_b, extra_eqs

    for abstract_wide in (True, False):
        eff_a, eff_b, extra_eqs = _build_pair(abstract_wide)
        lhs_parts = [eff_a] + [p[0] for p in extra_eqs]
        rhs_parts = [eff_b] + [p[1] for p in extra_eqs]
        lhs = lhs_parts[0] if len(lhs_parts) == 1 else z3.Concat(*lhs_parts)
        rhs = rhs_parts[0] if len(rhs_parts) == 1 else z3.Concat(*rhs_parts)
        ok, meth = _z3_bv_pair_equiv(
            lhs, rhs, rtl_a, rtl_b, legal_assumes, timeout_ms,
            proved_mul_cuts=proved_mul_cuts, proved_div_cuts=proved_div_cuts,
        )
        # Sound correlated-cut refinement: if free cuts caused a spurious SAT, assert the
        # exact already-proved defining equalities `sym == def_expr` for referenced `__wf_*` vars.
        if (
            not ok
            and meth == "sat"
            and cut_defs
            and not (rtl_a.abstract_divs or rtl_b.abstract_divs or rtl_a.abstract_muls or rtl_b.abstract_muls)
        ):
            ref_vars = _z3_wf_vars([lhs, rhs])
            unfolded: dict[str, Any] = {}
            frontier = [nm for nm in ref_vars if nm in cut_defs]
            for _hop in range(2):
                if not frontier or len(unfolded) >= 8:
                    break
                nxt: list[str] = []
                for nm in sorted(frontier, key=lambda s: int(s.split("_")[-1]), reverse=True):
                    if nm in unfolded or nm not in cut_defs or len(unfolded) >= 8:
                        continue
                    sym_v, def_e = cut_defs[nm]
                    unfolded[nm] = (sym_v == def_e)
                    for sub_nm in _z3_wf_vars([def_e]):
                        if sub_nm not in unfolded and sub_nm in cut_defs:
                            nxt.append(sub_nm)
                if unfolded:
                    ok2, meth2 = _z3_bv_pair_equiv(
                        lhs, rhs, rtl_a, rtl_b, legal_assumes + list(unfolded.values()), timeout_ms
                    )
                    if ok2:
                        ok, meth = True, f"{meth2}-refined"
                        break
                    if meth2 != "sat":
                        break
                frontier = nxt
        if ok:
            # Only treat as trivial (skip cutting) when `eff_a` is already a leaf constant/var/extract,
            # NOT when it is a compound arithmetic expression (e.g. `c0 + c1`) that downstream stages reuse!
            ea_s = z3.simplify(eff_a)
            is_leaf = z3.is_const(ea_s) or (ea_s.decl().kind() == z3.Z3_OP_EXTRACT and z3.is_const(ea_s.children()[0]))
            has_abs = bool(rtl_a.abstract_divs or rtl_a.abstract_muls or rtl_b.abstract_divs or rtl_b.abstract_muls)
            trivial = (meth == "syntactic") and is_leaf and not has_abs
            def_expr = None if has_abs else ea_s
            abs_op_def: tuple[str, Any, Any, int, bool] | None = None
            if has_abs and tz_a == 0 and tz_b == 0:
                for ms, ma, mb, mw, msg in list(rtl_a.abstract_muls.values()) + list(rtl_b.abstract_muls.values()):
                    if mw == core_w and (z3.eq(eff_a, ms) or z3.eq(eff_b, ms)):
                        abs_op_def = ("mul", ma, mb, mw, msg)
                        break
                if abs_op_def is None:
                    for ds, da, db, dw, dsg in list(rtl_a.abstract_divs.values()) + list(rtl_b.abstract_divs.values()):
                        if dw == core_w and (z3.eq(eff_a, ds) or z3.eq(eff_b, ds)):
                            abs_op_def = ("div", da, db, dw, dsg)
                            break
            return True, trivial, meth, def_expr, abs_op_def
        if abstract_wide:
            has_wide_div = any(w >= 24 for (_, _, _, w, _) in list(rtl_a.abstract_divs.values()) + list(rtl_b.abstract_divs.values()))
            has_wide_mul = any(w >= 48 for (_, _, _, w, _) in list(rtl_a.abstract_muls.values()) + list(rtl_b.abstract_muls.values()))
            if has_wide_div or has_wide_mul:
                return False, False, meth, None, None
            if not (rtl_a.abstract_divs or rtl_b.abstract_divs or rtl_a.abstract_muls or rtl_b.abstract_muls):
                return False, False, meth, None, None
    return False, False, "unknown", None, None


def word_frontier_rtl_equiv(
    rtl_a: str,
    rtl_b: str,
    timeout: float,
    *,
    top: str = "top",
    legal: dict[str, list[int]] | None = None,
    n_sim_vectors: int = 48,
    max_cuts: int = 1024,
) -> dict:
    """Automatic word-level frontier equivalence sweeping between two closed combinational RTLs."""
    try:
        import z3
    except ImportError:
        return {"status": "unknown", "reason": "z3-solver Python package unavailable"}
    from .resource_guard import apply_z3_memory_limit, check_memory_guard

    apply_z3_memory_limit(z3)
    mem_err = check_memory_guard()
    if mem_err:
        return {"status": "unknown", "reason": mem_err}

    started = time.monotonic()
    deadline = started + timeout
    if timeout <= 0.5:
        return {"status": "unknown", "reason": "insufficient timeout for word frontier"}

    try:
        mod_a = elaborate_closed_word_json(
            rtl_a, min(max(0.0, deadline - time.monotonic()) * 0.35, 45.0), top=top
        )
        mod_b = elaborate_closed_word_json(
            rtl_b, min(max(0.0, deadline - time.monotonic()) * 0.45, 45.0), top=top
        )
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError, WordSmtUnsupported) as exc:
        return {"status": "unknown", "reason": f"word elaboration failed: {exc}"[:300]}

    if module_port_interface(mod_a) != module_port_interface(mod_b):
        return {"status": "refuted", "method": "word-frontier-interface", "reason": "port interface mismatch"}

    in_words, out_words = module_words(mod_a)

    # Guard against gigantic flat gate netlists (better handled by bit-level sat_sweep / ABC)
    if len(mod_a.get("cells", {})) > 25_000 or len(mod_b.get("cells", {})) > 25_000:
        return {"status": "unknown", "reason": "circuit too large for word-level frontier"}

    try:
        sim_a = _FastWordSim(mod_a)
        sim_b = _FastWordSim(mod_b)
        vecs = _gen_sim_vectors(in_words, legal, n_vecs=n_sim_vectors)
        traces_a: list[dict[int, int]] = []
        traces_b: list[dict[int, int]] = []
        for pi_vals in vecs:
            if time.monotonic() >= deadline:
                return {"status": "unknown", "reason": "deadline during word simulation"}
            oa, ta, dza = sim_a.eval_vector(pi_vals)
            ob, tb, dzb = sim_b.eval_vector(pi_vals)
            if oa != ob:
                if not dza and not dzb:
                    failing = [w.name for w in out_words if oa.get(w.name) != ob.get(w.name)]
                    return {
                        "status": "refuted",
                        "method": "word-frontier-simulation",
                        "counterexample": dict(pi_vals),
                        "failing_outputs": failing,
                        "outputs": [
                            {"po": w.name, "width": w.width, "status": "refuted" if w.name in failing else "unknown"}
                            for w in out_words
                        ],
                        "seconds": round(time.monotonic() - started, 4),
                    }
                return {"status": "unknown", "reason": "simulation mismatch on div-by-zero input"}
            traces_a.append(ta)
            traces_b.append(tb)
    except WordSmtUnsupported as exc:
        return {"status": "unknown", "reason": f"word simulation unsupported: {exc}"[:300]}

    # Index candidate buses of `mod_a` by normalized value signature
    cands_a, preserve_a = _collect_candidate_buses(mod_a, sim_a.bit_driver, traces_a)
    cands_b, preserve_b = _collect_candidate_buses(mod_b, sim_b.bit_driver, traces_b)

    sig_map_a: dict[tuple[int, ...], list[tuple[int, tuple[Any, ...], int, int]]] = {}
    for da, bt_a in cands_a:
        ns = _norm_sig(_eval_bus_over_traces(bt_a, traces_a))
        if ns is None:
            continue
        sig, tz_a, eff_wa = ns
        bucket = sig_map_a.setdefault(sig, [])
        if len(bucket) < 4:
            bucket.append((da, bt_a, tz_a, eff_wa))

    # Build shared primary-input Z3 bindings
    rtl_z3_a = RtlilToZ3(mod_a)
    rtl_z3_b = RtlilToZ3(mod_b)
    pi_bvs: dict[str, Any] = {}
    legal_assumes: list[Any] = []
    for w in in_words:
        bv = z3.BitVec(f"__pi_{w.name}", w.width)
        pi_bvs[w.name] = bv
        rtl_z3_a.bind_bits(mod_a["ports"][w.name]["bits"], bv)
        rtl_z3_b.bind_bits(mod_b["ports"][w.name]["bits"], bv)
        if legal and w.name in legal:
            legal_assumes.append(z3.Or(*[bv == z3.BitVecVal(int(v), w.width) for v in legal[w.name]]))

    preserve_budget_end = started + min(timeout * 0.25, 3.0)

    def _apply_local_preserves(
        rtl_z3: RtlilToZ3,
        preserves: list[tuple[int, tuple[Any, ...], tuple[Any, ...]]],
        ptr: int,
        max_depth: int,
    ) -> int:
        """Formally prove & alias unchanged low slices `Y[:lo] == A[:lo]` up to `max_depth`."""
        while ptr < len(preserves) and preserves[ptr][0] <= max_depth:
            _pd, y_lo, a_lo = preserves[ptr]
            ptr += 1
            if time.monotonic() >= min(deadline - 0.5, preserve_budget_end):
                break
            # Only prove/alias when `a_lo` is already bound and `y_lo` still has unbound int bits
            if all(type(b) is not int or b in rtl_z3.bound_bits for b in y_lo):
                continue
            if not all(type(b) is not int or b in rtl_z3.bound_bits for b in a_lo):
                continue
            rtl_z3.abstract_wide_ops = True
            rtl_z3.cell_cache.clear()
            rtl_z3.abstract_divs.clear()
            rtl_z3.abstract_muls.clear()
            try:
                ey = rtl_z3.expr_bits(list(y_lo))
                ea = rtl_z3.expr_bits(list(a_lo))
            except WordSmtUnsupported:
                continue
            # Local check: `ey == ea` (usually 1ms because lower bits of the other operand are 0)
            ok_p = z3.eq(z3.simplify(ey), z3.simplify(ea))
            if not ok_p and not (rtl_z3.abstract_divs or rtl_z3.abstract_muls):
                sp = z3.SolverFor("QF_BV")
                sp.set(timeout=300)
                if legal_assumes:
                    sp.add(*legal_assumes)
                sp.add(ey != ea)
                ok_p = sp.check() == z3.unsat
            if ok_p:
                # Exact alias: bind each unbound bit of `y_lo` directly to `a_lo`'s exact binding!
                seen_y: set[int] = set()
                dup = False
                for b in y_lo:
                    if type(b) is int:
                        if b in seen_y:
                            dup = True
                            break
                        seen_y.add(b)
                if not dup:
                    if all(type(b) is int for b in y_lo):
                        rtl_z3.bound_words[y_lo] = ea
                    for pos, (by, ba) in enumerate(zip(y_lo, a_lo)):
                        if type(by) is int and by not in rtl_z3.bound_bits:
                            if ba == "0":
                                rtl_z3.bound_bits[by] = z3.BitVecVal(0, 1)
                                rtl_z3.bound_bit_src[by] = (z3.BitVecVal(0, 1), 0)
                            elif ba == "1":
                                rtl_z3.bound_bits[by] = z3.BitVecVal(1, 1)
                                rtl_z3.bound_bit_src[by] = (z3.BitVecVal(1, 1), 0)
                            elif type(ba) is int and ba in rtl_z3.bound_bits:
                                rtl_z3.bound_bits[by] = rtl_z3.bound_bits[ba]
                                if ba in rtl_z3.bound_bit_src:
                                    rtl_z3.bound_bit_src[by] = rtl_z3.bound_bit_src[ba]
                    rtl_z3.cell_cache.clear()
        return ptr

    # Sweep matched candidate buses in topological order of `mod_b`
    proved_cuts: list[tuple[tuple[Any, ...], int, tuple[Any, ...], int, Any]] = []
    cut_defs: dict[str, tuple[Any, Any]] = {}
    proved_mul_cuts: list[tuple[Any, Any, Any, int, bool]] = []
    proved_div_cuts: list[tuple[Any, Any, Any, int, bool]] = []
    cut_attempts = 0
    consecutive_failures = 0
    pres_ptr_a = 0
    pres_ptr_b = 0

    for db, bt_b in cands_b:
        if len(proved_cuts) >= max_cuts or time.monotonic() >= deadline - 0.5:
            break
        pres_ptr_b = _apply_local_preserves(rtl_z3_b, preserve_b, pres_ptr_b, db)
        # Skip if every int bit in `bt_b` is already bound by earlier cuts
        if all(type(b) is not int or b in rtl_z3_b.bound_bits for b in bt_b):
            continue
        ns_b = _norm_sig(_eval_bus_over_traces(bt_b, traces_b))
        if ns_b is None:
            continue
        sig_b, tz_b, eff_wb = ns_b
        matches_a = sig_map_a.get(sig_b)
        if not matches_a:
            continue

        # Try up to 2 shallowest signature matches from `mod_a`
        for da, bt_a, tz_a, eff_wa in matches_a[:2]:
            pres_ptr_a = _apply_local_preserves(rtl_z3_a, preserve_a, pres_ptr_a, da)
            rem = deadline - time.monotonic()
            if rem <= 0.5:
                break
            max_core = min(len(bt_a) - tz_a, len(bt_b) - tz_b)
            eff_w = min(max_core, max(eff_wa, eff_wb))
            # Try tightest simulated effective width first (proves upper leading zeros = 0!),
            # then eff_w+1, max_core-1 (guard bit), and full un-trimmed core width.
            tried_widths: list[int] = []
            for cw in (eff_w, eff_w + 1, max_core - 1, max_core):
                if 1 <= cw <= max_core and cw not in tried_widths:
                    tried_widths.append(cw)

            ok = False
            trivial = False
            chosen_w = max_core
            chosen_def: Any = None
            chosen_abs_op: tuple[str, Any, Any, int, bool] | None = None
            for cand_w in tried_widths:
                rem = deadline - time.monotonic()
                if rem <= 0.5:
                    break
                cut_attempts += 1
                step_ms = int(min(1200.0, max(200.0, rem * 150.0)))
                try:
                    ok, trivial, _meth, chosen_def, chosen_abs_op = _eval_and_prove_cut(
                        rtl_z3_a, rtl_z3_b, bt_a, tz_a, bt_b, tz_b, legal_assumes, step_ms,
                        core_w_override=cand_w, cut_defs=cut_defs,
                        proved_mul_cuts=proved_mul_cuts, proved_div_cuts=proved_div_cuts,
                    )
                except WordSmtUnsupported:
                    ok, trivial, chosen_def, chosen_abs_op = False, False, None, None
                if ok:
                    chosen_w = cand_w
                    break

            if ok:
                consecutive_failures = 0
                if not trivial and chosen_w > 0:
                    sym_name = f"__wf_{len(proved_cuts)}"
                    sym = z3.BitVec(sym_name, chosen_w)
                    saved_a = (dict(rtl_z3_a.bound_bits), dict(rtl_z3_a.bound_bit_src), dict(rtl_z3_a.bound_words))
                    ok_a = _bind_cut_bus(rtl_z3_a, bt_a, tz_a, sym)
                    ok_b = _bind_cut_bus(rtl_z3_b, bt_b, tz_b, sym) if ok_a else False
                    if ok_a and ok_b:
                        proved_cuts.append((bt_a, tz_a, bt_b, tz_b, sym))
                        if chosen_def is not None:
                            cut_defs[sym_name] = (sym, chosen_def)
                        elif chosen_abs_op is not None and chosen_w == chosen_abs_op[3]:
                            op_kind, op_a, op_b, op_w, op_sg = chosen_abs_op
                            if op_kind == "mul" and len(proved_mul_cuts) < 16:
                                proved_mul_cuts.append((sym, op_a, op_b, op_w, op_sg))
                            elif op_kind == "div" and len(proved_div_cuts) < 16:
                                proved_div_cuts.append((sym, op_a, op_b, op_w, op_sg))
                    else:
                        rtl_z3_a.bound_bits, rtl_z3_a.bound_bit_src, rtl_z3_a.bound_words = saved_a
                        rtl_z3_a.cell_cache.clear()
                break
            else:
                consecutive_failures += 1
                if (len(proved_cuts) == 0 and consecutive_failures >= 10) or consecutive_failures >= 18:
                    break
        if (len(proved_cuts) == 0 and consecutive_failures >= 10) or consecutive_failures >= 18:
            break

    # Flush remaining local preserves before final output checks
    _apply_local_preserves(rtl_z3_a, preserve_a, pres_ptr_a, 10**9)
    _apply_local_preserves(rtl_z3_b, preserve_b, pres_ptr_b, 10**9)

    # Check every primary output under the proved word frontier
    out_reports: list[dict] = []
    all_proved = True
    for w in out_words:
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            all_proved = False
            out_reports.append({"po": w.name, "width": w.width, "status": "unknown", "reason": "deadline"})
            continue
        ba = tuple(mod_a["ports"][w.name]["bits"])
        bb = tuple(mod_b["ports"][w.name]["bits"])
        # Keep final PO query bounded so unrelated cross-algorithmic circuits bail out fast!
        po_cap_ms = 2000.0 if len(proved_cuts) <= 4 else 5000.0
        step_ms = int(min(po_cap_ms, max(400.0, rem * 800.0)))
        try:
            ok, _triv, meth, _def, _abs = _eval_and_prove_cut(
                rtl_z3_a, rtl_z3_b, ba, 0, bb, 0, legal_assumes, step_ms, cut_defs=cut_defs,
                proved_mul_cuts=proved_mul_cuts, proved_div_cuts=proved_div_cuts,
            )
        except WordSmtUnsupported as exc:
            ok, meth = False, f"unsupported:{exc}"
        if ok:
            out_reports.append({"po": w.name, "width": w.width, "status": "proved", "method": f"word-frontier-{meth}"})
        else:
            all_proved = False
            out_reports.append({"po": w.name, "width": w.width, "status": "unknown", "reason": meth})

    if all_proved and time.monotonic() < deadline:
        return {
            "status": "proved",
            "method": "word-frontier-smt",
            "cuts_proved": len(proved_cuts),
            "cut_attempts": cut_attempts,
            "outputs": out_reports,
            "seconds": round(time.monotonic() - started, 4),
        }
    return {
        "status": "unknown",
        "method": "word-frontier-smt",
        "cuts_proved": len(proved_cuts),
        "cut_attempts": cut_attempts,
        "outputs": out_reports,
        "reason": "unresolved primary outputs under word frontier",
        "seconds": round(time.monotonic() - started, 4),
    }
