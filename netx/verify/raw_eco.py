"""Raw ECO source views with independent directed assignment boundaries."""
from __future__ import annotations

import json
import subprocess

from netx.circuit.netlist import Netlist, Word
from netx.verify.cec import YOSYS
from netx.verify.rtl_text import validate_text
from netx.verify.source_patch import _binary_combinational, _materialize_connections, _primitive_keywords, _resolve


def raw_module(source, folder, remaining=lambda: 30.):
    normalized, kinds = _primitive_keywords(source.read_bytes().decode())
    validate_text(normalized, 128*1024*1024, allow_processes=False)
    code = folder/'input.v'
    intermediate = folder/'source.il'
    lowered = folder/'source.json'
    code.write_text(normalized)
    script = 'read_verilog -sv -noopt input.v; hierarchy -check -top top; write_rtlil source.il'
    subprocess.run([YOSYS,'-q','-p',script],cwd=folder,check=True,capture_output=True,timeout=remaining())
    il = intermediate.read_text()
    if any(line.startswith('  process ') for line in il.splitlines()):
        raise ValueError('state is outside the raw combinational subset')
    intermediate.write_text(_materialize_connections(il))
    script = ('read_rtlil source.il; hierarchy -check -top top; flatten; '
              'check -assert; scc -expect 0; write_json source.json')
    subprocess.run([YOSYS,'-q','-p',script],cwd=folder,check=True,capture_output=True,timeout=remaining())
    module = json.loads(lowered.read_bytes())['modules']['top']
    _binary_combinational(module)
    return module,kinds


def port_bits(module, direction):
    return {name:port['bits'] for name,port in module['ports'].items() if port['direction']==direction}


def gate_lanes(module):
    lanes = []
    providers = [bit for bits in port_bits(module,'input').values() for bit in bits]
    for cell in module['cells'].values():
        kind = cell['type']
        unary = kind in ('$pos', '$_BUF_', '$not')
        pins = cell['connections']
        names = {'Y','A'} if unary else {'Y','A','B'}
        if set(pins) != names or len({len(bits) for bits in pins.values()}) != 1:
            raise ValueError(f'unsupported primitive lane widths for {kind}')
        lanes.extend((kind,out,pins['A'][index], None if unary else pins['B'][index])
                     for index,out in enumerate(pins['Y']))
        providers.extend(pins['Y'])
    if len(providers)!=len(set(providers)) or any(type(bit) is not int for bit in providers):
        raise ValueError('invalid original drivers')
    known = set(providers) | {'0','1'}
    used = {bit for _,_,left,right in lanes for bit in (left,right) if bit is not None}
    used.update(bit for bits in port_bits(module,'output').values() for bit in bits)
    if not used <= known:
        raise ValueError('undriven functional net in raw source')
    # The raw frontend creates hidden wiring to implement each primitive.
    # Only source-visible names are valid ECO imports and rectification points.
    visible = {bit for wire in module['netnames'].values() if not wire['hide_name']
               for bit in wire['bits'] if type(bit) is int}
    return lanes,sorted(set(providers)|visible),sorted(visible)

_RAW_GATE_KIND = {
    '$pos': 'buf', '$_BUF_': 'buf', '$not': 'not', '$and': 'and',
    '$or': 'or', '$xor': 'xor', '$xnor': 'xnor',
}


def scalar_graph(module):
    """Keep the raw frontend's distinct alias bits and all original drivers."""
    lanes, bits, named = gate_lanes(module)
    graph = Netlist()
    local = {bit: graph.new_net() for bit in bits}
    local.update({'0': graph.get_const(0), '1': graph.get_const(1)})
    graph.in_words = [Word(name, [local[bit] for bit in pins], True)
                      for name, pins in port_bits(module, 'input').items()]
    graph.out_words = [Word(name, [local[bit] for bit in pins], False)
                       for name, pins in port_bits(module, 'output').items()]
    graph.pis = [bit for word in graph.in_words for bit in word.bits]
    graph.pos = [bit for word in graph.out_words for bit in word.bits]
    for kind, out, left, right in lanes:
        inputs = (local[left],) if right is None else (local[left], local[right])
        graph.add_gate(_RAW_GATE_KIND[kind], local[out], inputs)
    return graph, [local[bit] for bit in named]


def named_scalar_graph(module):
    """Bind the raw scalar graph's named bits to legal patch port spellings."""
    graph, named_ids = scalar_graph(module)
    _, _, names = gate_lanes(module)
    local = dict(zip(names, named_ids, strict=True))
    for name, info in module['netnames'].items():
        if info['hide_name']:
            continue
        width = len(info['bits'])
        for lane, bit in enumerate(info['bits']):
            if bit in local:
                index = info.get('offset', 0) + (width - 1 - lane if info.get('upto') else lane)
                label = name if width == 1 else f'{name}[{index}]'
                if _resolve(module, label) != bit:
                    raise ValueError('raw named bit does not round-trip')
                graph.net_names[local[bit]] = label
    if set(named_ids) - graph.net_names.keys():
        raise ValueError('raw graph lacks a legal name for a patch port')
    return graph, local
