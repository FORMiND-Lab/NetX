"""Closed, two-state combinational RTL text lowering for external candidates."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from .cec import YOSYS
from .power import CONSTANT_POWER_MAP
from netx.circuit.aiger import parse_aiger
from netx.contracts.strategy import (
    MAX_RTL_SOURCE_BYTES as MAX_SOURCE_BYTES,
    _SAFE_RTL_FUNCTIONS as _SAFE_FUNCTIONS,
    validate_rtl_text as validate_text,
)


def _primitive_keywords(text):
    # Some published netlists spell builtin primitives in uppercase, with
    # variable arity. Give those explicit case-insensitive primitive semantics.
    pattern = r'(^|;)(\s*)(AND|OR|XOR|XNOR|NAND|NOR|NOT|BUF)(?=\s*(?:[\\\w$]+\s*)?\()'
    kinds = []
    def lower(match):
        kinds.append(match[3])
        return match[1] + match[2] + match[3].lower()
    return re.sub(pattern, lower, text, flags=re.M), sorted(set(kinds))


# Sound, width-exact techmap for 1-bit-output unsigned constant right shifts (`CONST >> sel`),
# collapsing wide LUT/ROM bit-planes directly into `$bmux` instead of N-bit barrel shifters.
# IEEE 1364 `$shr` is zero-extended for all `B >= A_WIDTH`, matching zero-padded `PAD`.
CONSTANT_SHR_BMUX_MAP = r"""
(* techmap_celltype = "$shr" *)
module _const_shr_1bit (A, B, Y);
  parameter A_SIGNED = 0;
  parameter B_SIGNED = 0;
  parameter A_WIDTH = 1;
  parameter B_WIDTH = 1;
  parameter Y_WIDTH = 1;
  input [A_WIDTH-1:0] A;
  input [B_WIDTH-1:0] B;
  output [Y_WIDTH-1:0] Y;
  parameter _TECHMAP_CONSTMSK_A_ = 0;
  generate
    if (Y_WIDTH == 1 && !A_SIGNED && !B_SIGNED && &_TECHMAP_CONSTMSK_A_ && B_WIDTH >= 2 && B_WIDTH <= 12 && A_WIDTH <= (1 << B_WIDTH)) begin
      wire [(1<<B_WIDTH)-1:0] PAD = A;
      \$bmux #(.WIDTH(1), .S_WIDTH(B_WIDTH)) _TECHMAP_REPLACE_ (.A(PAD), .S(B), .Y(Y));
    end else begin
      wire _TECHMAP_FAIL_ = 1;
    end
  endgenerate
endmodule
"""
# Exact ripple-carry lowering for Yosys `$alu` (used by `$add`/`$sub`/`$neg`/`$lt`/`$le`/`$gt`/`$ge`).
# Avoids Yosys's default `_90_lcu_brent_kung` (`_TECHMAP_DO_ = "proc; opt -fast"` per adder width),
# cutting lowering time >4x and AIG gate count ~36% on wide arithmetic while remaining bit-exact.
# This changes only the verification lowering, never the submitted source RTL or operator cost.
FAST_ALU_MAP = r"""
(* techmap_celltype = "$alu" *)
module _netx_ripple_alu (A, B, CI, BI, X, Y, CO);
  parameter A_SIGNED = 0;
  parameter B_SIGNED = 0;
  parameter A_WIDTH = 1;
  parameter B_WIDTH = 1;
  parameter Y_WIDTH = 1;
  (* force_downto *) input [A_WIDTH-1:0] A;
  (* force_downto *) input [B_WIDTH-1:0] B;
  (* force_downto *) output [Y_WIDTH-1:0] X, Y;
  input CI, BI;
  (* force_downto *) output [Y_WIDTH-1:0] CO;
  (* force_downto *) wire [Y_WIDTH-1:0] A_buf, B_buf;
  \$pos #(.A_SIGNED(A_SIGNED), .A_WIDTH(A_WIDTH), .Y_WIDTH(Y_WIDTH)) A_conv (.A(A), .Y(A_buf));
  \$pos #(.A_SIGNED(B_SIGNED), .A_WIDTH(B_WIDTH), .Y_WIDTH(Y_WIDTH)) B_conv (.A(B), .Y(B_buf));
  (* force_downto *) wire [Y_WIDTH-1:0] BB = BI ? ~B_buf : B_buf;
  (* force_downto *) wire [Y_WIDTH-1:0] P = A_buf ^ BB;
  (* force_downto *) wire [Y_WIDTH-1:0] G = A_buf & BB;
  (* force_downto *) wire [Y_WIDTH-1:0] C;
  generate
    if (Y_WIDTH == 1) begin : g1
      assign C = CI;
    end else begin : gn
      assign C = {CO[Y_WIDTH-2:0], CI};
    end
  endgenerate
  assign CO = G | (P & C);
  assign X = P;
  assign Y = P ^ C;
