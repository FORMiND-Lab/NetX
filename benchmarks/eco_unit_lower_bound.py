"""Check low-cost ICCAD2021-A lower bounds against raw sources."""
from __future__ import annotations

import argparse
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from pysat.card import CardEnc, EncType
from pysat.solvers import Cadical195, Glucose4

from benchmarks.paired_eco import organizer_sources
from benchmarks.public_artifacts import FRAMEWORK, ROOT, read_exact
from netx.circuit.netlist import Netlist, Word
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.constant_repair import _values
from netx.eco.shared_program import encode as encode_shared, selectors
from netx.sat.engine import Cnf
from netx.verify.cec import YOSYS
from netx.verify.rtl_text import validate_text
from netx.verify.source_patch import (
    _binary_combinational, _interface, _materialize_connections, _primitive_keywords, verify,
)


def raw_module(source, folder):
    normalized, kinds = _primitive_keywords(source.read_bytes().decode())
    validate_text(normalized, 128*1024*1024, allow_processes=False)
    code = folder/'input.v'
    intermediate = folder/'source.il'
    lowered = folder/'source.json'
    code.write_text(normalized)
    script = 'read_verilog -sv -noopt input.v; hierarchy -check -top top; write_rtlil source.il'
    subprocess.run([YOSYS,'-q','-p',script],cwd=folder,check=True,capture_output=True,timeout=30)
    il = intermediate.read_text()
    if any(line.startswith('  process ') for line in il.splitlines()):
        raise ValueError('state is outside the raw combinational subset')
    intermediate.write_text(_materialize_connections(il))
    script = ('read_rtlil source.il; hierarchy -check -top top; flatten; '
              'check -assert; scc -expect 0; write_json source.json')
    subprocess.run([YOSYS,'-q','-p',script],cwd=folder,check=True,capture_output=True,timeout=30)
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


def encode(cnf, lanes, raw, live):
    for kind, out, left, right in lanes:
        output = raw[out]
        a = live[left]
        if kind in ('$pos','$_BUF_','$not'):
            cnf.eq(output, -a if kind=='$not' else a)
        elif kind=='$and':
            cnf.gate_and(output,[a,live[right]])
        elif kind=='$or':
            cnf.gate_or(output,[a,live[right]])
        else:
            cnf.gate_xor2(-output if kind=='$xnor' else output,a,live[right])


def _one_donor(cnf, named):
    """Choose one declared old value or one Boolean literal, in input order."""
    donors = {bit:cnf.new_var() for bit in [*named,'0','1']}
    cnf.add(list(donors.values()))
    previous = None
    for selector in donors.values():
        if previous is not None:
            cnf.add([-previous,-selector])
            prefix = cnf.new_var()
            cnf.gate_or(prefix,[previous,selector])
            previous = prefix
        else:
            previous = selector
    return donors


def _root_program(cnf, lanes, bits, named, count):
    """Encode ordered roots and the dependencies after source rewiring."""
    donors = [_one_donor(cnf, named) for _ in range(count)]
    use_binary = cnf.new_var() if count == 3 else None
    binary_table = tuple(cnf.new_var() for _ in range(4)) if use_binary is not None else ()
    taps = {bit:tuple(cnf.new_var() for _ in range(2 * count)) for bit in named}
    for flags in taps.values():
        for left, right in combinations(flags, 2):
            cnf.add([-left,-right])

    # Each root may depend on earlier roots. Acyclic patches admit this order.
    # A binary root using both original donors follows them in the order.
    for index, choices in enumerate(donors):
        needed = {bit:cnf.new_var() for bit in bits}
        for _, out, left, right in lanes:
            for bit in (left,right):
                if bit not in needed:
                    continue
                # A tap has its own driver. Follow the old driver only where
                # that wire is not tapped, or where it is the old donor itself.
                cnf.add([-needed[out], *taps.get(out, ()), needed[bit]])
                if out in choices:
                    binary_guard = (use_binary,) if use_binary is not None and index == 2 else ()
                    cnf.add([-choices[out], *binary_guard, needed[bit]])
        for bit, flags in taps.items():
            for flag in flags[2*index:]:
                cnf.add([-needed[bit],-flag])
    return donors, taps, use_binary, binary_table


