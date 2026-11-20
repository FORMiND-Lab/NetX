"""Replay local ECO observability resubstitution on the published incumbents."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import platform
import subprocess

from benchmarks.paired_eco import organizer_sources
from benchmarks.public_artifacts import FRAMEWORK, ROOT, read_exact
from netx.application.toolchain import fingerprints
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.iccad21 import Case2021
from netx.eco.incumbent_resubstitution import propose
from netx.providers.eco_proof import prove


PARAMETERS = {'pool_cap': 64, 'budget_s': 20., 'family': 'binary', 'max_sat_checks': 128}
PROOF_SECONDS = 15.


def verified_patch(case, patch, artifact_sha, sources):
    result = prove(case, patch, PROOF_SECONDS)
    raw = result.get('raw_source', {})
    if result['status'] == 'proved' and (
        result.get('artifact_sha256') != artifact_sha or raw.get('artifact_sha256') != artifact_sha
        or raw.get('source_sha256') != sources or raw.get('status') != 'proved'
    ):
        raise ValueError('candidate proof is bound to unexpected source or patch bytes')
    return result['status']


def replay(row, position, hashes):
    name = row['case']
    folder = ROOT / 'benchmarks' / 'iccad21' / name
    for filename, digest in hashes.items():
        read_exact(folder / filename, digest)
    artifact = row['netx_patch_sha256']
    patch = read_exact(FRAMEWORK / 'artifacts' / 'iccad2021-a' / f'{name}.v', artifact)
    cost = eco_patch_cost(patch)['cost']
    raw_hashes = {filename: hashes[filename] for filename in ('g1.v', 'r2.v')}
    if cost != row['netx_cost'] or verified_patch(Case2021(str(folder)), patch, artifact, raw_hashes) != 'proved':
        raise ValueError(f'{name}: incumbent replay failed')

    arms = []
    for use_care in (False, True) if position % 2 else (True, False):
        case = Case2021(str(folder))
        search = propose(case, patch, observability_dont_cares=use_care, **PARAMETERS)
        proofs = []
        for candidate in search['candidates']:
            change = candidate['patch_verilog']
            sha = candidate['artifact_sha256']
            measured = eco_patch_cost(change)['cost']
            assert measured < cost and measured == candidate['cost']
            status = verified_patch(case, change, sha, raw_hashes)
            proofs.append({'status': status, 'cost': measured, 'artifact_sha256': sha})
        cheapest = min([cost, *(p['cost'] for p in proofs if p['status'] == 'proved')])
        counters = ('roots_examined', 'sat_checks', 'sample_matches', 'observability_counterexamples',
                    'witness_rejections', 'reason', 'seconds')
        arms.append({'observability_dont_cares': use_care, 'selected_cost': cheapest,
                     'proofs': proofs, 'search': {key: search[key] for key in counters}})
    return {'case': name, 'source_sha256': hashes, 'incumbent_cost': cost,
            'incumbent_sha256': artifact, 'arms': arms}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    catalog = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())
    originals = organizer_sources()
    rows = [replay(row, i, originals[row['case']])
            for i, row in enumerate(catalog['ICCAD2021-A']['rows'], 1)]
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    result = {
        'scope': 'posthoc paired local search on the authenticated published incumbents',
        'revision': revision,
        'host': {'platform': platform.system(), 'machine': platform.machine()},
        'toolchain': fingerprints(),
        'parameters': PARAMETERS,
        'proof_seconds': PROOF_SECONDS,
        'rows': rows,
    }
    encoded = json.dumps(result, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    else:
        print(encoded, end='')


if __name__ == '__main__':
    main()
