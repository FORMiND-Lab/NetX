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
_RTL_AIG_CACHE_VER = "rtl-aig-v5"
# Exact Yosys `proc` sequence omitting `proc_rom` (so pure combinational `always @* case`
# LUTs remain combinational `$pmux` cells instead of `$mem_v2`) and `proc_rmdead` (so an
# explicit `default:` branch in an exhaustive `case` is not stripped into an `'x'` fallback).
# All stateful/latch/memory passes (`proc_init`, `proc_arst`, `proc_dlatch`, `proc_dff`,
# `proc_memwr`) and `opt_expr -keepdc` remain intact so real state and real `'x'`/`'z'` fail closed.
_COMB_PROC = (
    'proc_clean; proc_prune; proc_init; proc_arst; proc_mux; '
    'proc_dlatch; proc_dff; proc_memwr; proc_clean; opt_expr -keepdc'
)


MAX_SOURCE_BYTES = 2_000_000
_SAFE_FUNCTIONS = {'$signed', '$unsigned', '$clog2', '$bits', '$size', '$left', '$right', '$low', '$high'}
_COMBINATIONAL = {'$pos','$not','$neg','$and','$or','$xor','$xnor','$reduce_and','$reduce_or','$reduce_xor','$reduce_xnor','$reduce_bool','$logic_not','$logic_and','$logic_or','$shl','$shr','$sshl','$sshr','$shift','$shiftx','$lt','$le','$eq','$ne','$eqx','$nex','$ge','$gt','$add','$sub','$mul','$div','$mod','$divfloor','$modfloor','$pow','$mux','$pmux','$bmux','$demux','$bwmux','$lut','$sop','$concat','$slice','$fa','$lcu','$alu','$macc','$macc_v2'}
_PRIMITIVES = {'$_AND_', '$_OR_', '$_XOR_', '$_XNOR_', '$_NOT_', '$_BUF_', '$_NAND_', '$_NOR_', '$_MUX_', '$_NMUX_', '$_ANDNOT_', '$_ORNOT_'}
_TOTAL_WORD_CELLS = {
    '$pos', '$neg', '$not', '$add', '$sub', '$mul',
    '$shl', '$shr', '$sshr', '$and', '$mux',
}


class WordClosureUnsupported(ValueError):
    """The design needs the full mapped closure check."""


def validate_text(text,max_bytes=MAX_SOURCE_BYTES,*,allow_processes=True):
    if not isinstance(text,str) or not text or len(text.encode())>max_bytes:
        raise ValueError(f'RTL text must contain1..{max_bytes} UTF-8 bytes')
    # This endpoint is one closed compilation unit: no preprocessor includes,
    # macros, file-reading tasks or external frontend plugins are accepted.
    # Comment/string tokens are kept distinct to avoid matching task spellings
    # in ordinary comments and attribute string values.
    tokens=re.findall(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\\[^\s]+|`|\$[A-Za-z_][\w$]*|[^/"\\`$]+|.',text,re.S)
    code=''.join(' ' if token.startswith(('//','/*','"','\\')) else token for token in tokens)
    if '`' in code:raise ValueError('preprocessor directives/macros are outside closed RTL text')
    if not allow_processes and re.search(r'\b(?:initial|final|always|always_comb|always_ff|always_latch)\b',code):
        raise ValueError('procedural constructs are outside scalar-primitive combinational subset')
    for name in re.findall(r'(?<![\w$])\$[A-Za-z_][\w$]*',code):
        if name not in _SAFE_FUNCTIONS:raise ValueError('unsupported system identifier '+name)



def _binary(design, allowed, *, stage='elaborated', check_netnames=True):
    for module in design['modules'].values():
        bad_cells = sorted({c['type'] for c in module['cells'].values() if c['type'] not in allowed})
        if bad_cells:
            raise ValueError(
                f'state, memory, formal cells or black boxes are unsupported (stage={stage}, cells={bad_cells[:6]})'
            )
        init_nets = [n for n, w in module['netnames'].items() if 'init' in w.get('attributes', {})]
        if init_nets:
            raise ValueError(f'initialized state is unsupported (stage={stage}, signals={init_nets[:6]})')
        bad_signals: list[str] = []
        for pname, p in module['ports'].items():
            if any(type(bit) is not int and bit not in ('0', '1') for bit in p['bits']):
                bad_signals.append(f'port:{pname}')
        if check_netnames:
            for wname, w in module['netnames'].items():
                if any(type(bit) is not int and bit not in ('0', '1') for bit in w['bits']):
                    bad_signals.append(f'wire:{wname}')
        for cname, c in module['cells'].items():
            for pin, bits in c['connections'].items():
                if any(type(bit) is not int and bit not in ('0', '1') for bit in bits):
                    bad_signals.append(f'cell:{cname}.{pin}')
                    break
        if bad_signals:
            raise ValueError(
                f'four-state or undefined RTL values are unsupported (stage={stage}, signals={bad_signals[:6]})'
            )
        if any(p['direction'] not in ('input', 'output') for p in module['ports'].values()):
            raise ValueError(f'bidirectional ports are unsupported (stage={stage})')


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


