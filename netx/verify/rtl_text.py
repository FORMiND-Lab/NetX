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
_RTL_AIG_CACHE_VER = "rtl-aig-v7"
# Exact Yosys `proc` sequence omitting `proc_rom` (so pure combinational `always @* case`
# LUTs remain combinational `$pmux` cells instead of `$mem_v2`). Keeping `proc_rmdead`
# lets Yosys prove exhaustive `2^W`-arm `case` statements have no implicit latch hold
# path without requiring an unreachable `default:`; `_is_exhaustive_pmux_default` then
# mathematically proves any resulting `$pmux.A` `'x'` fallback unreachable for `1 <= W <= 12`.
# All stateful/latch/memory passes (`proc_init`, `proc_arst`, `proc_dlatch`, `proc_dff`,
# `proc_memwr`) and `opt_expr -keepdc` remain intact so real state and real `'x'`/`'z'` fail closed.
_COMB_PROC = (
    'proc_clean; proc_rmdead; proc_prune; proc_init; proc_arst; proc_mux; '
    'proc_dlatch; proc_dff; proc_memwr; proc_clean; opt_expr -keepdc'
)


_COMBINATIONAL = {'$pos','$not','$neg','$and','$or','$xor','$xnor','$reduce_and','$reduce_or','$reduce_xor','$reduce_xnor','$reduce_bool','$logic_not','$logic_and','$logic_or','$shl','$shr','$sshl','$sshr','$shift','$shiftx','$lt','$le','$eq','$ne','$eqx','$nex','$ge','$gt','$add','$sub','$mul','$div','$mod','$divfloor','$modfloor','$pow','$mux','$pmux','$bmux','$demux','$bwmux','$lut','$sop','$concat','$slice','$fa','$lcu','$alu','$macc','$macc_v2'}
_PRIMITIVES = {'$_AND_', '$_OR_', '$_XOR_', '$_XNOR_', '$_NOT_', '$_BUF_', '$_NAND_', '$_NOR_', '$_MUX_', '$_NMUX_', '$_ANDNOT_', '$_ORNOT_'}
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
) -> bool:
    """Prove mathematically that a `$mux` cell's `A` port is unreachable in 2-state logic.

    Yosys `proc_mux` lowers nested `case`/`if` statements inside a `case` arm into an
    inner `$mux` with `A = W'bx` whose output `Y` feeds ONLY the matching `B` arm of an
    enclosing `$mux`/`$pmux` guarded by an equivalent select bit `g == S`. We accept this
    ONLY when every single consumer of every bit in `Y` is a `$mux`/`$pmux` `B` arm whose
    select guard is proved identically equal to `cell.S[0]`, and `Y` never reaches a port
    directly or remains unguarded.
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
    if any(b in output_port_bits for b in y_bits):
        return False
    s_bit = s_bits[0]
    for y_bit in y_bits:
        uses = bit_consumers.get(y_bit, [])
        if not uses:
            return False
        for cons_name, cons_cell, cons_pin, bit_pos in uses:
            if cons_name == cname:
                return False
            ctype = cons_cell.get('type')
            if cons_pin != 'B' or ctype not in ('$mux', '$pmux'):
                return False
            cons_s = cons_cell.get('connections', {}).get('S', [])
            if ctype == '$mux':
                if len(cons_s) != 1:
                    return False
                guard_bit = cons_s[0]
            else:
                try:
                    cw = int(str(cons_cell.get('parameters', {}).get('WIDTH', '0')), 2)
                except ValueError:
                    return False
                if cw <= 0:
                    return False
                arm_idx = bit_pos // cw
                if arm_idx < 0 or arm_idx >= len(cons_s):
                    return False
                guard_bit = cons_s[arm_idx]
            if not _bits_structurally_equal(s_bit, guard_bit, bit_drivers):
                return False
    return True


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


def lower_text(text,aig_path,timeout,top='top',*,max_source_bytes=MAX_SOURCE_BYTES,use_fast_alu=True):
    """Reject state/undef/undriven/multi-driver/black-box logic before accepting an AIG.

    Caller owns the hard process-group deadline. Individual frontend steps
    share this local timeout; no source paths or scripts come from the caller.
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
    if load_cached_aig('rtl_aig', cache_payload, Path(aig_path)):
        try:
            return parse_aiger(str(aig_path))
        except (OSError, ValueError):
            pass
    deadline=time.monotonic()+timeout
    def execute(script,cwd):
        left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('RTL frontend deadline')
        try:subprocess.run([YOSYS,'-Q','-q','-p',script],cwd=cwd,check=True,capture_output=True,timeout=left)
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
    with tempfile.TemporaryDirectory(prefix='netx-rtl-text-') as directory:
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
        validate_json(
            design, _COMBINATIONAL | _PRIMITIVES, 'elaborated',
            check_netnames=True, check_drivers=True, sanitize_dead_pmux_a=True,
        )

        # Map the validated design in memory, then reuse its scratch file for
        # the mapped-design check so only one JSON netlist occupies disk space.
        opt_step = 'opt_expr; opt_clean -purge' if (len(text) > 500_000 or design.stat().st_size > 200_000) else 'opt; opt_clean -purge'
        alu_step = (
            'alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; '
            if use_fast_alu else ''
        )
        execute(
            'read_json design.json; wreduce; peepopt; opt_expr; opt_clean -purge; '
            'techmap -autoproc -map power.v; techmap -map shr_bmux.v; '
            f'opt_expr; opt_clean -purge; {alu_step}'
            f'opt_expr; opt_clean -purge; techmap; check -assert; {opt_step}; check -assert; setattr -unset src; '
            'write_json -compat-int design.json; aigmap; check -assert; write_aiger -symbols candidate.aig',
            root,
        )
        # Stage 1 already checked every elaborated port, cell, wire, and driver;
        # Stage 2 strictly verifies every mapped port and live primitive cell pin.
        validate_json(design, _PRIMITIVES, 'mapped', check_netnames=False, check_drivers=False)
        aig_bytes = (root / 'candidate.aig').read_bytes()
        Path(aig_path).write_bytes(aig_bytes)
        store_cached_aig('rtl_aig', cache_payload, aig_bytes, {'top': top})
    return parse_aiger(str(aig_path))