def _limit_taps(cnf, taps, max_cuts):
    selected = []
    for flags in taps.values():
        active = cnf.new_var()
        cnf.gate_or(active, list(flags))
        selected.append(active)
    encoded = CardEnc.atmost(lits=selected, bound=max_cuts, top_id=cnf.nvars,
                             encoding=EncType.seqcounter)
    cnf.nvars = max(cnf.nvars, encoded.nv)
    for clause in encoded.clauses:
        cnf.add(clause)


def _restrict_family(cnf, family, donors, taps, use_binary, table):
    """Partition cost-three programs into unary and essential binary families."""
    cnf.set_const(use_binary, family == 'binary')
    if family == 'unary':
        for bit in table:
            cnf.set_const(bit, False)
        return

    # A constant or duplicated operand makes a binary root unary. An
    # unused binary root can also be removed. Those programs fit the other
    # family. Complementing the table and all its taps preserves behavior.
    cnf.set_const(donors[2]['0'], True)
    for bit, selector in donors[0].items():
        if bit in ('0', '1'):
            cnf.set_const(selector, False)
            cnf.set_const(donors[1][bit], False)
        else:
            cnf.add([-selector, -donors[1][bit]])
    cnf.add([flag for flags in taps.values() for flag in flags[4:]])
    essential = (1, 2, 4, 6, 7)
    for code in range(16):
        if code not in essential:
            cnf.add([-bit if code & (1 << index) else bit for index, bit in enumerate(table)])


_RAW_GATE_KIND = {
    '$pos': 'buf', '$_BUF_': 'buf', '$not': 'not', '$and': 'and',
    '$or': 'or', '$xor': 'xor', '$xnor': 'xnor',
}


def _raw_scalar_graph(module):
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


def _validate_sample(sample, ports):
    if set(sample) != set(ports) or any(
        type(value) is not int or not 0 <= value < 1 << len(ports[name])
        for name, value in sample.items()
    ):
        raise ValueError('invalid original PI sample')


def _four_unit_query(g1, r2, samples, max_cuts):
    # With four material units, genuine binary behavior uses either three
    # leaves and one binary root or two leaves and at most two such roots.
    # Every function of at most two leaves has a direct truth table. Feed
    # each essential root directly from its two leaves, preserving its
    # dependencies. The shared program permits old drivers to read earlier
    # repairs, including repairs fed by such a root.
    source, named = _raw_scalar_graph(g1)
    target, _ = _raw_scalar_graph(r2)
    if not 1 <= len(named) <= 512 or set(named) - (set(source.pis) | set(source.driver_map())):
        raise ValueError('the four-unit audit needs at most 512 original named, driven bits')
    cnf = Cnf()
    program = selectors(cnf, source, named, named, source_slots=4, gate_slots=2,
                        max_cost=4, max_repairs=min(len(named), max_cuts or len(named)))
    pi_ports = port_bits(g1, 'input')
    for sample in samples:
        _validate_sample(sample, pi_ports)
        inputs = {}
        for word in source.in_words:
            for index, bit in enumerate(word.bits):
                inputs[bit] = cnf.new_var()
                cnf.set_const(inputs[bit], bool(sample[word.name] >> index & 1))
        expected = _values(target, sample)
        patched = encode_shared(cnf, program, inputs, source, named, named)
        for word in source.out_words:
            for index, bit in enumerate(word.bits):
                cnf.set_const(patched[bit], bool(expected[word.name][0] >> index & 1))
    return cnf, len(named)


