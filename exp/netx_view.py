"""Derive an anonymous combinational diagnostic view using public inputs only.

State outputs become independent q inputs. This does not replace the full
reset-based equivalence obligation on the original DUT.
"""
import argparse
import json
from pathlib import Path
import subprocess


def make_view(netlist, cells, directory):
    directory.mkdir(parents=True, exist_ok=True)
    script = (f'read_verilog -sv {json.dumps(str(cells.resolve()))} {json.dumps(str(netlist.resolve()))}\n'
              'hierarchy -check -top original\nproc\nflatten\nopt -nosdff -nodffe\n'
              'async2sync\ndffunmap\ntechmap\nopt_clean\ndelete t:$scopeinfo\nwrite_json view.json\n')
    (directory / 'view.ys').write_text(script)
    run = subprocess.run(['yosys', '-Q', '-T', '-s', 'view.ys'], cwd=directory,
                         capture_output=True, text=True, timeout=180)
    (directory / 'view.log').write_text(run.stdout + run.stderr)
    if run.returncode:
        raise ValueError(run.stdout[-2000:] + run.stderr[-2000:])
    module = json.loads((directory / 'view.json').read_text())['modules']['original']
    gates, states = [], []
    for cell in module['cells'].values():
        if cell['type'] == '$_DFF_P_':
            states.append(cell)
        elif cell['type'] in {'$_NOT_', '$_AND_', '$_OR_', '$_XOR_', '$_XNOR_', '$_MUX_'}:
            gates.append(cell)
        else:
            raise ValueError('Unsupported diagnostic cell: ' + cell['type'])
    bits = sorted({b for cell in module['cells'].values() for v in cell['connections'].values() for b in v
                   if isinstance(b, int)} | {b for p in module['ports'].values() for b in p['bits'] if isinstance(b, int)})
    bit = lambda b: f'w{b}' if isinstance(b, int) else "1'b" + b
    ports = list(module['ports']) + [f'q{i}' for i in range(len(states))] + [f'd{i}' for i in range(len(states))]
    lines = ['// Diagnostic arbitrary-state view, not a sequential equivalence result.',
             'module diagnostic(' + ','.join(ports) + ');']
    for name, port in module['ports'].items():
        width = len(port['bits'])
        lines.append(f"{port['direction']} [{width-1}:0] {name};")
        for i, b in enumerate(port['bits']):
            left, right = (bit(b), f'{name}[{i}]') if port['direction'] == 'input' else (f'{name}[{i}]', bit(b))
            lines.append(f'assign {left} = {right};')
    lines += [f'wire w{b};' for b in bits]
    for i, state in enumerate(states):
        con = state['connections']
        lines += [f'input q{i}; output d{i};', f'assign {bit(con["Q"][0])} = q{i};',
                  f'assign d{i} = {bit(con["D"][0])};']
    for i, cell in enumerate(gates):
        c = {p: bit(v[0]) for p, v in cell['connections'].items()}
        kind = cell['type'][2:-1].lower()
        if kind == 'mux':
            lines += [f'wire m{i}n, m{i}a, m{i}b;', f'not mn{i} (m{i}n, {c["S"]});',
                      f'and ma{i} (m{i}a, {c["A"]}, m{i}n);', f'and mb{i} (m{i}b, {c["B"]}, {c["S"]});',
                      f'or mo{i} ({c["Y"]}, m{i}a, m{i}b);']
        else:
            pins = [c['Y'], c['A']] + ([c['B']] if 'B' in c else [])
            lines.append(kind + f' g{i} (' + ', '.join(pins) + ');')
    lines.append('endmodule')
    result = directory / 'diagnostic.v'
    result.write_text('\n'.join(lines) + '\n')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, nargs='?', default=Path('view'))
    args = parser.parse_args()
    print(make_view(Path('netlist.v'), Path('cells.v'), args.directory).resolve())
