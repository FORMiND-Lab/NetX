"""Check released original-source counterexamples to cheaper ECO patches."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_unit_lower_bound import _validate_sample
from benchmarks.public_artifacts import FRAMEWORK, read_exact
from netx.circuit.sim import sim_words
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.cec import YOSYS
from netx.verify.raw_eco import port_bits, scalar_graph
from netx.verify.source_patch import _binary_combinational, _compose, verify

PUBLISHED = FRAMEWORK / 'eco-test09-observable-counterexamples.json'


def _previous_receipt(checksum, case):
    for path in [PUBLISHED, *sorted(FRAMEWORK.glob(f'eco-{case}-witnesses-*.json'))]:
        data = path.read_bytes()
        if sha256(data).hexdigest() == checksum:
            return json.loads(data)
    raise ValueError('previous witness receipt checksum is absent from the framework')


def _patched(raw, text):
    with TemporaryDirectory(prefix='netx-eco-cex-replay-') as directory:
        root = Path(directory)
        (root / 'patch.v').write_text(text)
        command = ('read_verilog -sv -noopt patch.v; hierarchy -check -top top_eco; '
                   'flatten; check -assert; scc -expect 0; write_json patch.json')
        subprocess.run([YOSYS, '-q', '-p', command], cwd=root, timeout=30., check=True, capture_output=True)
        module = json.loads((root / 'patch.json').read_bytes())['modules']['top_eco']
    _binary_combinational(module)
    return scalar_graph(_compose(raw, module))[0], len(port_bits(module, 'output'))


def replay(receipt):
    case = receipt['case']
    if receipt['schema'] != 'netx.eco-counterexamples.v1' or case not in ('test09', 'test10'):
        raise ValueError('unsupported ECO counterexample receipt')
    corpus, sources, raw = load_originals(case)
    if receipt['source_sha256'] != sources:
        raise ValueError('receipt uses different original sources')
    inputs, outputs = (port_bits(raw['r2.v'], direction) for direction in ('input', 'output'))
    goal = scalar_graph(raw['r2.v'])[0]
    seen = set()
    bank = []

    def add_input(row):
        _validate_sample(row, inputs)
        key = tuple(sorted(row.items()))
        if key in seen:
            raise ValueError('duplicate counterexample input assignment')
        seen.add(key)
        bank.append(row)

    initial = receipt['initial_samples']
    artifacts = set()
    if 'previous_receipt_sha256' in receipt:
        previous = _previous_receipt(receipt['previous_receipt_sha256'], case)
        carried = list(previous['initial_samples'])
        for candidate in previous['candidates']:
            artifacts.add(candidate['artifact_sha256'])
            carried.extend(w['inputs'] for w in candidate['counterexamples'])
        if (initial != carried or previous['source_sha256'] != sources
                or previous['schema'] != receipt['schema'] or previous['case'] != receipt['case']):
            raise ValueError('previous witness bank does not match the carried assignments')
    for sample in initial:
        add_input(sample)

    incumbent = receipt['incumbent']
    text = read_exact(FRAMEWORK / f'artifacts/iccad2021-a/{case}.v', incumbent['artifact_sha256'])
    proof = verify(corpus/'g1.v', corpus/'r2.v', text, 120.)
    if (proof['status'] != 'proved' or proof['source_sha256'] != sources
            or proof['artifact_sha256'] != incumbent['artifact_sha256']
            or eco_patch_cost(text)['cost'] != incumbent['cost']):
        raise ValueError('incumbent patch proof does not match the receipt')

    results = []
    for row in receipt['candidates']:
        text = row['patch_verilog']
        checksum = sha256(text.encode()).hexdigest()
        if (checksum != row['artifact_sha256'] or checksum in artifacts
                or eco_patch_cost(text)['cost'] != row['cost'] or row['cost'] >= incumbent['cost']):
            raise ValueError('candidate artifact or recorded cost differs')
        artifacts.add(checksum)
        proof = verify(corpus/'g1.v', corpus/'r2.v', text, 120.)
        if (proof['status'] != 'refuted' or proof['source_sha256'] != sources
                or proof['artifact_sha256'] != checksum):
            raise ValueError('candidate refutation does not match the receipt')
        patched, cuts = _patched(raw['g1.v'], text)
        witnesses = row['counterexamples']
        if cuts != row['cuts'] or not witnesses:
            raise ValueError('cut count or counterexample list differs')
        for witness in witnesses:
            add_input(witness['inputs'])
        values = {name: [w['inputs'][name] for w in witnesses] for name in inputs}
        observed, required = sim_words(patched, values), sim_words(goal, values)
        for i, witness in enumerate(witnesses):
            name, bit = witness['output_bit']
            if (name not in outputs or type(bit) is not int or not 0 <= bit < len(outputs[name])
                    or observed[name][i] != witness['observed_word']
                    or required[name][i] != witness['required_word']
                    or not ((observed[name][i] ^ required[name][i]) & (1 << bit))):
                raise ValueError('counterexample failed independent original-source simulation')
        results.append({'artifact_sha256': checksum, 'status': 'refuted', 'cost': row['cost'],
                        'cuts': cuts, 'checked_counterexamples': len(witnesses)})
    bank_sha256 = sha256((json.dumps(bank, indent=2) + '\n').encode()).hexdigest()
    if 'sample_bank_sha256' in receipt and receipt['sample_bank_sha256'] != bank_sha256:
        raise ValueError('ordered witness bank digest differs')
    return {'case': case, 'source_sha256': sources, 'incumbent': incumbent,
            'prior_samples': len(initial), 'new_samples': len(seen) - len(initial),
            'total_distinct_inputs': len(seen), 'sample_bank_sha256': bank_sha256,
            'candidates': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='also save the verified readback')
    parser.add_argument('--receipt', type=Path, default=PUBLISHED,
                        help='released counterexample receipt to replay')
    args = parser.parse_args()
    encoded = json.dumps(replay(json.loads(args.receipt.read_bytes())), indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')


if __name__ == '__main__':
    main()
