"""Reduce the gate count of a patch without changing what it reads.

A patch's resource cost depends only on its support signals, so any smaller
circuit over the same inputs computing the same outputs is strictly better.
Yosys/ABC re-synthesize the module with several scripts into two-input
Verilog primitives; the smallest result is returned. Ports are taken from the
same module, so the interface is unchanged. Callers must still check the
patched design (the contest grader does).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile

YOSYS = os.environ.get('NETX_YOSYS', 'yosys')
PRIMITIVES = {'$_AND_': 'and', '$_OR_': 'or', '$_XOR_': 'xor', '$_NAND_': 'nand', '$_NOR_': 'nor',
              '$_XNOR_': 'xnor', '$_NOT_': 'not', '$_BUF_': 'buf'}
GATE_SET = 'AND,NAND,OR,NOR,XOR,XNOR'
SCRIPTS = (
    f'abc -g {GATE_SET}',
    f'abc -g {GATE_SET} -script "+strash;dch;dc2;map"',
    f'abc -g {GATE_SET} -script "+strash;dc2;resub -K 8;dc2;dch -f;map"',
    f'abc -g {GATE_SET} -script "+strash;&get -n;&deepsyn -T {{deepsyn}};&put;dch -f;map"',
    'abc -g AND,OR,XOR',
)


def gate_count(text):
    import re
    return len(re.findall(r'^\s*(?:and|or|nand|nor|xor|xnor|not|buf)\b', text, re.M))


BASE = {'and': 'and', 'nand': 'and', 'or': 'or', 'nor': 'or', 'xor': 'xor', 'xnor': 'xor'}
INVERT = {'and': 'nand', 'or': 'nor', 'xor': 'xnor'}


def _merge(gates, outputs):
    """Collapse single-fanout associative chains into n-input Verilog primitives.

    and(and(a,b),c) -> and(a,b,c); likewise or/xor, and nand/nor/xnor over a
    child of their base kind. not(and(...)) -> nand(...), etc. Each rewrite
    keeps the function and removes one gate, because patch size counts gates.
    """
    changed = True
    while changed:
        changed = False
        fanout = {}
        for _kind, args in gates.values():
            for a in args:
                fanout[a] = fanout.get(a, 0) + 1
        for out, (kind, args) in list(gates.items()):
            if out not in gates:
                continue
            if kind == 'not':
                child = gates.get(args[0])
                if child and child[0] in INVERT and fanout.get(args[0]) == 1 and args[0] not in outputs:
                    gates[out] = [INVERT[child[0]], child[1]]
                    del gates[args[0]]
                    changed = True
                continue
            base = BASE.get(kind)
            if base is None:
                continue
            merged = []
            for a in args:
                child = gates.get(a)
                if (child and child[0] == base and fanout.get(a) == 1 and a not in outputs):
                    merged += child[1]
                    del gates[a]
                    changed = True
                else:
                    merged.append(a)
            gates[out] = [kind, merged]


def _emit(design, module):
    mod = design['modules'][module]
    ports = mod['ports']
    names = {}
    for name, port in ports.items():
        for i, bit in enumerate(port['bits']):
            if isinstance(bit, int):
                names.setdefault(bit, name if len(port['bits']) == 1 else f'{name}[{i}]')
    lines, wires = [], set()
    ref = lambda b: ("1'b" + b) if isinstance(b, str) else names.get(b) or wires.add(b) or f'n{b}'
    gates = {}
    for cell in mod['cells'].values():
        kind = PRIMITIVES.get(cell['type'])
        if kind is None:
            raise ValueError(f'unexpected cell {cell["type"]}')
        c = cell['connections']
        gates[c['Y'][0]] = [kind, [c[p][0] for p in ('A', 'B') if p in c]]
    _merge(gates, {b for p in ports.values() if p['direction'] == 'output' for b in p['bits']})
    body = [f"  {kind} ({ref(out)}, {', '.join(ref(a) for a in args)});" for out, (kind, args) in gates.items()]
    for name, port in ports.items():
        if port['direction'] == 'output':
            for i, bit in enumerate(port['bits']):
                target = name if len(port['bits']) == 1 else f'{name}[{i}]'
                if isinstance(bit, str) or names.get(bit) != target:
                    # A buffer, not an assign: the patch stays gate-level and
                    # a constant or pass-through output is counted as a gate.
                    body.append(f'  buf ({target}, {ref(bit)});')
    order = list(ports)
    lines.append(f"module {module} ({', '.join(order)});")
    for name in order:
        width = len(ports[name]['bits'])
        span = f'[{width - 1}:0] ' if width > 1 else ''
        lines.append(f"  {ports[name]['direction']} {span}{name};")
    lines += [f'  wire n{b};' for b in sorted(wires)] + body + ['endmodule']
    return '\n'.join(lines) + '\n'


def minimize_patch_module(text, module='patch', timeout=120.0):
    """Return (best_text, report). best_text may be the input when nothing is smaller."""
    best, best_gates, tried = text, gate_count(text), []
    if best_gates <= 1:
        return best, {'original_gates': best_gates, 'gates': best_gates, 'tried': [], 'skipped': 'already minimal'}
    # deepsyn's time limit grows with the patch: a few gates need a second or two.
    deepsyn = min(20, max(2, best_gates))
    with tempfile.TemporaryDirectory(prefix='netx-patch-min-') as directory:
        root = Path(directory)
        (root / 'patch.v').write_text(text)
        for script in (x.replace('{deepsyn}', str(deepsyn)) for x in SCRIPTS):
            out = root / 'min.json'
            # A script file, not -p: some Yosys builds split -p command text at commas.
            (root / 'min.ys').write_text('\n'.join([
                'read_verilog patch.v', f'hierarchy -top {module}', 'proc', 'flatten', 'opt -full', 'techmap',
                'opt -fast', script, 'opt_clean -purge', 'write_json min.json']) + '\n')
            out.unlink(missing_ok=True)
            done = subprocess.run([YOSYS, '-Q', '-q', '-s', 'min.ys'], cwd=root, capture_output=True, text=True,
                                  timeout=timeout)
            if done.returncode or not out.exists():
                tried.append({'script': script, 'status': 'failed'})
                continue
            design = json.loads(out.read_text())
            try:
                candidate = _emit(design, module)
            except ValueError as exc:
                tried.append({'script': script, 'status': str(exc)})
                continue
            gates = gate_count(candidate)
            tried.append({'script': script, 'gates': gates})
            if gates < best_gates:
                best, best_gates = candidate, gates
    return best, {'original_gates': gate_count(text), 'gates': best_gates, 'tried': tried}
