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
    support = list(dict.fromkeys(s for t in target_names for s in patches[t]['support']))
    ins = {s: f'i{k}' for k, s in enumerate(support)}
    outs = {t: f'o{k}' for k, t in enumerate(target_names)}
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
    ports = list(outs.values()) + list(ins.values())
    lines = [f"module {module} ({', '.join(ports)});"]
    lines += [f'  output {o};' for o in outs.values()] + [f'  input {i};' for i in ins.values()]
    lines += body + ['endmodule']
    connections = [f'.{outs[t]}({t})' for t in target_names] + [f'.{ins[s]}({s})' for s in support]
    return '\n'.join(lines) + '\n', f"{module} {instance} ({', '.join(connections)});"


def splice(implementation_text, instance):
    """The implementation with `instance` inserted before its last endmodule."""
    position = implementation_text.rindex('endmodule')
    return implementation_text[:position] + instance + '\n' + implementation_text[position:]
