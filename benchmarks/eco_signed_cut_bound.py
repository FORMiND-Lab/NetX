"""Replay the exact three-site signed ECO lower bound on the organizer's sources."""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from io import StringIO
import json
from math import comb
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_unit_lower_bound import _validate_sample, gate_lanes, port_bits
from benchmarks.public_artifacts import FRAMEWORK, read_exact
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import verify


GATES = {'$pos': 0, '$_BUF_': 0, '$not': 1, '$and': 2, '$or': 3, '$xor': 4, '$xnor': 5}


def ordered_lanes(module, inputs):
    lanes, bits, named = gate_lanes(module)
    available = {bit for pins in inputs.values() for bit in pins} | {'0', '1', None}
    remaining = list(lanes)
    ordered = []
    while remaining:
        pending = []
        for kind, output, a, b in remaining:
            if a in available and b in available:
                ordered.append((GATES[kind], output, int(a), int(b) if b is not None else 0))
                available.add(output)
            else:
                pending.append((kind, output, a, b))
        if len(pending) == len(remaining):
            raise ValueError('the original circuit was not acyclic')
        remaining = pending
    if not set(named) <= available:
        raise ValueError('every named donor and cut must have an original driver')
    return ordered, bits, named


def sample_inputs(ports, samples, states=8):
    """Repeat each original input value across all its forced cut assignments."""
    mask = (1 << states) - 1
    return {bit: sum(mask << (states * i) for i, sample in enumerate(samples)
                     if sample[name] & (1 << lane))
            for name, pins in ports.items() for lane, bit in enumerate(pins)}


def golden_values(lanes, inputs, full):
    values = {0: 0, 1: full, **inputs}
    for kind, out, a, b in lanes:
        left, right = values[a], values[b]
        values[out] = (left, left ^ full, left & right, left | right,
                       left ^ right, left ^ right ^ full)[kind]
    return values


def packed_lanes(lanes, named, outputs, compact):
    """Fold hidden-only unary lanes and hidden drivers with one named alias."""
    visible = set(named) | set(outputs)
    aliases = {}
    encoded = {}
    for kind, out, a, b in lanes:
        left = aliases.get(a, 2 * a)
        right = aliases.get(b, 2 * b)
        if kind in (0, 1):
            left ^= kind
            right = 0
            if compact and out not in visible:
                aliases[out] = left
                continue
            kind = 0
        encoded[out] = (kind, out, left, right, 0)
    if compact:
        counts = Counter(bit for kind, _, a, b, _ in encoded.values()
                         for bit in ((a >> 1,) if kind == 0 else (a >> 1, b >> 1)))
        drops = set()
        for kind, out, left, _, _ in list(encoded.values()):
            source = left >> 1
            if (kind == 0 and out in visible and source not in visible and counts[source] == 1
                    and source in encoded and encoded[source][0] != 0):
                src_kind, _, a, b, negated = encoded[source]
                encoded[out] = (src_kind, out, a, b, negated ^ (left & 1))
                drops.add(source)
        for signal in drops:
            del encoded[signal]
    return list(encoded.values())


def prepare(g1, r2, samples, *, anchors=(), compact=True):
    g1_inputs, r2_inputs = (port_bits(module, 'input') for module in (g1, r2))
    g1_outputs, r2_outputs = (port_bits(module, 'output') for module in (g1, r2))
    if ({name: len(bits) for name, bits in g1_inputs.items()} !=
            {name: len(bits) for name, bits in r2_inputs.items()}
            or {name: len(bits) for name, bits in g1_outputs.items()} !=
            {name: len(bits) for name, bits in r2_outputs.items()}):
        raise ValueError('original interfaces differ')
    states = 16 if anchors else 8
    batch_size = 64 // states
    if not 1 <= len(samples) <= 32 * batch_size:
        raise ValueError('too few or too many original input assignments')
    for sample in samples:
        _validate_sample(sample, g1_inputs)
    g1_lanes, bits, named = ordered_lanes(g1, g1_inputs)
    r2_lanes, _, _ = ordered_lanes(r2, r2_inputs)
    inputs = [bit for pins in g1_inputs.values() for bit in pins]
    outputs = [(int(a), int(b)) for name, pins in g1_outputs.items()
               for a, b in zip(pins, r2_outputs[name], strict=True)]
    if anchors:
        if len(anchors) != 2 or len(set(anchors)) != 2 or set(anchors) - set(named):
            raise ValueError('the four-cut partition needs two distinct named anchors')
        g1_lanes = packed_lanes(g1_lanes, named, (a for a, _ in outputs), compact)
    batches = [samples[i:i + batch_size] for i in range(0, len(samples), batch_size)]
    encoded = StringIO()
    print(max(bits) + 1, len(named), len(g1_lanes), len(inputs), len(outputs),
          len(batches), *anchors, file=encoded)
    print(*named, file=encoded)
    for lane in g1_lanes:
        print(*lane, file=encoded)
    print(*inputs, file=encoded)
    print(*(left for left, _ in outputs), file=encoded)
    for batch in batches:
        full = (1 << (states * len(batch))) - 1
        original = sample_inputs(g1_inputs, batch, states)
        golden = golden_values(r2_lanes, sample_inputs(r2_inputs, batch, states), full)
        print(len(batch), file=encoded)
        print(*(original[bit] for bit in inputs), file=encoded)
        print(*(golden[right] for _, right in outputs), file=encoded)
    return encoded.getvalue(), len(named)