def build_query(g1, r2, samples, limit, *, max_cuts=None, family=None, root_constraints=None):
    if type(limit) is not int or limit not in (0, 1, 2, 3, 4) or not samples:
        raise ValueError('an explicit cost cap from zero to four and PI samples are required')
    if _interface(g1)!=_interface(r2):
        raise ValueError('raw G1/R2 interface mismatch')
    if max_cuts is not None and (type(max_cuts) is not int or max_cuts < 1):
        raise ValueError('the cut bound must be a positive integer')
    if family is not None and (limit != 3 or family not in ('unary', 'binary')):
        raise ValueError('choose unary or binary at cost three')
    if root_constraints is not None and limit != 3:
        raise ValueError('root constraints require a cost-three query')
    if limit == 4:
        return _four_unit_query(g1, r2, samples, max_cuts)
    g1_lanes,g1_bits,named = gate_lanes(g1)
    r2_lanes,r2_bits,_ = gate_lanes(r2)
    g1_pi,g1_po = port_bits(g1,'input'),port_bits(g1,'output')
    r2_pi,r2_po = port_bits(r2,'input'),port_bits(r2,'output')
    cnf = Cnf()
    zero = cnf.new_var()
    cnf.set_const(zero,False)
    donors = []
    taps = {}
    use_binary = None
    binary_table = ()
    if limit == 1:
        choices = _one_donor(cnf, named)
        donors.append(choices)
        for bit in named:
            positive,negative = cnf.new_var(),cnf.new_var()
            cnf.add([-positive,-negative])
            taps[bit] = positive,negative
        # With one root, any tap in the donor's old fanin creates a cycle.
        needed = {bit:cnf.new_var() for bit in g1_bits}
        for _,out,left,right in g1_lanes:
            for bit in (left,right):
                if bit in needed:
                    cnf.add([-needed[out],needed[bit]])
                    if out in choices:
                        cnf.add([-choices[out],needed[bit]])
        for bit,flags in taps.items():
            for flag in flags:
                cnf.add([-needed[bit],-flag])
    elif limit >= 2:
        donors, taps, use_binary, binary_table = _root_program(cnf, g1_lanes, g1_bits, named, limit)
    if root_constraints is not None:
        root_constraints(cnf, donors, taps, binary_table)
    if family is not None:
        _restrict_family(cnf, family, donors, taps, use_binary, binary_table)
    if max_cuts is not None and max_cuts < len(taps):
        _limit_taps(cnf, taps, max_cuts)

    for sample in samples:
        _validate_sample(sample, g1_pi)
        original = {bit:cnf.new_var() for bit in g1_bits}
        golden = {bit:cnf.new_var() for bit in r2_bits}
        original.update({'0':zero,'1':-zero})
        golden.update({'0':zero,'1':-zero})
        for pins,values in [(g1_pi,original),(r2_pi,golden)]:
            for name,bits in pins.items():
                for lane,bit in enumerate(bits):
                    cnf.set_const(values[bit],bool(sample[name] & (1<<lane)))

        repaired = dict(original)
        if donors:
            root_literals = []
            for index, choices in enumerate(donors):
                shared = cnf.new_var()
                binary_guard = (use_binary,) if use_binary is not None and index == 2 else ()
                for bit,selector in choices.items():
                    value = original[bit]
                    cnf.add([*binary_guard,-selector,-shared,value])
                    cnf.add([*binary_guard,-selector,shared,-value])
                root_literals.extend((shared,-shared))
            if use_binary is not None:
                first, second, output = root_literals[::2]
                for state, value in enumerate(binary_table):
                    gates = [-use_binary, -first if state & 1 else first,
                             -second if state & 2 else second]
                    cnf.add([*gates,-output,value])
                    cnf.add([*gates,output,-value])
            for bit,flags in taps.items():
                value = original[bit]
                live = repaired[bit] = cnf.new_var()
                cnf.add([*flags,-live,value])
                cnf.add([*flags,live,-value])
                for flag, root in zip(flags,root_literals,strict=True):
                    cnf.add([-flag,-live,root])
                    cnf.add([-flag,live,-root])
        encode(cnf,g1_lanes,original,repaired)
        encode(cnf,r2_lanes,golden,golden)
        for name,left in g1_po.items():
            for a,b in zip(left,r2_po[name],strict=True):
                cnf.eq(repaired[a],golden[b])
    return cnf,len(named)


