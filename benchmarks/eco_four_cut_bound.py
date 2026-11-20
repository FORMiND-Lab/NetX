"""Replay exact four-site ECO exclusions on the original ICCAD 2021 A test09."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import partial
from hashlib import sha256
import json
from math import comb
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from pysat.card import CardEnc, EncType
from pysat.solvers import Cadical300, Kissat404

from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_signed_cut_bound import ordered_lanes, packed_lanes, prepare
from benchmarks.eco_unit_lower_bound import build_query, encode, gate_lanes, port_bits
from benchmarks.public_artifacts import FRAMEWORK, read_exact
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.shared_program import TRUTHS
from netx.sat.engine import Cnf
from netx.verify.source_patch import verify


STATS = ('tested', 'cone_survivors', 'free_survivors', 'signed_survivors')
SOLVERS = {'Cadical300': Cadical300, 'Kissat404': Kissat404}


def exact_binary_sites(cnf, donors, taps, table, *, anchors, region, table_code):
    chosen = {}
    for bit, row in taps.items():
        flag = chosen[bit] = cnf.new_var()
        cnf.gate_or(flag, list(row))
    for bit, state in zip(anchors, region, strict=True):
        cnf.set_const(chosen[bit], state == '1')
    cardinality = CardEnc.equals(list(chosen.values()), bound=4, top_id=cnf.nvars,
                                 encoding=EncType.seqcounter)
    cnf.nvars = cardinality.nv
    for clause in cardinality.clauses:
        cnf.add(clause)
    for index, choices in enumerate(donors[:2]):
        for bit, row in taps.items():
            # This connection has identical inputs and fanouts to leaving
            # the original driver in place. A four-site solution using it
            # would contradict the proved three-site bound.
            cnf.add([-choices[bit], -row[2 * index]])
    if table_code is not None:
        for index, bit in enumerate(table):
            cnf.set_const(bit, bool(table_code & (1 << index)))


def binary_query(raw, samples, anchors, region, table_code=None):
    constraints = partial(exact_binary_sites, anchors=anchors, region=region,
                          table_code=table_code)
    query, _ = build_query(raw['g1.v'], raw['r2.v'], samples, 3, family='binary',
                           root_constraints=constraints)
    digest = sha256(f'p cnf {query.nvars} {len(query.clauses)}\n'.encode())
    for clause in query.clauses:
        digest.update((' '.join(map(str, clause)) + ' 0\n').encode())
    return query, digest.hexdigest()


def binary_replay(raw, samples, anchors, region, expected, table_code=None):
    if region not in ('00', '01', '10', '11') or table_code is not None and table_code not in TRUTHS:
        raise ValueError('invalid binary region or truth-table subset')
    query, digest = binary_query(raw, samples, anchors, region, table_code)
    if digest != expected['cnf_sha256']:
        raise ValueError(f'binary region {region} query SHA-256 differs')
    solvers = expected['unsat_solvers']
    if not solvers or len(set(solvers)) != len(solvers) or set(solvers) - SOLVERS.keys():
        raise ValueError(f'invalid solver list for binary region {region}')
    trials = {}
    for name in solvers:
        start = monotonic()
        with SOLVERS[name](bootstrap_with=query.clauses) as solver:
            satisfiable = solver.solve()
        if satisfiable is not False:
            raise ValueError(f'binary region {region} was not excluded by {name}')
        trials[name] = {'satisfiable': satisfiable, 'seconds': monotonic() - start}
    return {'cnf_sha256': digest, 'trials': trials}


def binary_checks(data, hashes):
    """Bind each published binary query to its recorded original input bank."""
    initial = read_exact(FRAMEWORK / 'eco-cut-cap-test09.json', data['sample_document_sha256'])
    initial = json.loads(initial)
    if initial['source_sha256'] != hashes:
        raise ValueError('initial binary samples use different original sources')
    samples = initial['three_cut_binary']['samples']
    checks = [(region, None, row, samples) for region, row in data['excluded_regions'].items()]
    checks.extend((row['region'], row['truth_code'], row, samples)
                  for row in data['excluded_table_subsets'])
    refinement = data.get('refinement')
    if refinement:
        document = read_exact(FRAMEWORK / 'eco-four-cut-test09-refinement-samples.json',
                              refinement['sample_document_sha256'])
        refined = json.loads(document)
        samples = refined['samples']
        if (refined['source_sha256'] != hashes or len(samples) != refinement['sample_count']
                or len({tuple(sorted(sample.items())) for sample in samples}) != len(samples)):
            raise ValueError('refined binary samples differ from the published source or coverage')
        checks.extend((row['region'], row['truth_code'], row, samples)
                      for row in refinement['excluded_table_subsets'])
    return checks


def signed_partition(binary, payload, expected):
    region, first, end = (expected[key] for key in ('region', 'first', 'end'))
    process = subprocess.run([binary, region, str(first), str(end)], input=payload,
                             text=True, capture_output=True, check=True, timeout=1800)
    *_, counts = map(json.loads, process.stdout.splitlines())
    if counts != expected:
        raise ValueError(f'signed region {region}/{first}..{end} enumeration differs')
    return counts


def validate_cover(partitions, names):
    # The two incumbent wires are fixed or excluded per region. The other
    # names are ordered and each partition owns a disjoint first-site range.
    available = names - 2
    regions = ('00', '01', '10', '11')
    if {row['region'] for row in partitions} != set(regions):
        raise ValueError('signed partitions must cover all four incumbent anchor regions')
    tested = 0
    for region in regions:
        start = 0
        needed = 4 - region.count('1')
        rows = sorted((row for row in partitions if row['region'] == region),
                      key=lambda row: row['first'])
        for row in rows:
            first, end = row['first'], row['end']
            if first != start or not first < end <= available:
                raise ValueError(f'incomplete signed range for region {region}')
            expected = sum(comb(available - 1 - i, needed - 1)
                           for i in range(first, end))
            if expected != row['tested']:
                raise ValueError(f'wrong signed site count for region {region}')
            sequence = [row[key] for key in STATS]
            if not all(a >= b >= 0 for a, b in zip(sequence, sequence[1:])) or sequence[-1]:
                raise ValueError('a purported signed exclusion has inconsistent counts')
            start = end
            tested += expected
        if start != available:
            raise ValueError(f'uncovered signed suffix for region {region}')
    if tested != comb(names, 4):
        raise ValueError('signed partitions do not cover every four-site topology')


def prove_compaction(module):
    """Compare original drivers with all named fanouts independently overridden."""
    lanes, bits, named = gate_lanes(module)
    inputs = port_bits(module, 'input')
    outputs = [int(bit) for pins in port_bits(module, 'output').values() for bit in pins]
    ordered, _, _ = ordered_lanes(module, inputs)
    compact = packed_lanes(ordered, named, outputs, True)
    boundaries = {bit: 1 << i for i, bit in enumerate(named)}

    def named_fanins(gates):
        old = dict.fromkeys(boundaries, 0)
        for out, fanins in gates:
            mask = 0
            for bit in fanins:
                mask |= boundaries[bit] if bit in boundaries else old.get(bit, 0)
            old[out] = mask
        return [old[bit] for bit in named]

    original_paths = named_fanins(
        (out, (a,) if kind in (0, 1) else (a, b)) for kind, out, a, b in ordered)
    compact_paths = named_fanins(
        (out, (a >> 1,) if kind == 0 else (a >> 1, b >> 1)) for kind, out, a, b, _ in compact)
    if original_paths != compact_paths:
        raise ValueError('compact packing changed named reachability')
    cnf = Cnf()
    zero = cnf.new_var()
    cnf.set_const(zero, False)
    forced = {bit: cnf.new_var() for bit in named}
    primary = {bit: cnf.new_var() for pins in inputs.values() for bit in pins}
    original = {bit: cnf.new_var() for bit in bits if bit not in primary}
    original.update(primary)
    original.update({'0': zero, '1': -zero})
    encode(cnf, lanes, original, {**original, **forced})

    compact_old = {out: cnf.new_var() for _, out, *_ in compact}
    compact_old.update(primary)
    compact_old.update({0: zero, 1: -zero})
    live = {**compact_old, **forced}
    for kind, out, a, b, phase in compact:
        left = -live[a >> 1] if a & 1 else live[a >> 1]
        right = -live[b >> 1] if b & 1 else live[b >> 1]
        result = -compact_old[out] if phase else compact_old[out]
        if kind == 0:
            cnf.eq(result, left)
        elif kind == 2:
            cnf.gate_and(result, [left, right])
        elif kind == 3:
            cnf.gate_or(result, [left, right])
        else:
            cnf.gate_xor2(-result if kind == 5 else result, left, right)

    checked = sorted(set(named) | set(outputs))
    different = []
    for bit in checked:
        if bit in (0, 1):
            continue
        flag = cnf.new_var()
        cnf.gate_xor2(flag, original[bit], compact_old[bit])
        different.append(flag)
    cnf.add(different)
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        if solver.solve() is not False:
            raise ValueError('compact packing changed an original driver')
    return {'status': 'proved', 'compared_drivers': len(different),
            'preserves_named_fanins': True, 'original_lanes': len(lanes),
            'compact_lanes': len(compact)}


def signed_replay(raw, samples, anchors, evidence, cxx, jobs):
    payload, names = prepare(raw['g1.v'], raw['r2.v'], samples, anchors=anchors)
    digest = sha256(payload.encode()).hexdigest()
    if digest != evidence['packed_input_sha256'] or names != evidence['named_bits']:
        raise ValueError('four-site signed query SHA-256 differs')
    validate_cover(evidence['partitions'], names)
    compaction = prove_compaction(raw['g1.v'])
    native = Path(__file__).with_name('eco_signed_cut_bound.cpp')
    prefix, _ = prepare(raw['g1.v'], raw['r2.v'],
                        samples[:evidence['positive_control']['sample_count']], anchors=anchors)
    original, _ = prepare(raw['g1.v'], raw['r2.v'], samples, anchors=anchors, compact=False)
    with TemporaryDirectory(prefix='netx-eco-four-cut-') as folder:
        binary = Path(folder) / 'audit'
        subprocess.run([cxx, '-std=c++17', '-DNETX_ECO_CUTS=4', '-O3', '-Wall',
                        '-Wextra', '-Werror', native, '-o', binary], check=True, timeout=60)
        positive = signed_partition(binary, prefix, evidence['positive_control']['counts'])
        if positive['signed_survivors'] < 1:
            raise ValueError('four-site positive control needs a surviving topology')
        unfused = signed_partition(binary, original, evidence['unfused_control'])
        run = partial(signed_partition, binary, payload)
        with ThreadPoolExecutor(jobs) as pool:
            rows = list(pool.map(run, evidence['partitions']))
    return {'packed_input_sha256': digest, 'named_bits': names, 'positive_control': positive,
            'compaction_proof': compaction,
            'unfused_control': unfused, 'partitions': rows,
            'totals': {key: sum(row[key] for row in rows) for key in STATS},
            'excluded': True}


def verified_incumbent(corpus, evidence, hashes):
    digest = evidence['incumbent_sha256']
    patch = read_exact(FRAMEWORK / 'artifacts/iccad2021-a/test09.v', digest)
    outputs = parse_verilog_netlist(patch).out_words
    if (any(word.width != 1 for word in outputs)
            or {word.name for word in outputs} != set(evidence['anchors'])
            or eco_patch_cost(patch)['cost'] != 4):
        raise ValueError('the incumbent artifact differs in cost or rectification sites')
    proof = verify(corpus / 'g1.v', corpus / 'r2.v', patch, 120.)
    if (proof['status'] != 'proved' or proof['artifact_sha256'] != digest
            or proof['source_sha256'] != hashes):
        raise ValueError('the incumbent did not pass fresh original-source verification')
    return {'status': proof['status'], 'cost': 4, 'artifact_sha256': digest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cxx', default='c++')
    parser.add_argument('--jobs', type=int, default=4, help='concurrent native ranges or binary queries')
    parser.add_argument('--section', choices=('all', 'signed', 'binary'), default='all')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')

    evidence = json.loads((FRAMEWORK / 'eco-four-cut-test09.json').read_bytes())
    if (evidence['schema'] != 'netx.eco.four-cut.v1' or evidence['case'] != 'test09'
            or evidence['exact_cuts'] != 4 or evidence['max_cost'] != 3):
        raise ValueError('unsupported four-cut receipt')
    corpus, hashes, raw = load_originals(evidence['case'])
    if hashes != evidence['source_sha256']:
        raise ValueError('raw sources differ from the four-cut receipt')
    anchors = []
    for name in evidence['anchors']:
        bits = raw['g1.v']['netnames'][name]['bits']
        if len(bits) != 1:
            raise ValueError('each incumbent anchor must be scalar')
        anchors.append(bits[0])

    report = {'case': evidence['case'], 'source_sha256': hashes, 'anchors': evidence['anchors'],
              'incumbent': verified_incumbent(corpus, evidence, hashes)}
    if args.section != 'binary':
        data = evidence['signed']
        sample_doc = read_exact(FRAMEWORK / 'eco-signed-three-cut-test09.json',
                                data['sample_document_sha256'])
        report['signed'] = signed_replay(raw, json.loads(sample_doc)['samples'],
                                         anchors, data, args.cxx, args.jobs)
    if args.section != 'signed':
        checks = binary_checks(evidence['binary'], hashes)
        if not checks:
            raise ValueError('binary replay needs at least one recorded solver query')
        # The binary solver bindings may hold the Python GIL through solve.
        # Each process rebuilds and replays one exact query independently.
        with ProcessPoolExecutor(max_workers=min(args.jobs, len(checks))) as pool:
            futures = [pool.submit(binary_replay, raw, samples, anchors, region, row, code)
                       for region, code, row, samples in checks]
            answers = [future.result() for future in futures]
        report['binary'] = {
            region: answer for (region, code, _, _), answer in zip(checks, answers, strict=True)
            if code is None
        }
        remaining = {
            region: set(TRUTHS)
            for region in sorted({'00', '01', '10', '11'} - report['binary'].keys())
        }
        subsets = []
        for (region, code, _, _), answer in zip(checks, answers, strict=True):
            if code is not None:
                subsets.append(dict(answer, region=region, truth_code=code))
                remaining[region].remove(code)
        report['binary_table_subsets'] = subsets
        report['binary_remaining_truth_codes'] = {
            region: sorted(codes) for region, codes in remaining.items() if codes
        }
    output = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(output)
    print(output, end='')


if __name__ == '__main__':
    main()
