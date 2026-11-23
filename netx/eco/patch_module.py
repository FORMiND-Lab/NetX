"""Deliver an ECO repair as a separate patch module instantiated in the implementation.

Many ECO flows hand back the repair as one gate-level module whose outputs
drive the rectification targets and whose inputs read existing implementation
signals, plus the implementation with a single instance of it. This keeps the
original netlist byte-identical apart from that instance, and makes the
resources the patch reads explicit: they are exactly the nets on its input
pins. Gates use Verilog primitives; constants and pass-through outputs are
`buf` gates so every output is driven by a counted gate.
"""
from __future__ import annotations

GATES = ('and', 'or', 'nand', 'nor', 'xor', 'xnor', 'not', 'buf')


def emit(patches, target_names, module='patch', instance='p0'):
    """(module text, instance statement) for `patches` keyed by target name.

    Each patch is a dict with kind, ops [(gate, inputs, output)], support and
    const, as produced by `dataclasses.asdict(netx.eco.session.Patch)`.
    """
    outs = {t: f'o{k}' for k, t in enumerate(target_names)}
    # A patch may read another target's repaired value: that is the module's
    # own output port, never an input reading the target net.
    support = list(dict.fromkeys(s for t in target_names for s in patches[t]['support'] if s not in outs))
    inputs = {s: f'i{k}' for k, s in enumerate(support)}
    ins = {**inputs, **outs}
    body = []
    for t in target_names:
        p = patches[t]
        local = {}

        def ref(x):
            return local.get(x, ins.get(x, x))
        if not p['ops']:
            if p['kind'] == 'const':
                body.append(f"  buf ({outs[t]}, 1'b{p['const']});")
            elif p['kind'] == 'wire' and p['support']:
                body.append(f"  buf ({outs[t]}, {ins[p['support'][0]]});")
            else:
                raise ValueError(f'unsupported patch kind for {t}: {p["kind"]}')
            continue
        for k, (_kind, _ins, out) in enumerate(p['ops']):
            local[out] = outs[t] if k == len(p['ops']) - 1 else f'n_{outs[t]}_{k}'
        for kind, args, out in p['ops']:
            if kind not in GATES:
                raise ValueError(f'unsupported gate {kind}')
            if local[out] != outs[t]:
                body.append(f'  wire {local[out]};')
            body.append(f"  {kind} ({local[out]}, {', '.join(ref(a) for a in args)});")
    ports = list(outs.values()) + list(inputs.values())
    lines = [f"module {module} ({', '.join(ports)});"]
    lines += [f'  output {o};' for o in outs.values()] + [f'  input {i};' for i in inputs.values()]
    lines += body + ['endmodule']
    connections = [f'.{outs[t]}({t})' for t in target_names] + [f'.{inputs[s]}({s})' for s in support]
    return '\n'.join(lines) + '\n', f"{module} {instance} ({', '.join(connections)});"


def minimized(module_text, module='patch', timeout=120.0):
    """(text, report): a patch module with no more gates over the same ports.

    The re-synthesized module is admitted only when SAT proves it equivalent
    to `module_text` port for port. The patch is combinational and reads the
    same nets, so the patched design is unchanged as a function and the
    support cost is unchanged; only the gate count can drop. Any failure keeps
    the original text.
    """
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.eco.patch_minimize import gate_count, minimize_patch_module
    from netx.sat.equiv import equivalent
    try:
        smaller, report = minimize_patch_module(module_text, module, timeout)
    except Exception as exc:  # the minimizer is optional: no Yosys, a timeout
        return module_text, {'status': 'skipped', 'reason': f'{type(exc).__name__}: {exc}'[:300]}
    report = {'original_gates': gate_count(module_text), 'gates': gate_count(smaller),
              'scripts': len(report.get('tried', []))}
    if smaller == module_text or report['gates'] >= report['original_gates']:
        return module_text, {**report, 'gates': report['original_gates'], 'status': 'unchanged'}
    try:
        same = equivalent(parse_verilog_netlist(module_text), parse_verilog_netlist(smaller))
    except Exception as exc:
        return module_text, {**report, 'gates': report['original_gates'], 'status': 'unproved',
                             'reason': f'{type(exc).__name__}: {exc}'[:300]}
    if not same:
        return module_text, {**report, 'gates': report['original_gates'], 'status': 'refuted'}
    return smaller, {**report, 'status': 'proved-equivalent'}


def prune_inputs(module_text, instance):
    """Drop input ports the module body never reads, from the module and the instance.

    Returns (module, instance, removed nets). An unread input does not affect
    any output, so the function is unchanged and the patch reads fewer nets.
    """
    import re
    header = re.search(r'module\s+\w+\s*\(([^)]*)\)\s*;', module_text)
    ports = [p.strip() for p in header.group(1).split(',')]
    inputs = set(re.findall(r'^\s*input\s+(\w+)\s*;', module_text, re.M))
    body = [line for line in module_text.splitlines()
            if re.match(r'\s*(' + '|'.join(GATES) + r')\b', line)]
    read = {name for line in body for name in re.findall(r'\w+', line.split(',', 1)[1] if ',' in line else '')}
    unused = [p for p in ports if p in inputs and p not in read]
    if not unused:
        return module_text, instance, []
    keep = [p for p in ports if p not in unused]
    text = module_text.replace(header.group(0), header.group(0).replace(header.group(1), ', '.join(keep)), 1)
    text = '\n'.join(line for line in text.splitlines()
                     if not any(re.fullmatch(rf'\s*input\s+{p}\s*;', line) for p in unused)) + '\n'
    connections = re.findall(r'\.(\w+)\((\w+)\)', instance)
    removed = [net for port, net in connections if port in unused]
    head = instance[:instance.index('(')]
    instance = head + '(' + ', '.join(f'.{p}({n})' for p, n in connections if p not in unused) + ');'
    return text, instance, removed


def splice(implementation_text, instance):
    """The implementation with `instance` inserted before its last endmodule."""
    position = implementation_text.rindex('endmodule')
    return implementation_text[:position] + instance + '\n' + implementation_text[position:]
