"""Held-out EPFL combinational benchmark suite (not an ICCAD contest).

The EPFL logic synthesis benchmarks (MIT license) are a standard corpus of
arithmetic and random/control netlists. NetX was not developed against them.
Fixtures are reproducible: each AIGER must match a pinned SHA-256 from the
pinned upstream commit, and the Agent-facing ``top_primitive.v`` is NetX's
primitive-gate structural view, admitted only after ABC proves it equivalent
to that AIGER (inputs/outputs matched by name). Generated fixtures are not
committed; run ``python -m benchmarks.epfl prepare`` first.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

REPOSITORY = 'https://github.com/lsils/benchmarks'
COMMIT = '82d8cc6910419298e713a46644ed59fd3df53038'
CASES = {
    'adder': ('arithmetic', '60a28c90dc413ab479e07aba13185ae71ab7ffd3fd256c5e631212ee46170bcd'),
    'bar': ('arithmetic', '28a3d895fe2821d4dcd04230751a059cb31ff5e28285a61ff7778cf71fb61da3'),
    'div': ('arithmetic', 'e65955ae0931e5c7ed91a6210f0f6e6b7bd95eaeef1ffddcfb3e7ec633ed5d82'),
    'hyp': ('arithmetic', 'b0be478cd838b5fb7bb91ee695aae9e5e8a6ddb3035f965461bb709c21386549'),
    'log2': ('arithmetic', '146f031921372d0dc47c73ad2c82ce4e7413caff725204b7938a4cf61b1f15cb'),
    'max': ('arithmetic', '9a7c45c95cec2afbfd418468d8b5ff6a33161c591892e34ba34ff6ed3fbbb1a9'),
    'multiplier': ('arithmetic', '543555652101e587c1d1b18a38eb18dfebcb5f85e63e35c781361aa26888946e'),
    'sin': ('arithmetic', 'e1a649d2eca27337787cb4aed79abe120f49597975beaed8bffd6a329c2664b3'),
    'sqrt': ('arithmetic', '2fdf59877a0f1ceba46a2a3aca5457e05c47ac24ceb69839a4c12d071cf62300'),
    'square': ('arithmetic', 'c3fe8598cf501743043cf573b7226478a06be9dfb180d17bca77cdfbe667d784'),
    'arbiter': ('random_control', '0eacc0a97717bbc91f732ce6814bbfcdefa8a0b65b13ade6f002e35d0e585d82'),
    'cavlc': ('random_control', '125e0fdeb41ccadac5e6ada71f3c416fd026cfcbc8e75ad1c6b57ddc2b100f31'),
    'ctrl': ('random_control', '9da22b9ba9917569878d750926623d3920a4cd985a0980cc65763c5d3ac0e78b'),
    'dec': ('random_control', '38def606e795975e469273411ee9217bc43656c57e6f6eeda3ea640452fa3443'),
    'i2c': ('random_control', '3f6ab413a3f745c87811fa6565d972146f1f4e6ede78fae71fcb16e469b9b213'),
    'int2float': ('random_control', 'ad280bdb8331591998b8184ff70ad00d31184649c245796965fc6777e3016bab'),
    'mem_ctrl': ('random_control', '390d601836717129b903a5ecc8fd96b41d322d26895d666b303c64b796bd0d1d'),
    'priority': ('random_control', '9123187c4169189f53f17a84367c4bd5f749b13298f9619ef601c5de4ee90678'),
    'router': ('random_control', 'fe8d13d4efe05fc3400ab8c94c0d1ce07ee24dd2ec106f7ae3d24e962e80efbd'),
    'voter': ('random_control', '10ea098f4fca120ba55dd1abd5fab34d6a4df6099c4f411bc8592a27f9caf324'),
}
FIXTURES = Path(__file__).with_name('epfl') / 'cases'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def prepare(source, out=FIXTURES, cases=None, timeout=600.0):
    """Write <case>/top_primitive.v views and a provenance manifest."""
    from netx.circuit.structural_view import aiger_structural_view
    source, out = Path(source), Path(out)
    rows = []
    for case in cases or CASES:
        category, digest = CASES[case]
        aig = source / category / f'{case}.aig'
        if sha256(aig) != digest:
            raise ValueError(f'{case}: AIGER differs from the pinned EPFL commit')
        text, receipt = aiger_structural_view(aig, timeout=timeout)
        directory = out / case
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'top_primitive.v').write_text(text)
        rows.append({'case': case, 'category': category, 'aiger_sha256': digest,
                     'sha256': receipt['view_sha256'], 'official_member': True, 'bridge': receipt})
    manifest = {'suite': 'EPFL combinational benchmarks', 'repository': REPOSITORY, 'commit': COMMIT,
                'held_out': 'not used to develop NetX before this suite was added', 'cases': rows}
    existing = out / 'public_provenance.json'
    if existing.exists():
        old = {r['case']: r for r in json.loads(existing.read_text())['cases']}
        old.update({r['case']: r for r in rows})
        manifest['cases'] = [old[c] for c in CASES if c in old]
    existing.write_text(json.dumps(manifest, indent=1) + '\n')
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('--source', required=True, help=f'checkout of {REPOSITORY} at {COMMIT}')
    p.add_argument('--out', default=str(FIXTURES))
    p.add_argument('--cases', nargs='+', choices=sorted(CASES))
    args = parser.parse_args()
    manifest = prepare(args.source, args.out, args.cases)
    print(json.dumps({'cases': len(manifest['cases']), 'out': args.out}))


if __name__ == '__main__':
    main()