def search(binary, payload, names):
    command = subprocess.run([binary], input=payload, text=True, capture_output=True,
                             check=True, timeout=120)
    report = json.loads(command.stdout)
    tested = report['site_triples']
    abstract = report['triples_with_free_cut_values']
    signed = report['triples_with_acyclic_signed_donors']
    if tested != comb(names, 3) or not 0 <= signed <= abstract <= tested:
        raise ValueError('incomplete or inconsistent native enumeration')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cxx', default='c++', help='C++17 compiler executable')
    parser.add_argument('--out', type=Path, help='also write the fresh replay result')
    args = parser.parse_args()
    receipt = json.loads((FRAMEWORK / 'eco-signed-three-cut-test09.json').read_bytes())
    if (receipt['schema'] != 'netx.eco.signed-three-cut.v1' or receipt['case'] != 'test09'
            or receipt['max_cost'] != 3 or receipt['exact_cuts'] != 3):
        raise ValueError('unsupported signed lower-bound receipt')
    corpus, hashes, raw = load_originals(receipt['case'])
    if hashes != receipt['source_sha256']:
        raise ValueError('raw sources differ from the audit receipt')
    payload, names = prepare(raw['g1.v'], raw['r2.v'], receipt['samples'])
    digest = sha256(payload.encode()).hexdigest()
    if digest != receipt['enumeration_input_sha256'] or names != receipt['named_bits']:
        raise ValueError('the native query differs from the recorded raw-source query')
    native = Path(__file__).with_name('eco_signed_cut_bound.cpp')
    control = receipt['positive_control']
    sample_count = control['sample_count']
    if not 1 <= sample_count < len(receipt['samples']):
        raise ValueError('positive control must be a proper prefix of the proof assignments')
    prefix, prefix_names = prepare(raw['g1.v'], raw['r2.v'], receipt['samples'][:sample_count])
    with TemporaryDirectory(prefix='netx-eco-signed-cut-') as folder:
        binary = Path(folder) / 'audit'
        subprocess.run([args.cxx, '-std=c++17', '-O3', '-Wall', '-Wextra', '-Werror',
                        native, '-o', binary], check=True, timeout=60)
        positive = search(binary, prefix, prefix_names)
        if positive != control['enumeration'] or positive['triples_with_acyclic_signed_donors'] == 0:
            raise ValueError('positive control did not reproduce the expected candidates')
        result = search(binary, payload, names)
    matches = result == receipt['enumeration']
    patch_sha = receipt['upper_bound_patch_sha256']
    patch = read_exact(FRAMEWORK / 'artifacts/iccad2021-a/test09.v', patch_sha)
    proof = verify(corpus / 'g1.v', corpus / 'r2.v', patch, 120.)
    cost = eco_patch_cost(patch)['cost']
    cuts = sum(word.width for word in parse_verilog_netlist(patch).out_words)
    upper_proved = (proof['status'] == 'proved' and proof['artifact_sha256'] == patch_sha
                    and proof['source_sha256'] == hashes and cost == 4 and cuts <= 3)
    excluded = matches and result['triples_with_acyclic_signed_donors'] == 0
    report = {'case': receipt['case'], 'source_sha256': hashes, 'named_bits': names,
              'enumeration_input_sha256': digest, 'sample_count': len(receipt['samples']),
              'enumeration': result, 'matches_recorded_enumeration': matches,
              'positive_control': {'sample_count': sample_count, 'enumeration': positive},
              'excludes_exactly_three_signed_cut_sites': excluded,
              'upper_bound_proved': upper_proved, 'upper_bound_cost': cost,
              'upper_bound_cuts': cuts, 'upper_bound_patch_sha256': patch_sha}
    encoded = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')
    return 0 if excluded and upper_proved else 1


if __name__ == '__main__':
    raise SystemExit(main())
