"""Re-score and independently prove the released ICCAD contest artifacts."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic


ROOT = Path(__file__).resolve().parents[1]
FRAMEWORK = ROOT / 'docs' / 'framework'
CONTEST = {'reverse': 'ICCAD2022-A', 'eco2021': 'ICCAD2021-A'}


def read_exact(path, expected):
    data = path.read_bytes()
    actual = sha256(data).hexdigest()
    if actual != expected:
        raise ValueError(f'{path.name} SHA-256 mismatch: expected {expected}, got {actual}')
    return data.decode()


def proof_inputs(path, artifact_sha):
    if not path.is_file():
        return {}
    document = json.loads(path.read_bytes())
    if not isinstance(document, dict) or document.get('artifact_sha256') != artifact_sha:
        raise ValueError('proof input does not match the artifact SHA-256')
    supported = {'artifact_sha256', 'outputs', 'decomposition', 'partition'}
    if document.keys() - supported or ('partition' in document and 'decomposition' not in document):
        raise ValueError('unsupported proof input')
    return document


def port_contract(text, *, top="top"):
    """Read the ordered typed public interface from the independently compiled RTL."""
    from pyslang import ast, syntax

    compilation = ast.Compilation()
    compilation.addSyntaxTree(syntax.SyntaxTree.fromText(text))
    roots = [root for root in compilation.getRoot().topInstances if root.name == top]
    if len(roots) != 1 or any(d.isError() for d in compilation.getAllDiagnostics()):
        raise ValueError('cannot read the typed top-level interface')
    return [(p.name, p.direction.name, p.type.bitWidth, p.type.isSigned, str(p.type.fixedRange))
            for p in roots[0].body.portList]


def prove_rtl(source, text, source_sha, artifact_sha, hints):
    from netx.application.partitioning import partition_jobs, prove_partitioned_artifact
    from netx.application.service import Investigation

    with TemporaryDirectory(prefix='netx-public-proof-') as scratch:
        app = Investigation(Path(scratch))
        sid = app.open({'path': str(source)})['session_id']
        arguments = {'verilog': text, 'witnesses': hints.get('outputs', {}),
                     'abc_timeout': 300. if hints.get('outputs') else 60.,
                     'arithmetic_timeout': 240.,
                     'polynomial_backend': 'weighted'}
        if 'decomposition' in hints:
            arguments.update(decomposition=hints['decomposition'], abc_timeout=60.)
        if 'partition' in hints:
            jobs = partition_jobs(hints['partition'], artifact_sha, arguments['decomposition'])
            answer, attempts, reason = prove_partitioned_artifact(app, sid, arguments, jobs,
                                                                  monotonic() + 7200.)
            if answer is None:
                return {'status': 'unknown', 'reason': reason, 'partition_calls': len(attempts)}
        else:
            answer = app.call({'session_id': sid, 'operation': 'check_artifact',
                               'arguments': arguments, 'timeout': 900.})
            attempts = []
        record = app.ledger.evidence(answer['evidence_id'])
        result = record['result']
        proof = result.get('artifact_proof', {})
        status = record['status']
        if status == 'proved' and (
            proof.get('status') != 'proved' or proof.get('artifact_sha256') != artifact_sha
            or result.get('original_source_sha256') != source_sha
            or result.get('proved_outputs') != result.get('outputs_total')
            or not result.get('outputs_total')
        ):
            raise ValueError('independent proof does not cover this source and artifact pair')
        return {'status': status, 'method': proof.get('method'), 'reason': record.get('reason'),
                'partition_calls': len(attempts)}


def audit_case(job):
    suite, row, score_only = job
    name = row['case']
    started = monotonic()
    reverse = suite == 'reverse'
    path = FRAMEWORK / 'artifacts' / CONTEST[suite].lower() / (name + '.v')
    artifact_sha = row['netx_rtl_sha256' if reverse else 'netx_patch_sha256']
    summary = {'suite': suite, 'case': name, 'artifact_sha256': artifact_sha}
    try:
        text = read_exact(path, artifact_sha)
        if reverse:
            from exp.rtl_cost import gate_reduction, source_cost
            from netx.verify.source_patch import _primitive_keywords

            source = ROOT / 'benchmarks' / 'iccad22' / 'testcase' / name / 'top_primitive.v'
            source_sha = row['original_netlist_sha256']
            original = read_exact(source, source_sha)
            normalized, _ = _primitive_keywords(original)
            syntax = source_cost(text, top='top')
            cost = syntax['cost']
            reduction = gate_reduction(cost, source_cost(normalized))
            if cost != row['netx_typed_source_cost']:
                raise ValueError('typed RTL cost differs from the published result')
            if not reduction['passes_reduction_threshold']:
                raise ValueError('RTL does not meet the contest gate-count reduction rule')
            if syntax['cost_by_operator'].get('primitive', 0):
                raise ValueError('released RTL contains residual primitive gates')
            summary.update(cost=cost, source_sha256=source_sha, reduction=reduction['reduction'])
            if row.get('netx_interface') == 'original-positional-port-order':
                if port_contract(normalized) != port_contract(text):
                    raise ValueError('recovered RTL does not preserve the original positional interface')
                summary['port_contract'] = 'original-positional-port-order'
            if not score_only:
                hints = proof_inputs(path.with_suffix('.proof.json'), artifact_sha)
                summary['proof'] = prove_rtl(source, text, source_sha, artifact_sha, hints)
        else:
            from netx.domain.patch_cost import eco_patch_cost
            from netx.verify.source_patch import verify

            source = ROOT / 'benchmarks' / 'iccad21' / name
            for filename in ('g1.v', 'r1.v', 'r2.v'):
                read_exact(source / filename, row['source_sha256'][filename])
            cost = eco_patch_cost(text)['cost']
            if cost != row['netx_cost']:
                raise ValueError('patch cost differs from the published result')
            summary.update(cost=cost, source_sha256=row['source_sha256'])
            if not score_only:
                proof = verify(source / 'g1.v', source / 'r2.v', text, 60.)
                if proof['status'] == 'proved' and (
                    proof['artifact_sha256'] != artifact_sha or
                    proof['source_sha256'] != {f: row['source_sha256'][f] for f in ('g1.v', 'r2.v')}
                ):
                    raise ValueError('independent proof does not cover this source and patch pair')
                summary['proof'] = {k: proof[k] for k in ('status', 'method', 'reason') if k in proof}
        summary['status'] = 'score-checked' if score_only else summary['proof']['status']
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        summary.update(status='error', reason=f'{type(exc).__name__}: {exc}')
    summary['audit_seconds'] = round(monotonic() - started, 3)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=(*CONTEST, 'all'), default='all')
    parser.add_argument('--case', action='append', help='case to audit, repeat to include more cases')
    parser.add_argument('--score-only', action='store_true', help='check exact hashes and scores without running proof')
    parser.add_argument('--jobs', type=int, default=1, help='number of concurrent audit processes')
    parser.add_argument('--out', type=Path, help='also write the complete JSON audit to this path')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    manifest = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())
    suites = tuple(CONTEST) if args.suite == 'all' else (args.suite,)
    all_jobs = [(suite, row, args.score_only) for suite in suites for row in manifest[CONTEST[suite]]['rows']]
    requested = set(args.case or ())
    if requested - {row['case'] for _, row, _ in all_jobs}:
        parser.error('unknown case in the requested suite')
    jobs = [job for job in all_jobs if not requested or job[1]['case'] in requested]
    if args.jobs == 1:
        rows = list(map(audit_case, jobs))
    else:
        with ProcessPoolExecutor(args.jobs) as pool:
            rows = list(pool.map(audit_case, jobs))
    accepted = 'score-checked' if args.score_only else 'proved'
    by_suite = {}
    for suite in suites:
        suite_rows = [row for row in rows if row['suite'] == suite]
        passed = [row for row in suite_rows if row['status'] == accepted]
        by_suite[suite] = {'passed': len(passed), 'total': len(suite_rows),
                           'accepted_cost': sum(row['cost'] for row in passed)}
    audit = {'scope': 'published NetX artifact replay, with separate audit timing',
             'proof_required': not args.score_only, 'passed': sum(s['passed'] for s in by_suite.values()),
             'suites': by_suite, 'cases': rows}
    encoded = json.dumps(audit, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')
    return 0 if audit['passed'] == len(rows) else 1


if __name__ == '__main__':
    raise SystemExit(main())
