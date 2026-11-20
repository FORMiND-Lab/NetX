"""Replay the offline test24 weighted-accumulator packing experiment."""

from __future__ import annotations

import argparse
from collections import Counter
from fractions import Fraction
from hashlib import sha256
from itertools import groupby, permutations, product
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from benchmarks.public_artifacts import FRAMEWORK, ROOT, port_contract, proof_inputs, prove_rtl, read_exact
from exp.rtl_cost import gate_reduction, source_cost
from netx.verify.rtl_text import closed_word_module, lower_text
from netx.verify.source_patch import _primitive_keywords


_TERMS = (*zip(range(8, 17), (65, 109, 156, 203, 250, 292, 328, 355, 373), strict=True),
          ('in55', 378))
_LANES = (4, 6, 8, 9, 10)
_ACCUMULATOR = '  wire signed [29:0] value$full = '
_COMPONENT = 'module wordblock27('


def _encoding(terms):
    widest = max(_word(port)[1] for port, _ in terms)
    bound = sum(c for _, c in terms) * ((1 << widest) - 1)
    width = bound.bit_length()
    total = len(terms) * width
    constant = sum(c << (width * (len(terms) - 1 - i)) for i, (_, c) in enumerate(terms))
    return bound, width, total, constant


def _word(port):
    return ('in55', 16) if port == 'in55' else (f'cut{port}', 17)


def _direct_terms(terms):
    return ''.join(f" + (30'sd{coefficient} * {_word(port)[0]}$x))" for port, coefficient in terms)


def _declarations(terms):
    _, width, total, constant = _encoding(terms)
    words = [_word(port)[0] for port, _ in terms]
    # Preserve the earlier artifact spellings for its exact matched receipts.
    packed = [f'packed_cut_{word[3:]}' if word.startswith('cut') else f'packed_{word}' for word in words]
    lines = [f'  wire [{width - 1}:0] {name} = {word};' for name, word in zip(packed, words, strict=True)]
    operands = ', '.join(reversed(packed))
    lines.extend([
        f'  wire [{total - 1}:0] packed_a = {{{operands}}};',
        f"  wire [{total - 1}:0] packed_p = packed_a * {total}'h{constant:x};",
        f'  wire [{width - 1}:0] packed_digit = packed_p[{total - 1}:{total - width}];',
        '  wire signed [29:0] packed_sum = packed_digit;',
    ])
    return '\n'.join(lines) + '\n'


def _packing_order(terms, order):
    order = tuple(terms if order is None else order)
    if Counter(order) != Counter(terms):
        raise ValueError('packing order must preserve every input and coefficient pair')
    return order


def _rewrite(reference, terms, order=None):
    order = _packing_order(terms, order)
    before, expression = reference.split(_ACCUMULATOR)
    head, tail = expression.split(_direct_terms(terms))
    discarded = '(' * (len(terms) - 1)
    if not head.startswith(discarded):
        raise ValueError('weighted accumulator does not have the expected left-associated terms')
    return before + _declarations(order) + _ACCUMULATOR + head[len(discarded):] + ' + packed_sum)' + tail


def _prove_digit(candidate, reference, terms, order=None):
    """Check the elaborated product, extraction and no-carry bound."""
    order = _packing_order(terms, order)
    before, expression = candidate.split(_ACCUMULATOR)
    inserted = _declarations(order)
    base = before.removesuffix(inserted)
    head, tail = expression.split(' + packed_sum)')
    expanded = base + _ACCUMULATOR + '(' * (len(terms) - 1) + head + _direct_terms(terms) + tail
    if base == before or expanded != reference:
        raise ValueError('the local rewrite does not reconstruct the exact reference')

    body = candidate.split(_COMPONENT)[1].split('endmodule')[0]
    actual = closed_word_module('module top(' + body + 'endmodule\n', 30.)
    bound, width, total, constant = _encoding(order)
    radix = 1 << width
    if not 17 <= width < 30 or not 0 <= bound < radix:
        raise ValueError('invalid no-carry bound for the unsigned digit')
    names = actual['netnames']
    packed_input = []
    for selected, _ in order:
        name, port_width = _word(selected)
        port = actual['ports'][name]
        if (port['direction'] != 'input' or len(port['bits']) != port_width or port.get('signed')
                or f'wire signed [29:0] {name}$x = {name};' not in reference):
            raise ValueError('packed input must be the same zero-extended narrow reference word')
        packed_input.extend(port['bits'] + ['0'] * (width - port_width))
    product_bits = names['packed_p']['bits']
    multiply, = (cell for cell in actual['cells'].values()
                  if cell['connections'].get('Y') == product_bits)
    parameters = multiply['parameters']
    connections = multiply['connections']
    digit_bits = product_bits[total - width:]
    coefficient_bits = ['1' if constant >> bit & 1 else '0' for bit in range(total)]
    if (multiply['type'] != '$mul' or any(int(parameters[flag], 2) for flag in ('A_SIGNED', 'B_SIGNED'))
            or len(product_bits) != total or int(parameters['Y_WIDTH'], 2) != total
            or names['packed_a']['bits'] != packed_input or connections['A'] != packed_input
            or connections['B'] != coefficient_bits or names['packed_digit']['bits'] != digit_bits
            or names['packed_sum']['bits'] != digit_bits + ['0'] * (30 - width)):
        raise ValueError('lowered product, radix lanes or extraction differ from the certificate')
    # Each convolution digit pairs each coefficient with at most one input.
    # Their common upper bound rules out carries from every lower digit.
    # Reversing the coefficient order pairs corresponding terms in digit n-1.
    return {'method': 'closed unsigned word product and integer no-carry identity',
            'radix_bits': width, 'product_bits': total, 'maximum_convolution_digit': bound}