def check_case(case, samples, limit):
    with TemporaryDirectory(prefix='netx-eco-unit-lower-bound-') as temp:
        raw = {}
        normalizations = {}
        for name in ('g1.v','r2.v'):
            subdir = Path(temp)/name
            subdir.mkdir()
            raw[name],normalizations[name] = raw_module(case/name,subdir)
    query,modeled_bits = build_query(raw['g1.v'],raw['r2.v'],samples,limit)
    dimacs = f'p cnf {query.nvars} {len(query.clauses)}\n'
    dimacs += ''.join(' '.join(map(str,clause))+' 0\n' for clause in query.clauses)
    answers = {}
    for engine in (Cadical195,Glucose4):
        now = monotonic()
        with engine(bootstrap_with=query.clauses) as solver:
            answers[engine.__name__] = {'satisfiable':solver.solve(),'seconds':monotonic()-now}
    return {'case':case.name,'max_cost':limit, 'sources_sha256':{
              name:sha256((case/name).read_bytes()).hexdigest() for name in raw},
            'primitive_keyword_normalization':normalizations, 'samples':samples,
            'modeled_original_bits':modeled_bits,'variables':query.nvars,'clauses':len(query.clauses),
            'dimacs_sha256':sha256(dimacs.encode()).hexdigest(),'sat_results':answers,
            'status':'cost_excluded' if all(row['satisfiable'] is False for row in answers.values()) else 'not_excluded'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', action='append', help='case to check, repeat for more cases')
    parser.add_argument('--out', type=Path, help='also save the fresh lower bounds and patch checks')
    args = parser.parse_args()
    evidence = json.loads((FRAMEWORK / 'eco-unit-cost-lower-bounds.json').read_bytes())
    if evidence['schema'] not in ('netx.eco.unit-cost-lower-bounds.v1', 'netx.eco.cost-lower-bounds.v2'):
        raise ValueError('unsupported lower-bound report')
    catalog = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())
    published = {row['case']:row for row in catalog['ICCAD2021-A']['rows']}
    recorded = {row['case']:row for row in evidence['cases']}
    if len(recorded) != len(evidence['cases']) or set(recorded) != set(published):
        raise ValueError('incomplete lower-bound report')
    cases = sorted(set(args.case or recorded))
    if set(cases)-set(recorded):
        parser.error('unknown ICCAD2021-A case')
    originals = organizer_sources()

    results = []
    for case in cases:
        reference = recorded[case]
        baseline = published[case]
        corpus = ROOT / 'benchmarks' / 'iccad21' / case
        sources = {key:originals[case][key] for key in ('g1.v','r2.v')}
        if sources != reference['sources_sha256']:
            raise ValueError(f'{case}: recorded bounds refer to different original inputs')
        for filename, fingerprint in sources.items():
            read_exact(corpus/filename, fingerprint)

        lower = check_case(corpus, reference['samples'], reference['max_cost'])
        if lower['sources_sha256'] != sources:
            raise ValueError(f'{case}: replay did not use the archived original inputs')
        patch_hash = baseline['netx_patch_sha256']
        patch = read_exact(FRAMEWORK / 'artifacts' / 'iccad2021-a' / f'{case}.v', patch_hash)
        cost = eco_patch_cost(patch)['cost']
        if cost != baseline['netx_cost']:
            raise ValueError(f'{case}: published patch cost does not match the artifact')
        proof = verify(corpus/'g1.v',corpus/'r2.v',patch,120.)
        upper = proof.get('status')=='proved' and proof['artifact_sha256']==patch_hash and proof['source_sha256']==sources
        excluded = lower['status']=='cost_excluded'
        if upper and excluded and cost <= lower['max_cost']:
            raise ValueError(f'{case}: lower bound contradicts the verified patch')
        minimal = upper and excluded and lower['max_cost'] + 1 == cost
        results.append({'case':case,'lower_bound_query':lower,'verified_patch_cost':cost if upper else None,
                        'patch_sha256':patch_hash,'patch_proof_status':proof['status'],'optimal':minimal})
    report = {'cases':results,'optimal_cases':[row['case'] for row in results if row['optimal']]}
    encoded = json.dumps(report,indent=2)+'\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded,end='')
    return 0 if all(row['verified_patch_cost'] is not None and
                    row['lower_bound_query']['status']=='cost_excluded' for row in results) else 1


if __name__ == '__main__':
    raise SystemExit(main())