endmodule
"""
_RTL_AIG_CACHE_VER = "rtl-aig-v8"
# Exact Yosys `proc` sequence omitting `proc_rom` (so pure combinational `always @* case`
# LUTs remain combinational `$pmux` cells instead of `$mem_v2`). Keeping `proc_rmdead`
# lets Yosys prove exhaustive `2^W`-arm `case` statements have no implicit latch hold
# path without requiring an unreachable `default:`; `opt_merge; opt_muxtree` deduplicates
# identical nested branch comparators and eliminates provably unreachable `'x'` mux arms
# without running `opt_clean` (so unused `'x'` wires and driver conflicts remain visible).
# `_is_exhaustive_pmux_default` and `_is_guarded_dead_mux_default` verify any remaining
# unreachable default arms mathematically. All stateful/latch/memory passes (`proc_init`,
# `proc_arst`, `proc_dlatch`, `proc_dff`, `proc_memwr`) and `opt_expr -keepdc` remain
# intact so real state and real `'x'`/`'z'` fail closed.
_COMB_PROC = (
    'proc_clean; proc_rmdead; proc_prune; proc_init; proc_arst; proc_mux; '
    'proc_dlatch; proc_dff; proc_memwr; proc_clean; opt_expr -keepdc'
)
# Fallback Stage-1 proc sequence used ONLY when nested combinational `always @*` blocks leave
# unreachable `$procmux` `'x'` defaults; `opt_muxtree` eliminates unreachable mux tree branches
# without `opt_clean` (so real latches, unused `'x'` wires, and driver conflicts still fail closed).
_COMB_PROC_MUXTREE = (
    'proc_clean; proc_rmdead; proc_prune; proc_init; proc_arst; proc_mux; '
    'proc_dlatch; proc_dff; proc_memwr; proc_clean; opt_muxtree; opt_expr -keepdc'
)


_COMBINATIONAL = {'$pos','$not','$neg','$and','$or','$xor','$xnor','$reduce_and','$reduce_or','$reduce_xor','$reduce_xnor','$reduce_bool','$logic_not','$logic_and','$logic_or','$shl','$shr','$sshl','$sshr','$shift','$shiftx','$lt','$le','$eq','$ne','$eqx','$nex','$ge','$gt','$add','$sub','$mul','$div','$mod','$divfloor','$modfloor','$pow','$mux','$pmux','$bmux','$demux','$bwmux','$lut','$sop','$concat','$slice','$fa','$lcu','$alu','$macc','$macc_v2'}
_PRIMITIVES = {'$_AND_', '$_OR_', '$_XOR_', '$_XNOR_', '$_NOT_', '$_BUF_', '$_NAND_', '$_NOR_', '$_MUX_', '$_NMUX_', '$_ANDNOT_', '$_ORNOT_'}
_PRIMITIVE_FAST_CELLS = _PRIMITIVES | {'$and', '$or', '$xor', '$xnor', '$not', '$pos', '$mux'}
# Stage-1 cells that are mathematically total over 2-state inputs and cannot introduce `'x'`/`'z'`
# during Stage-2 `wreduce`/`peepopt`/`techmap`/`opt_expr` lowering (excludes division, modulo,
# power, variable-signed shifts, and case-equality `$eqx`/`$nex`).
_STAGE2_TOTAL_SAFE_CELLS = (_COMBINATIONAL | _PRIMITIVES) - {
    '$div', '$mod', '$divfloor', '$modfloor', '$pow', '$shift', '$shiftx', '$eqx', '$nex',
}
_FOUR_STATE_LIT_RE = re.compile(r"'\s*[xXzZ?]|'\s*[sS]?\s*[bBoOdDhH]\s*[0-9a-fA-F_]*[xXzZ?]")
_PRIMITIVE_UNSAFE_KW_RE = re.compile(
    r"\b(?:always|always_comb|always_ff|always_latch|initial|function|task|inout|"
    r"tri|tri0|tri1|wand|wor|bufif0|bufif1|notif0|notif1|pmos|nmos|cmos|tran|"
    r"supply0|supply1|pullup|pulldown|blackbox|whitebox|specify|defparam|"
    r"parameter|localparam|generate|for|if|case|casex|casez|reg|logic)\b"
)
_EMPTY_PORT_CONN_RE = re.compile(r",\s*[),]")
_TOTAL_WORD_CELLS = {
    '$pos', '$neg', '$not', '$add', '$sub', '$mul',
    '$shl', '$shr', '$sshr', '$and', '$mux',
}


class WordClosureUnsupported(ValueError):
    """The design needs the full mapped closure check."""



def _is_exhaustive_pmux_default(module: dict, cell: dict, bit_drivers: dict[int, dict]) -> bool:
    """Prove mathematically that a `$pmux` cell's default `A` port is unreachable in 2-state logic.

    Yosys elaborates dynamic in-bounds unpacked array indexing (e.g. `rom[sel]` where `rom`
    has `2^W` entries and `sel` is `W` bits wide) into a `$pmux` with `2^W` `$eq(sel, c)`
    arms on `S` and an unreachable `'x'` fallback on `A`. We accept this ONLY when:
      1. `len(S) == 2^W` for `1 <= W <= 12`, with every bit of `S` a unique driven net ID;
      2. every `s_i` is driven by a `$eq` cell of equal signedness and width `W` comparing
         the exact same `W`-bit 2-state vector `sel` against a distinct `W`-bit constant `c_i`;
      3. `{c_0, ..., c_{2^W-1}} == {0, ..., 2^W - 1}` (complete 2-state tautology `|S == 1'b1`).
    Out-of-bounds array accesses (`len(S) < 2^W`), incomplete `case` statements, and any
    `'x'`/`'z'` on `B`, `S`, `$mux`, or wires still fail closed.
    """
    if cell.get('type') != '$pmux':
        return False
    conns = cell.get('connections', {})
    s_bits = conns.get('S', [])
    b_bits = conns.get('B', [])
    n_arms = len(s_bits)
    if n_arms < 2 or (n_arms & (n_arms - 1)) != 0 or n_arms > (1 << 12):
        return False
    width = n_arms.bit_length() - 1
    if any(type(bit) is not int and bit not in ('0', '1') for bit in b_bits):
        return False
    sel_vec = None
    sel_signed = None
    covered: set[int] = set()
    for sb in s_bits:
        if type(sb) is not int:
            return False
        drv = bit_drivers.get(sb)
        if drv is None:
            return False
        dtype = drv.get('type')
        dconns = drv.get('connections', {})
        if dconns.get('Y') != [sb]:
            return False
        params = drv.get('parameters', {})
        try:
            a_w = int(str(params.get('A_WIDTH', '0')), 2)
            y_w = int(str(params.get('Y_WIDTH', '0')), 2)
        except ValueError:
            return False
        if dtype == '$logic_not':
            if a_w != width or y_w != 1:
                return False
            var_bits = dconns.get('A', [])
            if len(var_bits) != width or any(type(bit) is not int and bit not in ('0', '1') for bit in var_bits):
                return False
            var_key = tuple(var_bits)
            if sel_vec is None:
                sel_vec = var_key
            elif var_key != sel_vec:
                return False
            covered.add(0)
            continue
        if dtype != '$eq':
            return False
        try:
            b_w = int(str(params.get('B_WIDTH', '0')), 2)
            a_s = int(str(params.get('A_SIGNED', '0')), 2)
            b_s = int(str(params.get('B_SIGNED', '0')), 2)
        except ValueError:
            return False
        if a_w != width or b_w != width or y_w != 1 or a_s != b_s:
            return False
        a_bits = dconns.get('A', [])
        b_eq_bits = dconns.get('B', [])
        if len(a_bits) != width or len(b_eq_bits) != width:
            return False
        a_const = all(bit in ('0', '1') for bit in a_bits)
        b_const = all(bit in ('0', '1') for bit in b_eq_bits)
        if a_const == b_const:
            return False
        var_bits, const_bits = (b_eq_bits, a_bits) if a_const else (a_bits, b_eq_bits)
        if any(type(bit) is not int and bit not in ('0', '1') for bit in var_bits):
            return False
        var_key = tuple(var_bits)
        if sel_vec is None:
            sel_vec = var_key
            sel_signed = a_s
        elif var_key != sel_vec or (sel_signed is not None and a_s != sel_signed):
            return False
        elif sel_signed is None:
            sel_signed = a_s
        val = 0
        for idx, bit in enumerate(const_bits):
            if bit == '1':
                val |= 1 << idx
        covered.add(val)
    return len(covered) == n_arms


_COMMUTATIVE_PRED_CELLS = frozenset({
    '$eq', '$ne', '$and', '$or', '$xor', '$xnor', '$logic_and', '$logic_or', '$add', '$mul',
})
_PURE_PRED_CELLS = frozenset({
    '$eq', '$ne', '$logic_not', '$logic_and', '$logic_or', '$not', '$and', '$or', '$xor', '$xnor',
    '$reduce_and', '$reduce_or', '$reduce_xor', '$reduce_xnor', '$reduce_bool', '$lt', '$le', '$gt', '$ge',
})


def _bits_structurally_equal(
    b1,
    b2,
    bit_drivers: dict[int, dict],
    *,
    depth: int = 0,
    max_depth: int = 4,
) -> bool:
    """Prove two 1-bit signals are identically equal over all 2-state inputs by bounded structural equality."""
    if b1 == b2:
        return True
    if depth >= max_depth or type(b1) is not int or type(b2) is not int:
        return False
    d1 = bit_drivers.get(b1)
    d2 = bit_drivers.get(b2)
    if d1 is None or d2 is None:
        return False
    t1 = d1.get('type')
    if t1 != d2.get('type') or t1 not in _PURE_PRED_CELLS:
        return False
    if d1.get('parameters') != d2.get('parameters'):
        return False
    c1 = d1.get('connections', {})
    c2 = d2.get('connections', {})
    if c1.get('Y') != [b1] or c2.get('Y') != [b2]:
        return False
    pdirs1 = d1.get('port_directions', {})
    if pdirs1 != d2.get('port_directions', {}):
        return False
    in_pins = sorted(p for p, pd in pdirs1.items() if pd == 'input')
    if not in_pins:
        return False
    for pin in in_pins:
        v1 = c1.get(pin, [])
        v2 = c2.get(pin, [])
        if len(v1) != len(v2):
            return False
        if any(type(x) is not int and x not in ('0', '1') for x in v1):
            return False
        if any(type(x) is not int and x not in ('0', '1') for x in v2):
            return False
    if t1 in _COMMUTATIVE_PRED_CELLS and in_pins == ['A', 'B']:
        a1, b1v = c1['A'], c1['B']
        a2, b2v = c2['A'], c2['B']
        if (
            all(_bits_structurally_equal(x, y, bit_drivers, depth=depth + 1, max_depth=max_depth) for x, y in zip(a1, a2))
            and all(_bits_structurally_equal(x, y, bit_drivers, depth=depth + 1, max_depth=max_depth) for x, y in zip(b1v, b2v))
        ):
            return True
        if len(a1) == len(b2v) and len(b1v) == len(a2):
            return (
                all(_bits_structurally_equal(x, y, bit_drivers, depth=depth + 1, max_depth=max_depth) for x, y in zip(a1, b2v))
                and all(_bits_structurally_equal(x, y, bit_drivers, depth=depth + 1, max_depth=max_depth) for x, y in zip(b1v, a2))
            )
        return False
    for pin in in_pins:
        if not all(
            _bits_structurally_equal(x, y, bit_drivers, depth=depth + 1, max_depth=max_depth)
            for x, y in zip(c1[pin], c2[pin])
        ):
            return False
    return True


def _is_guarded_dead_mux_default(
    cname: str,
    cell: dict,
    bit_drivers: dict[int, dict],
    bit_consumers: dict[int, list[tuple[str, dict, str, int]]],
    output_port_bits: set[int],
    *,
    max_depth: int = 6,
) -> bool:
    """Prove mathematically that a `$mux` cell's `A` port is unreachable in 2-state logic.

    Yosys `proc_mux` lowers nested `if`/`case` statements inside a `case`/`if` arm into an
    inner `$mux` with `A = W'bx` whose output `Y` flows through `0..max_depth` enclosing
    `$mux`/`$pmux` data inputs (`A`/`B`) before entering a `$mux`/`$pmux` `B` arm guarded
    by an identically equal select bit `g == S`. We accept this ONLY when EVERY consumer
    path from EVERY bit of `Y` reaches such a `B`-arm guard within `max_depth` hops, never
    reaching an output port, non-mux cell, select pin, unguarded wire, or cycle.
    """
    if cell.get('type') != '$mux':
        return False
    conns = cell.get('connections', {})
    s_bits = conns.get('S', [])
    b_bits = conns.get('B', [])
    y_bits = conns.get('Y', [])
    if len(s_bits) != 1 or type(s_bits[0]) is not int:
        return False
    if not y_bits or any(type(b) is not int for b in y_bits):
        return False
    if any(type(b) is not int and b not in ('0', '1') for b in b_bits):
        return False
    s_bit = s_bits[0]

    def _bit_guarded(cur_bit: int, depth: int, seen: frozenset[tuple[str, int]]) -> bool:
        if cur_bit in output_port_bits:
            return False
        uses = bit_consumers.get(cur_bit, [])
        if not uses:
            return False
        for cons_name, cons_cell, cons_pin, bit_pos in uses:
            if cons_name == cname:
                return False
            ctype = cons_cell.get('type')
            if ctype not in ('$mux', '$pmux') or cons_pin not in ('A', 'B'):
                return False
            cons_conns = cons_cell.get('connections', {})
            cons_s = cons_conns.get('S', [])
            if cons_pin == 'B':
                guard_bit = None
                if ctype == '$mux':
                    if len(cons_s) == 1:
                        guard_bit = cons_s[0]
                else:
                    try:
                        cw = int(str(cons_cell.get('parameters', {}).get('WIDTH', '0')), 2)
                    except ValueError:
                        cw = 0
                    if cw > 0:
                        arm_idx = bit_pos // cw
                        if 0 <= arm_idx < len(cons_s):
                            guard_bit = cons_s[arm_idx]
                if guard_bit is not None and _bits_structurally_equal(s_bit, guard_bit, bit_drivers):
                    continue
            # Not directly guarded at this hop: propagate through the enclosing mux's matching output bit.
            if depth >= max_depth:
                return False
            cons_y = cons_conns.get('Y', [])
            if not cons_y:
                return False
            out_idx = bit_pos % len(cons_y)
            next_bit = cons_y[out_idx]
            if type(next_bit) is not int:
                return False
            state_key = (cons_name, next_bit)
            if state_key in seen:
                return False
            if not _bit_guarded(next_bit, depth + 1, seen | {state_key}):
                return False
        return True

    return all(_bit_guarded(y_bit, 0, frozenset({(cname, y_bit)})) for y_bit in y_bits)


def _is_dead_yosys_func_wire(wname: str, wire: dict) -> bool:
    """Allow ephemeral Yosys `$func$` nosync local wires left behind after inlining.

    Pure combinational Verilog `function` calls lower cleanly into binary cells
    and ports, but Yosys can retain the inlined function's unreferenced `nosync`
    local/return wire symbols in Stage-1 `netnames` with `'x'` bits. Any real
    `'x'`/`'z'` reaching a port, live cell pin, or ordinary wire is still
    strictly rejected by `_binary()`.
    """
    if '$func$' not in wname:
        return False
    nosync = wire.get('attributes', {}).get('nosync')
    try:
        is_nosync = bool(int(str(nosync), 2)) if nosync is not None else False
    except ValueError:
        is_nosync = False
    if not is_nosync:
        return False
    bits = wire.get('bits', ())
    return bool(bits) and all(type(bit) is int or bit in ('x', '0', '1') for bit in bits)


def _binary(design, allowed, *, stage='elaborated', check_netnames=True, sanitize_dead_pmux_a=False):
    mutated = False
    for module in design['modules'].values():
        bad_cells = sorted({c['type'] for c in module['cells'].values() if c['type'] not in allowed})
        if bad_cells:
            hint = (
                ' (for combinational case/if blocks, assign a default value or add a default branch)'
                if any('latch' in ct for ct in bad_cells) else ''
            )
            raise ValueError(
                f'state, memory, formal cells or black boxes are unsupported (stage={stage}, cells={bad_cells[:6]}){hint}'
            )
        init_nets = [n for n, w in module['netnames'].items() if 'init' in w.get('attributes', {})]
        if init_nets:
            raise ValueError(f'initialized state is unsupported (stage={stage}, signals={init_nets[:6]})')
        bit_drivers: dict[int, dict] | None = None
        bit_consumers: dict[int, list[tuple[str, dict, str, int]]] | None = None
        output_port_bits: set[int] | None = None
        bad_signals: list[str] = []
        for pname, p in module['ports'].items():
            if any(type(bit) is not int and bit not in ('0', '1') for bit in p['bits']):
                bad_signals.append(f'port:{pname}')
        if check_netnames:
            for wname, w in module['netnames'].items():
                if any(type(bit) is not int and bit not in ('0', '1') for bit in w['bits']):
                    if stage == 'elaborated' and _is_dead_yosys_func_wire(wname, w):
                        continue
                    bad_signals.append(f'wire:{wname}')
        for cname, c in module['cells'].items():
            for pin, bits in c['connections'].items():
                if any(type(bit) is not int and bit not in ('0', '1') for bit in bits):
                    if stage == 'elaborated' and c['type'] in ('$pmux', '$mux') and pin == 'A':
                        if bit_drivers is None:
                            bit_drivers = {}
                            bit_consumers = {}
                            for cn_obj, cell_obj in module['cells'].items():
                                pdirs = cell_obj.get('port_directions', {})
                                for cpin, cbits in cell_obj['connections'].items():
                                    pdir = pdirs.get(cpin)
                                    if pdir == 'output':
                                        for cb in cbits:
                                            if type(cb) is int:
                                                bit_drivers[cb] = cell_obj
                                    elif pdir == 'input':
                                        for pos, cb in enumerate(cbits):
                                            if type(cb) is int:
                                                bit_consumers.setdefault(cb, []).append((cn_obj, cell_obj, cpin, pos))
                            output_port_bits = {
                                bit
                                for port_obj in module['ports'].values()
                                if port_obj.get('direction') != 'input'
                                for bit in port_obj.get('bits', ())
                                if type(bit) is int
                            }
                        if c['type'] == '$pmux' and _is_exhaustive_pmux_default(module, c, bit_drivers):
                            if sanitize_dead_pmux_a:
                                c['connections']['A'] = ['0' for _ in bits]
                                mutated = True
                            continue
                        if c['type'] == '$mux' and _is_guarded_dead_mux_default(
                            cname, c, bit_drivers, bit_consumers or {}, output_port_bits or set(),
                        ):
                            if sanitize_dead_pmux_a:
                                c['connections']['A'] = ['0' for _ in bits]
                                mutated = True
                            continue
                    bad_signals.append(f'cell:{cname}.{pin}')
                    break
        if bad_signals:
            raise ValueError(
                f'four-state or undefined RTL values are unsupported (stage={stage}, signals={bad_signals[:6]})'
            )
        if any(p['direction'] not in ('input', 'output') for p in module['ports'].values()):
            raise ValueError(f'bidirectional ports are unsupported (stage={stage})')
    return mutated


_INDEX_CONE_OPS = frozenset({
    '$pos', '$neg', '$not', '$and', '$or', '$xor', '$xnor',
    '$add', '$sub', '$mul', '$shl', '$sshl', '$shr', '$sshr', '$mux',
    '$eq', '$ne', '$lt', '$le', '$gt', '$ge',
    '$reduce_and', '$reduce_or', '$reduce_bool', '$reduce_xor', '$reduce_xnor',
    '$logic_not', '$logic_and', '$logic_or',
    '$_BUF_', '$_NOT_', '$_AND_', '$_OR_', '$_XOR_', '$_XNOR_',
    '$_NAND_', '$_NOR_', '$_ANDNOT_', '$_ORNOT_', '$_MUX_', '$_NMUX_',
})


def _rt_param_int(cell: dict, key: str, default: int = 0) -> int:
    raw = (cell.get('parameters') or {}).get(key)
    if raw is None:
        return default
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if not s:
        return default
    try:
        return int(s, 2) if set(s) <= {'0', '1'} else int(s, 0)
    except ValueError:
        return default


def _rt_sxt(v: int, w: int) -> int:
    return v - (1 << w) if (w > 0 and ((v >> (w - 1)) & 1)) else v


def _rt_fit(v: int, in_w: int, out_w: int, signed: bool) -> int:
    val = _rt_sxt(v, in_w) if signed else v
    return val & ((1 << out_w) - 1)


def _eval_index_cone_cell(cell: dict, env: dict[int, int]) -> int:
    op = cell['type']
    conns = cell['connections']
    yw = len(conns['Y'])
    ymask = (1 << yw) - 1
    a_s = bool(_rt_param_int(cell, 'A_SIGNED', 0))
    b_s = bool(_rt_param_int(cell, 'B_SIGNED', 0))
    both_s = a_s and b_s

    def g(pin: str) -> tuple[int, int]:
        bs = conns[pin]
        val = 0
        for idx, bit in enumerate(bs):
            if bit == '1' or (type(bit) is int and env[bit]):
                val |= 1 << idx
        return val, len(bs)

    if op == '$_BUF_':
        out = g('A')[0]
    elif op == '$_NOT_':
        out = g('A')[0] ^ 1
    elif op == '$_AND_':
        out = g('A')[0] & g('B')[0]
    elif op == '$_OR_':
        out = g('A')[0] | g('B')[0]
    elif op == '$_XOR_':
        out = g('A')[0] ^ g('B')[0]
    elif op == '$_XNOR_':
        out = (g('A')[0] ^ g('B')[0]) ^ 1
    elif op == '$_NAND_':
        out = (g('A')[0] & g('B')[0]) ^ 1
    elif op == '$_NOR_':
        out = (g('A')[0] | g('B')[0]) ^ 1
    elif op == '$_ANDNOT_':
        out = g('A')[0] & (g('B')[0] ^ 1)
    elif op == '$_ORNOT_':
        out = g('A')[0] | (g('B')[0] ^ 1)
    elif op == '$_MUX_':
        out = g('B')[0] if g('S')[0] else g('A')[0]
    elif op == '$_NMUX_':
        out = (g('B')[0] if g('S')[0] else g('A')[0]) ^ 1
    elif op == '$pos':
        a, aw = g('A')
        out = _rt_fit(a, aw, yw, a_s)
    elif op == '$neg':
        a, aw = g('A')
        out = (-_rt_fit(a, aw, yw, a_s)) & ymask
    elif op == '$not':
        a, aw = g('A')
        out = (~_rt_fit(a, aw, yw, a_s)) & ymask
    elif op in ('$and', '$or', '$xor', '$xnor'):
        a, aw = g('A')
        b, bw = g('B')
        af = _rt_fit(a, aw, yw, both_s)
        bf = _rt_fit(b, bw, yw, both_s)
        if op == '$and':
            out = af & bf
        elif op == '$or':
            out = af | bf
        elif op == '$xor':
            out = af ^ bf
        else:
            out = (~(af ^ bf)) & ymask
    elif op in ('$add', '$sub', '$mul'):
        a, aw = g('A')
        b, bw = g('B')
        af = _rt_fit(a, aw, yw, both_s)
        bf = _rt_fit(b, bw, yw, both_s)
        out = ((af + bf) if op == '$add' else (af - bf) if op == '$sub' else (af * bf)) & ymask
    elif op in ('$shl', '$sshl', '$shr', '$sshr'):
        a, aw = g('A')
        b, _ = g('B')
        if op in ('$shl', '$sshl'):
            out = ((a << b) if b < yw else 0) & ymask
        else:
            ai = _rt_sxt(a, aw) if (op == '$sshr' and a_s) else a
            out = (ai >> min(b, max(aw, yw))) & ymask
    elif op == '$mux':
        out = g('B')[0] if g('S')[0] else g('A')[0]
    elif op in ('$eq', '$ne', '$lt', '$le', '$gt', '$ge'):
        a, aw = g('A')
        b, bw = g('B')
        ai = _rt_sxt(a, aw) if both_s else a
        bi = _rt_sxt(b, bw) if both_s else b
        if op == '$eq':
            out = int(ai == bi)
        elif op == '$ne':
            out = int(ai != bi)
        elif op == '$lt':
            out = int(ai < bi)
        elif op == '$le':
            out = int(ai <= bi)
        elif op == '$gt':
            out = int(ai > bi)
        else:
            out = int(ai >= bi)
    elif op == '$reduce_and':
        a, aw = g('A')
        out = int(a == ((1 << aw) - 1))
    elif op in ('$reduce_or', '$reduce_bool'):
        out = int(g('A')[0] != 0)
    elif op in ('$reduce_xor', '$reduce_xnor'):
        p = g('A')[0].bit_count() & 1
        out = p if op == '$reduce_xor' else (p ^ 1)
    elif op == '$logic_not':
        out = int(g('A')[0] == 0)
    elif op == '$logic_and':
        out = int(g('A')[0] != 0 and g('B')[0] != 0)
    elif op == '$logic_or':
        out = int(g('A')[0] != 0 or g('B')[0] != 0)
    else:
        raise ValueError(f'unsupported index cone op {op}')
    return out & ymask


def rewrite_const_table_shifts(design: dict, *, max_sel_bits: int = 12, max_table_bits: int = 524_288) -> bool:
    """Soundly lower wide constant-table `$shiftx`/`$shr`/`$shift` cells into compact `$bmux` LUTs.

    When `A` is a 2-state constant bitvector (`len(A) >= 64`) and the shift amount `B` is driven
    by a tiny combinational index cone depending on `1 <= k <= max_sel_bits` leaf bits, evaluates
    `B(v)` exhaustively over all `2^k` valuations and emits a width-exact `$bmux`.

    Soundness invariant: for `$shiftx`, EVERY SINGLE valuation `v in [0, 2^k)` MUST satisfy
    `0 <= B(v)` and `B(v) + Y_WIDTH <= A_WIDTH`; if even one index could read out of bounds (`'x'`),
    the cell is left untouched so Stage-2 fails closed.
    """
    mutated = False
    for module in (design.get('modules') or {}).values():
        cells = module.get('cells') or {}
        if not cells:
            continue
        bit_drivers: dict[int, tuple[str, dict]] = {}
        for cn, c in cells.items():
            pdirs = c.get('port_directions') or {}
            for pin, bs in (c.get('connections') or {}).items():
                if pdirs.get(pin) == 'output':
                    for bit in bs:
                        if type(bit) is int:
                            bit_drivers[bit] = (cn, c)

        for cname in list(cells):
            cell = cells.get(cname)
            if not cell:
                continue
            ctype = cell.get('type')
            if ctype not in ('$shiftx', '$shr', '$shift'):
                continue
            conns = cell.get('connections') or {}
            a_bits = conns.get('A') or []
            b_bits = conns.get('B') or []
            y_bits = conns.get('Y') or []
            aw, bw, yw = len(a_bits), len(b_bits), len(y_bits)
            if aw < 64 or bw == 0 or yw == 0:
                continue
            if (
                aw != _rt_param_int(cell, 'A_WIDTH', aw)
                or bw != _rt_param_int(cell, 'B_WIDTH', bw)
                or yw != _rt_param_int(cell, 'Y_WIDTH', yw)
            ):
                continue
            a_signed = bool(_rt_param_int(cell, 'A_SIGNED', 0))
            b_signed = bool(_rt_param_int(cell, 'B_SIGNED', 0))
            if ctype in ('$shr', '$shift') and a_signed:
                continue
            if ctype == '$shr' and b_signed:
                continue
            if not all(bit in ('0', '1') for bit in a_bits):
                continue
            if any(type(bit) is not int and bit not in ('0', '1') for bit in b_bits):
                continue

            # Extract a small 2-state combinational index cone driving `B`
            frontier = {bit for bit in b_bits if type(bit) is int}
            if not frontier:
                continue
            cone_cells: dict[str, dict] = {}
            covered_y: set[int] = set()
            for _step in range(16):
                cand_names = {
                    bit_drivers[bit][0]
                    for bit in frontier
                    if bit in bit_drivers and bit_drivers[bit][0] not in cone_cells
                }
                best = None
                for cn_drv in sorted(cand_names):
                    c_drv = cells[cn_drv]
                    if c_drv.get('type') not in _INDEX_CONE_OPS:
                        continue
                    c_pdirs = c_drv.get('port_directions') or {}
                    c_conns = c_drv.get('connections') or {}
                    c_y = {b for b in (c_conns.get('Y') or ()) if type(b) is int}
                    if not c_y:
                        continue
                    c_in_bits = [
                        b
                        for p, bs in c_conns.items()
                        if c_pdirs.get(p) == 'input'
                        for b in bs
                    ]
                    if any(type(b) is not int and b not in ('0', '1') for b in c_in_bits):
                        continue
                    c_in_int = {b for b in c_in_bits if type(b) is int}
                    nxt_covered = covered_y | c_y
                    nxt_frontier = (frontier - c_y) | (c_in_int - nxt_covered)
                    if best is None or len(nxt_frontier) < len(best[1]):
                        best = (cn_drv, nxt_frontier, nxt_covered)
                if best is None:
                    break
                cn_pick, nxt_frontier, nxt_covered = best
                if len(frontier) <= max_sel_bits and len(nxt_frontier) >= len(frontier):
                    break
                cone_cells[cn_pick] = cells[cn_pick]
                frontier = nxt_frontier
                covered_y = nxt_covered

            if not (1 <= len(frontier) <= max_sel_bits):
                continue
            sel_bits = sorted(frontier)
            s_width = len(sel_bits)
            n_entries = 1 << s_width
            if n_entries * yw > max_table_bits:
                continue

            # Topologically sort `cone_cells` and verify closure over `sel_bits`
            cone_bit_drv: dict[int, str] = {}
            for cn_c, c_c in cone_cells.items():
                for b in (c_c.get('connections') or {}).get('Y') or ():
                    if type(b) is int:
                        cone_bit_drv[b] = cn_c
            topo: list[str] = []
            vis: dict[str, int] = {}
            cyclic = False

            def _dfs(cn_cur: str) -> None:
                nonlocal cyclic
                st = vis.get(cn_cur, 0)
                if st == 2:
                    return
                if st == 1:
                    cyclic = True
                    return
                vis[cn_cur] = 1
                c_cur = cone_cells[cn_cur]
                pdirs_cur = c_cur.get('port_directions') or {}
                for p, bs in (c_cur.get('connections') or {}).items():
                    if pdirs_cur.get(p) == 'input':
                        for b in bs:
                            if type(b) is int and b in cone_bit_drv:
                                _dfs(cone_bit_drv[b])
                                if cyclic:
                                    return
                vis[cn_cur] = 2
                topo.append(cn_cur)

            for cn_c in cone_cells:
                if vis.get(cn_c, 0) == 0:
                    _dfs(cn_c)
                    if cyclic:
                        break
            if cyclic:
                continue

            # Verify every int bit read by `cone_cells` and `b_bits` is in `frontier | cone_bit_drv`
            known_bits = frontier | set(cone_bit_drv)
            closed_ok = all(type(b) is not int or b in known_bits for b in b_bits)
            if closed_ok:
                for cn_c in topo:
                    c_cur = cone_cells[cn_c]
                    pdirs_cur = c_cur.get('port_directions') or {}
                    for p, bs in (c_cur.get('connections') or {}).items():
                        if pdirs_cur.get(p) == 'input' and any(
                            type(b) is int and b not in known_bits for b in bs
                        ):
                            closed_ok = False
                            break
                    if not closed_ok:
                        break
            if not closed_ok:
                continue

            # Exhaustively evaluate all `2^s_width` table rows
            table_bits: list[str] = []
            rows_ok = True
            try:
                for v in range(n_entries):
                    env: dict[int, int] = {
                        sel_bits[k]: (v >> k) & 1 for k in range(s_width)
                    }
                    for cn_c in topo:
                        c_cur = cone_cells[cn_c]
                        y_val = _eval_index_cone_cell(c_cur, env)
                        for pos, yb in enumerate(c_cur['connections']['Y']):
                            if type(yb) is int:
                                env[yb] = (y_val >> pos) & 1
                    raw_b = 0
                    for pos, bb in enumerate(b_bits):
                        if bb == '1' or (type(bb) is int and env[bb]):
                            raw_b |= 1 << pos
                    shift = _rt_sxt(raw_b, bw) if b_signed else raw_b
                    if ctype == '$shiftx':
                        if shift < 0 or shift + yw > aw:
                            rows_ok = False
                            break
                        table_bits.extend(a_bits[shift : shift + yw])
                    else:
                        for j in range(yw):
                            pos_a = shift + j
                            table_bits.append(a_bits[pos_a] if 0 <= pos_a < aw else '0')
            except (KeyError, ValueError):
                rows_ok = False

            if not rows_ok or len(table_bits) != n_entries * yw:
                continue

            cells[cname] = {
                'hide_name': cell.get('hide_name', 1),
                'type': '$bmux',
                'parameters': {
                    'S_WIDTH': f'{s_width:032b}',
                    'WIDTH': f'{yw:032b}',
                },
                'attributes': {},
                'port_directions': {'A': 'input', 'S': 'input', 'Y': 'output'},
                'connections': {
                    'A': table_bits,
                    'S': sel_bits,
                    'Y': list(y_bits),
                },
            }
            mutated = True
    return mutated


def _check_connectivity(design, *, stage='elaborated'):
    """Reject multiple/constant driver conflicts and undriven nets BEFORE optimization.

    Deferring Yosys `check -assert` to Stage 2 avoids false word-level `$add` loop
    overapproximations while preserving exact bit-level loop detection after `techmap`.
    Checking drivers & undriven connections here on Stage-1 JSON guarantees optimization
    (`opt_expr` / `opt_clean`) can NEVER silently absorb conflicting drivers (e.g.
    `assign y = a & b; assign y = 0;`) or mask undriven ports/inputs.
    """
    for mod_name, module in design['modules'].items():
        drivers: dict[int, str] = {}
        for pname, p in module['ports'].items():
            if p['direction'] == 'input':
                for bit in p['bits']:
                    if type(bit) is not int:
                        raise ValueError(
                            f'conflicting constant driver on input port:{pname} (stage={stage}, module={mod_name})'
                        )
                    if bit in drivers:
                        raise ValueError(
                            f'multiple conflicting drivers on {drivers[bit]} and port:{pname} (stage={stage})'
                        )
                    drivers[bit] = f'port:{pname}'
        for cname, cell in module['cells'].items():
            pdirs = cell.get('port_directions', {})
            for pin, bits in cell['connections'].items():
                pdir = pdirs.get(pin)
                if pdir not in ('input', 'output', 'inout'):
                    raise ValueError(f'unknown cell port direction {cname}.{pin} (stage={stage})')
                if pdir in ('output', 'inout'):
                    for bit in bits:
                        if type(bit) is not int:
                            raise ValueError(
                                f'multiple conflicting drivers (constant conflict at {cname}.{pin}, stage={stage})'
                            )
                        if bit in drivers:
                            raise ValueError(
                                f'multiple conflicting drivers on {drivers[bit]} and {cname}.{pin} (stage={stage})'
                            )
                        drivers[bit] = f'{cname}.{pin}'
        for pname, p in module['ports'].items():
            if p['direction'] == 'output':
                for bit in p['bits']:
                    if type(bit) is int and bit not in drivers:
                        raise ValueError(f'undriven output port:{pname} (stage={stage})')
        for cname, cell in module['cells'].items():
            pdirs = cell.get('port_directions', {})
            for pin, bits in cell['connections'].items():
                if pdirs.get(pin) == 'input':
                    for bit in bits:
                        if type(bit) is int and bit not in drivers:
                            raise ValueError(f'undriven cell input {cname}.{pin} (stage={stage})')


def _read_verilog_with_v2005_fallback(execute, script_sv, script_v2005, cwd):
    """Prefer SystemVerilog, falling back cleanly to IEEE 1364-2005 on SV-keyword syntax errors."""
    try:
        execute(script_sv, cwd)
    except ValueError as exc:
        msg = str(exc)
        if 'syntax error' in msg or 'unexpected TOK_' in msg:
            execute(script_v2005, cwd)
        else:
            raise


def closed_word_module(text, timeout, *, top='top'):
    """Elaborate a closed module whose word cells are total over two-state inputs."""
    deadline = time.monotonic() + timeout
    validate_text(text)
    if not re.fullmatch(r'[A-Za-z_$][\w$]*',top):
        raise ValueError('unsupported top module identifier')
    with tempfile.TemporaryDirectory(prefix='netx-closed-word-') as directory:
        root = Path(directory)
        (root / 'actual.v').write_text(text)
        def _run_yosys(flag):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError('closed word frontend deadline')
            try:
                subprocess.run(
                    [YOSYS, '-Q', '-q', '-p',
                     f'read_verilog {flag}actual.v; hierarchy -check -top {top}; {_COMB_PROC}; flatten -noscopeinfo; '
                     'check -assert; scc -expect 0; write_json actual.json'],
                    cwd=root, check=True, capture_output=True, timeout=left,
                )
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError('closed word frontend deadline') from exc
            except subprocess.CalledProcessError as exc:
                raise ValueError('RTL frontend: ' + exc.stderr.decode(errors='replace')[-2000:]) from exc
        try:
            _run_yosys('-sv ')
        except ValueError as exc:
            if 'syntax error' in str(exc) or 'unexpected TOK_' in str(exc):
                _run_yosys('')
            else:
                raise
        design = json.loads((root / 'actual.json').read_bytes())
    _binary(design, _COMBINATIONAL)
    for module in design['modules'].values():
        if any(int(module.get('attributes', {}).get(key, '0'), 2) for key in ('blackbox', 'whitebox')):
            raise WordClosureUnsupported('opaque RTL module')
        if any(cell['type'] not in _TOTAL_WORD_CELLS for cell in module['cells'].values()):
            raise WordClosureUnsupported('RTL needs mapped closure check')
    if time.monotonic() >= deadline:
        raise TimeoutError('closed word frontend deadline')
    return design['modules'][top]


def _validate_stat_json(stat_path: Path, top: str, allowed_cells: set[str]) -> bool:
    """Strictly verify a Yosys `stat -json` report contains one pure-combinational module."""
    try:
        data = json.loads(stat_path.read_bytes())
    except (OSError, ValueError):
        return False
    modules = data.get('modules')
    if not isinstance(modules, dict) or len(modules) != 1:
        return False
    mod_stat = modules.get(f'\\{top}') or modules.get(top)
    if not isinstance(mod_stat, dict):
        return False
    if (
        mod_stat.get('num_memories', 1) != 0
        or mod_stat.get('num_memory_bits', 1) != 0
        or mod_stat.get('num_processes', 1) != 0
        or mod_stat.get('num_submodules', 1) != 0
    ):
        return False
    cells = mod_stat.get('num_cells_by_type')
    if not isinstance(cells, dict):
        return False
    return all(ctype in allowed_cells for ctype in cells)


def lower_primitive_original_text(
    text: str,
    aig_path: Path | str,
    timeout: float,
    top: str = 'top',
    *,
    max_source_bytes: int = MAX_SOURCE_BYTES,
    cancel_event=None,
):
    """Sound single-pass fast lowering for flat 2-state primitive-gate original netlists.

    Returns a parsed `Netlist` on verified primitive-gate fast-path success, or `None`
    whenever the source contains any construct, warning, or non-primitive cell that
    requires full two-stage JSON validation via `lower_text`. Never weakens 2-state,
    single-driver, undriven-net, or combinational-loop soundness.
    """
    from .elaborate import run_cancellable_cmd

    validate_text(text, max_source_bytes)
    if not re.fullmatch(r'[A-Za-z_$][\w$]*', top):
        raise ValueError('unsupported top module identifier')
    # Strip comments before lexical pre-screening (original `text` goes untouched to Yosys).
    scan = re.sub(r'//[^\n]*|/\*.*?\*/', ' ', text, flags=re.S)
    if (
        '(*' in scan
        or _FOUR_STATE_LIT_RE.search(scan)
        or _PRIMITIVE_UNSAFE_KW_RE.search(scan)
        or _EMPTY_PORT_CONN_RE.search(scan)
    ):
        return None
    if timeout <= 0.5:
        return None
    script = (
        f'read_verilog -icells original.v; hierarchy -check -top {top}; '
        'check -assert; scc -expect 0; tee -q -o stat.json stat -json; '
        'aigmap; check -assert; write_aiger -symbols original.aig'
    )
    with tempfile.TemporaryDirectory(prefix='netx-prim-orig-') as directory:
        root = Path(directory)
        (root / 'original.v').write_text(text)
        outcome, rc, out, err = run_cancellable_cmd(
            [YOSYS, '-Q', '-p', script],
            cwd=root,
            timeout=timeout,
            cancel_event=cancel_event,
        )
        if outcome == 'timeout':
            raise TimeoutError('RTL frontend deadline')
        if outcome != 'ok' or rc != 0:
            return None
        combined = (out or '') + '\n' + (err or '')
        if 'ERROR:' in combined:
            return None
        # `write_aiger` emits benign `Treating undriven bit ... like $anyseq` notices for
        # primary input ports (actual undriven wires/outputs already fail `check -assert` above);
        # reject any other Yosys warning (e.g. out-of-bounds range select or tristate) fail-closed.
        for ln in combined.splitlines():
            if 'Warning:' in ln and not (
                'Treating undriven bit ' in ln
                or 'Treating a total of ' in ln
                or 'Warnings: ' in ln
            ):
                return None
        if not _validate_stat_json(root / 'stat.json', top, _PRIMITIVE_FAST_CELLS):
            return None
        out_aig = root / 'original.aig'
        if not out_aig.is_file():
            return None
        Path(aig_path).write_bytes(out_aig.read_bytes())
    return parse_aiger(str(aig_path))


@dataclass
class ReplayFrontend:
    """Use fresh lowering, exact symbol checks and the caller's limited process group."""
    ports: dict
    run_yosys: Callable[[list[str], Path], tuple[int, bytes]]