def lower_text(text,aig_path,timeout,top='top',*,max_source_bytes=MAX_SOURCE_BYTES):
    """Reject state/undef/undriven/black-box logic before accepting an AIG.

    Caller owns the hard process-group deadline. Individual frontend steps
    share this local timeout; no source paths or scripts come from the caller.
    """
    validate_text(text,max_source_bytes)
    if not re.fullmatch(r'[A-Za-z_$][\w$]*',top):raise ValueError('unsupported top module identifier')
    cache_dir = os.environ.get('NETX_VERIFY_CACHE_DIR')
    cache_file = None
    if cache_dir:
        ckey = hashlib.sha256(f'{_RTL_AIG_CACHE_VER}:{top}:'.encode() + text.encode()).hexdigest()
        cache_file = Path(cache_dir) / 'rtl_aig' / f'{ckey}.aig'
        if cache_file.is_file():
            try:
                Path(aig_path).write_bytes(cache_file.read_bytes())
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
    def validate_json(path, allowed, stage, *, check_netnames=True):
        try:
            with path.open() as stream:
                _binary(json.load(stream), allowed, stage=stage, check_netnames=check_netnames)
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
    # still caught by Stage-1 `_binary`). Defer `check -assert` to Stage 2 after
    # `techmap` so word-level `$add` overapproximations cannot emit false-positive
    # logic loops while all real bit-level loops and multi-drivers are still rejected.
    tail = f'hierarchy -check -top {top}; {_COMB_PROC}; flatten -noscopeinfo; setattr -unset src; write_json design.json'
    with tempfile.TemporaryDirectory(prefix='netx-rtl-text-') as directory:
        root = Path(directory)
        design = root / 'design.json'
        (root / 'candidate.v').write_text(text)
        (root / 'power.v').write_text(CONSTANT_POWER_MAP)
        (root / 'shr_bmux.v').write_text(CONSTANT_SHR_BMUX_MAP)
        (root / 'fast_alu.v').write_text(FAST_ALU_MAP)
        # Source coordinates are irrelevant to the closed-design checks.
        # Retain semantic attributes such as init for the pre-lowering guard.
        # The second pass will reload these exact, width-preserving parameters.
        _read_verilog_with_v2005_fallback(
            execute,
            'read_verilog -sv -icells candidate.v; ' + tail,
            'read_verilog -icells candidate.v; ' + tail,
            root,
        )
        validate_json(design, _COMBINATIONAL | _PRIMITIVES, 'elaborated', check_netnames=True)

        # Map the validated design in memory, then reuse its scratch file for
        # the mapped-design check so only one JSON netlist occupies disk space.
        # `wreduce; peepopt` + `shr_bmux.v` collapse constant-table `$shiftx`/`$shr`
        # directly into `$bmux` trees; `alumacc; techmap -map fast_alu.v` lowers
        # wide `$add`/`$sub`/`$lt`/`$ge` via linear ripple carry without invoking
        # Yosys's slow nested Brent-Kung `_TECHMAP_DO_`, while preserving all four-state
        # X/Z checks on the mapped JSON. Always run `opt_clean -purge` so dead unused
        # internal wire metadata cannot leave dangling 'x' placeholders.
        opt_step = 'opt_expr; opt_clean -purge' if (len(text) > 500_000 or design.stat().st_size > 200_000) else 'opt; opt_clean -purge'
        execute(
            'read_json design.json; wreduce; peepopt; opt_expr; opt_clean -purge; '
            'techmap -autoproc -map power.v; techmap -map shr_bmux.v; '
            'opt_expr; opt_clean -purge; alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; '
            f'opt_expr; opt_clean -purge; techmap; check -assert; {opt_step}; check -assert; setattr -unset src; '
            'write_json -compat-int design.json; aigmap; check -assert; write_aiger -symbols candidate.aig',
            root,
        )
        # Stage 1 already checked every elaborated port, cell, and wire for 4-state values;
        # Stage 2 strictly verifies every mapped port and live primitive cell pin.
        validate_json(design, _PRIMITIVES, 'mapped', check_netnames=False)
        aig_bytes = (root / 'candidate.aig').read_bytes()
        Path(aig_path).write_bytes(aig_bytes)
        if cache_file is not None:
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_file.with_suffix(f'.tmp.{os.getpid()}')
                tmp.write_bytes(aig_bytes)
                tmp.replace(cache_file)
            except OSError:
                pass
    return parse_aiger(str(aig_path))