def _aig_ands(text, path):
    lower_text(text, path, 180.)
    with path.open('rb') as stream:
        tag, _, _, latches, _, ands = stream.readline().split()
    if tag != b'aig' or latches != b'0':
        raise ValueError('expected a combinational binary AIG')
    return int(ands)


def _partial_products(order):
    """Count active single-bit products through the retained convolution digit."""
    prefix_width = total = 0
    for word, coefficient in order:
        prefix_width += _word(word)[1]
        total += prefix_width * coefficient.bit_count()
    return total


def _candidate_orders(lanes):
    def density(term):
        word, coefficient = term
        return Fraction(coefficient.bit_count(), _word(word)[1])

    for start in range(len(_TERMS) - lanes + 1):
        terms = _TERMS[start:start + lanes]
        # Swapping adjacent terms changes their contribution by the two
        # crossed width/popcount products. Decreasing density minimizes
        # that count. Equal-density orders can lower to different AIGs.
        yield terms, terms
        ranked = sorted(terms, key=density, reverse=True)
        groups = [tuple(permutations(group)) for _, group in groupby(ranked, density)]
        for blocks in product(*groups):
            order = tuple(term for block in blocks for term in block)
            if order != terms:
                yield terms, order


def run(output, *, optimize_order=False, lane_counts=_LANES):
    report = json.loads((FRAMEWORK / 'original-proof-view-results.json').read_bytes())
    prior = next(row for row in report['reverse']['cases'] if row['case'] == 'test24')
    source_sha = prior['source_sha256']['top_primitive.v']
    reference_sha = prior['artifact_sha256']
    source = ROOT / 'benchmarks/iccad22/testcase/test24/top_primitive.v'
    reference_path = FRAMEWORK / 'artifacts/iccad2022-a/test24.v'
    reference = read_exact(reference_path, reference_sha)
    original, _ = _primitive_keywords(read_exact(source, source_sha))
    base_result = prove_rtl(source, reference, source_sha, reference_sha,
                            proof_inputs(reference_path.with_suffix('.proof.json'), reference_sha))
    if base_result['status'] != 'proved':
        raise ValueError(f'the exact reference proof ended as {base_result["status"]}: {base_result["reason"]}')
    ports = port_contract(original)
    source_audit = source_cost(original)
    reference_cost = source_cost(reference)['cost']
    with TemporaryDirectory(prefix='netx-accumulator-packing-') as directory:
        work = Path(directory)
        reference_ands = _aig_ands(reference, work / 'reference.aig')
        rows = []
        for lanes in lane_counts:
            prefix = _TERMS[:lanes]
            orders = _candidate_orders(lanes) if optimize_order else [(prefix, prefix)]
            trials = []
            for terms, order in orders:
                candidate = _rewrite(reference, terms, order)
                proof = _prove_digit(candidate, reference, terms, order)
                cost = source_cost(candidate)['cost']
                reduction = gate_reduction(cost, source_audit)
                if port_contract(candidate) != ports or not reduction['passes_reduction_threshold']:
                    raise ValueError('candidate fails the contest interface or reduction check')
                result = {'lanes': lanes, 'terms': terms, 'status': 'proved',
                          'candidate_sha256': sha256(candidate.encode()).hexdigest(), 'cost': cost,
                          'reduction': reduction, 'aig_ands': _aig_ands(candidate, work / 'candidate.aig'),
                          'digit_proof': proof}
                if optimize_order:
                    result.update(packing_order=order, active_partial_products=_partial_products(order))
                trials.append((result, candidate))
            best, text = min(trials, key=lambda trial: (trial[0]['cost'], trial[0]['aig_ands'],
                                                        trial[0]['candidate_sha256']))
            if optimize_order:
                best['orders_checked'] = len(trials)
            rows.append(best)
            if output is not None:
                label = 'ordered' if optimize_order else 'packed'
                (output / f'test24-{label}-{lanes}.v').write_text(text)
    return {'case': 'test24', 'scope': 'offline rewrite of a source-bound recovered artifact',
            'original_source_sha256': source_sha, 'reference_sha256': reference_sha,
            'reference_proof': base_result, 'reference_cost': reference_cost,
            'reference_aig_ands': reference_ands, 'candidates': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='directory for proved candidate RTL and results')
    parser.add_argument('--optimize-order', action='store_true',
                        help='Evaluate packed windows and select the smallest lowered AIG at each source cost.')
    parser.add_argument('--lanes', type=int, choices=_LANES, nargs='+', default=_LANES)
    args = parser.parse_args()
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
    lanes = tuple(dict.fromkeys(args.lanes))
    result = json.dumps(run(args.out, optimize_order=args.optimize_order, lane_counts=lanes), indent=2) + '\n'
    if args.out is not None:
        (args.out / 'report.json').write_text(result)
    print(result, end='')


if __name__ == '__main__':
    main()