def lower_text(text,aig_path,timeout,top='top',*,max_source_bytes=MAX_SOURCE_BYTES,use_fast_alu=True,
               replay: ReplayFrontend | None = None):
    """Reject state/undef/undriven/multi-driver/black-box logic before accepting an AIG.

    Caller owns the hard process-group deadline. Individual frontend steps
    share this local timeout; no source paths or scripts come from the caller.
    Capturing the elaborated ports forces fresh, uncached lowering for replay.
    """
    from .cache import load_cached_aig, store_cached_aig
    from .elaborate import write_yosys_maps

    validate_text(text,max_source_bytes)
    if not re.fullmatch(r'[A-Za-z_$][\w$]*',top):raise ValueError('unsupported top module identifier')
    cache_payload = {
        'ver': _RTL_AIG_CACHE_VER,
        'top': top,
        'rtl_sha256': hashlib.sha256(text.encode()).hexdigest(),
        **({} if use_fast_alu else {'fast_alu': False}),
    }
    if replay is None and load_cached_aig('rtl_aig', cache_payload, Path(aig_path)):
        try:
            return parse_aiger(str(aig_path))
        except (OSError, ValueError):
            pass
    deadline=time.monotonic()+timeout
    def execute(script,cwd):
        left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('RTL frontend deadline')
        command = [YOSYS, '-Q', '-q', '-p', script]
        if replay is not None:
            try:
                rc, _ = replay.run_yosys(command, cwd)
            except RuntimeError as exc:
                raise ValueError(f'RTL frontend: {exc}') from exc
            if rc != 0:
                raise ValueError(f'RTL frontend exited {rc}')
            return
        try:subprocess.run(command,cwd=cwd,check=True,capture_output=True,timeout=left)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError('RTL frontend deadline') from exc
        except subprocess.CalledProcessError as exc:
            raise ValueError('RTL frontend: '+exc.stderr.decode(errors='replace')[-2000:]) from exc
    def validate_json(path, allowed, stage, *, check_netnames=True, check_drivers=False, sanitize_dead_pmux_a=False):
        try:
            with path.open() as stream:
                parsed = json.load(stream)
            mutated = _binary(
                parsed, allowed, stage=stage, check_netnames=check_netnames,
                sanitize_dead_pmux_a=sanitize_dead_pmux_a,
            )
            if check_drivers:
                _check_connectivity(parsed, stage=stage)
            if mutated:
                path.write_text(json.dumps(parsed))
            return parsed
        except json.JSONDecodeError as exc:
            size = path.stat().st_size
            available = shutil.disk_usage(path.parent).free
            raise ValueError(
                f'RTL frontend produced invalid {stage} {path.name} at character {exc.pos} '
                f'({size} bytes written, {available} bytes of scratch space free)'
            ) from exc

    # -icells: Yosys internal single-bit gates ($_AND_, $_MUX_, ...) are
    # a common structural netlist form. State cells remain rejected below.
    # Use `_COMB_PROC` so pure combinational `always @* case (...)` LUTs with an
    # explicit `default:` stay combinational `$pmux` cells without `$mem_v2` or
    # synthetic `'x'` fallback bits (real DFFs/latches/RAMs/4-state `'x'`/`'z'` are
    # still caught by Stage-1 `_binary`). Stage 1 checks multi-driver and undriven
    # errors BEFORE any optimization (`check_drivers=True`); Stage 2 runs exact
    # bit-level `check -assert` after `techmap`, `{opt_step}`, and `aigmap`.
    tail = f'hierarchy -check -top {top}; {_COMB_PROC}; flatten -noscopeinfo; setattr -unset src; write_json design.json'
    scratch = Path(aig_path).parent if replay is not None else None
    with tempfile.TemporaryDirectory(prefix='netx-rtl-text-', dir=scratch) as directory:
        root = Path(directory)
        design = root / 'design.json'
        (root / 'candidate.v').write_text(text)
        write_yosys_maps(root)
        _read_verilog_with_v2005_fallback(
            execute,
            'read_verilog -sv -icells candidate.v; ' + tail,
            'read_verilog -icells candidate.v; ' + tail,
            root,
        )
        try:
            elab_design = validate_json(
                design, _COMBINATIONAL | _PRIMITIVES, 'elaborated',
                check_netnames=True, check_drivers=True, sanitize_dead_pmux_a=True,
            )
        except ValueError as exc:
            if 'four-state or undefined RTL values are unsupported' in str(exc) and '$procmux$' in str(exc):
                tail_mt = f'hierarchy -check -top {top}; {_COMB_PROC_MUXTREE}; flatten -noscopeinfo; setattr -unset src; write_json design.json'
                _read_verilog_with_v2005_fallback(
                    execute,
                    'read_verilog -sv -icells candidate.v; ' + tail_mt,
                    'read_verilog -icells candidate.v; ' + tail_mt,
                    root,
                )
                elab_design = validate_json(
                    design, _COMBINATIONAL | _PRIMITIVES, 'elaborated',
                    check_netnames=True, check_drivers=True, sanitize_dead_pmux_a=True,
                )
            else:
                raise
        if isinstance(elab_design, dict) and rewrite_const_table_shifts(elab_design):
            design.write_text(json.dumps(elab_design))
        if replay is not None:
            replay.ports.update(elab_design['modules'][top]['ports'])
        elif isinstance(elab_design, dict) and top in (elab_design.get('modules') or {}):
            from .elaborate import _cache_stage1_wmod
            _cache_stage1_wmod(cache_payload['rtl_sha256'], top, elab_design['modules'][top], elab_design)

        # Map the validated design in memory, then reuse its scratch file for
        # the mapped-design check so only one JSON netlist occupies disk space.
        opt_step = 'opt_expr; opt_clean -purge' if (len(text) > 500_000 or design.stat().st_size > 200_000) else 'opt; opt_clean -purge'
        alu_step = (
            'alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; '
            if use_fast_alu else ''
        )
        if replay is not None and any(
            c['type'] == '$mul' for c in elab_design['modules'][top]['cells'].values()
        ):
            from .array_mul import UNSIGNED_ARRAY_MAP
            (root / 'mul.v').write_text(UNSIGNED_ARRAY_MAP)
            alu_step = 'techmap -autoproc -map mul.v; opt_expr; ' + alu_step
        # When Stage 1 proved every port, wire, driver, and cell is strictly 2-state AND
        # every elaborated cell is total over 2-state inputs (no $div/$mod/$pow/$shift/$eqx),
        # validate Stage-2 primitive closure via `stat -json` on large designs instead of
        # serializing/parsing a multi-hundred-MB mapped JSON netlist.
        large_stage2 = len(text) > 500_000 or design.stat().st_size > 200_000
        stage1_all_total_safe = (
            large_stage2
            and isinstance(elab_design, dict)
            and len(elab_design.get('modules') or {}) == 1
            and top in (elab_design.get('modules') or {})
            and all(
                c.get('type') in _STAGE2_TOTAL_SAFE_CELLS
                for c in (elab_design['modules'][top].get('cells') or {}).values()
            )
        )
        stage2_prefix = (
            'read_json design.json; wreduce; peepopt; opt_expr; opt_clean -purge; '
            'techmap -autoproc -map power.v; techmap -map shr_bmux.v; '
            f'opt_expr; opt_clean -purge; {alu_step}'
            f'opt_expr; opt_clean -purge; techmap; check -assert; {opt_step}; check -assert; setattr -unset src; '
        )
        used_fast_stage2 = False
        if stage1_all_total_safe:
            execute(
                stage2_prefix
                + 'tee -q -o stage2_stat.json stat -json; aigmap; check -assert; write_aiger -symbols candidate.aig',
                root,
            )
            if _validate_stat_json(root / 'stage2_stat.json', top, _PRIMITIVES):
                used_fast_stage2 = True
        if not used_fast_stage2:
            execute(
                stage2_prefix
                + 'write_json -compat-int design.json; aigmap; check -assert; write_aiger -symbols candidate.aig',
                root,
            )
            # Stage 1 already checked every elaborated port, cell, wire, and driver;
            # Stage 2 strictly verifies every mapped port and live primitive cell pin.
            validate_json(design, _PRIMITIVES, 'mapped', check_netnames=False, check_drivers=False)
        aig_bytes = (root / 'candidate.aig').read_bytes()
        Path(aig_path).write_bytes(aig_bytes)
        if replay is None:
            store_cached_aig('rtl_aig', cache_payload, aig_bytes, {'top': top})
    if replay is not None:
        return parse_aiger(str(aig_path), strict_symbols=True)
    return parse_aiger(str(aig_path))
