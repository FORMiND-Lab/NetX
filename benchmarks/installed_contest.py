"""Run installed ICCAD command entry points and audit the Verilog they write."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from benchmarks.contest_rules import PROFILES
from benchmarks.public_artifacts import CONTEST, FRAMEWORK, ROOT, port_contract, proof_inputs, prove_rtl, read_exact


def execute(command, cwd, timeout):
    started = monotonic()
    with subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=True) as process:
        timed_out = False
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            output, _ = process.communicate()
    return {'exit_code': process.returncode, 'timed_out': timed_out,
            'command_seconds': monotonic() - started,
            'diagnostic_tail': output.decode(errors='replace')[-2000:]}


def _packed_proof(source, text, artifact, source_sha, expected_sha, *, reprove):
    """Read back an automatic rewrite from the exact source-proved reference."""
    try:
        from netx.verify.weighted_partitions import pack_best

        reference = read_exact(artifact, expected_sha)
        candidate, certificate = pack_best(reference, deadline=monotonic() + 25.)
    except (ImportError, OSError, ValueError, subprocess.SubprocessError):
        return None
    if candidate != text:
        return None
    if reprove:
        hints = proof_inputs(artifact.with_suffix('.proof.json'), expected_sha)
        baseline = prove_rtl(source, reference, source_sha, expected_sha, hints)
        if baseline['status'] != 'proved':
            return None
    else:
        baseline = {'status':'proved', 'method':'exact published source and artifact proof binding'}
    return {'status':baseline['status'],
            'method':'original-source reference plus checked automatic accumulator identity',
            'baseline':baseline, 'baseline_sha256':expected_sha, 'digit_certificate':certificate}


def grade_reverse(source, text, artifact, source_sha, expected_sha, *, reprove):
    from exp.rtl_cost import gate_reduction, source_cost
    from netx.verify.source_patch import _primitive_keywords

    original, _ = _primitive_keywords(read_exact(source, source_sha))
    sha = sha256(text.encode()).hexdigest()
    syntax = source_cost(text)
    input_audit = source_cost(original)
    top = input_audit['top']
    positional = top == syntax['top'] and port_contract(original, top=top) == port_contract(text, top=top)
    reduction = gate_reduction(syntax['cost'], input_audit)
    grade = {'cost': syntax['cost'], 'positional': positional, 'reduction': reduction}
    if not positional or not reduction['passes_reduction_threshold']:
        return dict(grade, status='rejected', reason='RTL fails the original interface or reduction rule')
    if sha == expected_sha and not reprove:
        read_exact(artifact, expected_sha)
        proof = {'status': 'proved', 'method': 'exact published source and artifact proof binding'}
    else:
        proof = None
        if sha != expected_sha:
            proof = _packed_proof(source, text, artifact, source_sha, expected_sha, reprove=reprove)
        if proof is None:
            hints = proof_inputs(artifact.with_suffix('.proof.json'), sha) if sha == expected_sha else {}
            proof = prove_rtl(source, text, source_sha, sha, hints)
    return dict(grade, status=proof['status'], proof=proof)


def run_case(executable, suite, row, *, reprove):
    from netx.domain.patch_cost import eco_patch_cost
    from netx.verify.source_patch import verify

    name = row['case']
    reverse = suite == 'reverse'
    if reverse:
        corpus = ROOT / 'benchmarks' / 'iccad22' / 'testcase' / name
        sources = {'top_primitive.v': row['original_netlist_sha256']}
        expected = row['netx_rtl_sha256']
    else:
        corpus = ROOT / 'benchmarks' / 'iccad21' / name
        sources = row['source_sha256']
        expected = row['netx_patch_sha256']
    artifact = FRAMEWORK / 'artifacts' / CONTEST[suite].lower() / f'{name}.v'
    originals = {filename: read_exact(corpus / filename, fingerprint) for filename, fingerprint in sources.items()}

    with TemporaryDirectory(prefix='netx-installed-audit-') as directory:
        root = Path(directory)
        for filename, text in originals.items():
            (root / filename).write_bytes(text.encode())
        destination = root / 'candidate.v'
        if reverse:
            options = ['-input', 'top_primitive.v', '-output', destination.name]
        else:
            options = ['r1.v', 'r2.v', 'g1.v', destination.name]
        run = execute([str(executable), *options], root, PROFILES[suite]['seconds'])
        verdict = dict(run, suite=suite, case=name, source_sha256=sources, status='failed')
        if run['timed_out'] or run['exit_code'] != 0 or not destination.is_file() or destination.is_symlink():
            return verdict
        try:
            for filename, fingerprint in sources.items():
                read_exact(root / filename, fingerprint)
            data = destination.read_bytes()
            sha = sha256(data).hexdigest()
            text = data.decode()
            if reverse:
                grade = grade_reverse(root / 'top_primitive.v', text, artifact,
                                      sources['top_primitive.v'], expected, reprove=reprove)
            else:
                proof = verify(root / 'g1.v', root / 'r2.v', text, 120.)
                scope = {key: sources[key] for key in ('g1.v', 'r2.v')}
                if proof['status'] == 'proved' and (proof['artifact_sha256'] != sha or proof['source_sha256'] != scope):
                    raise ValueError('proof scope does not bind the emitted ECO patch and originals')
                grade = {'status': proof['status'], 'cost': eco_patch_cost(text)['cost'], 'proof': proof}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return dict(verdict, status='rejected', reason=str(error))
        return dict(verdict, **grade, artifact_sha256=sha, matches_published=sha == expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', required=True, choices=tuple(CONTEST))
    parser.add_argument('--executable', required=True, type=Path, help='installed netx-iccad22 or eco command')
    parser.add_argument('--case', action='append', help='case to run, repeat for more cases')
    parser.add_argument('--reprove', action='store_true', help='freshly prove even byte-identical reverse outputs')
    parser.add_argument('--out', type=Path, help='write a JSON result file')
    args = parser.parse_args()
    executable = args.executable.absolute()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        parser.error('executable must name an installed command')
    manifest = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())
    cases = {case['case']: case for case in manifest[CONTEST[args.suite]]['rows']}
    selected = sorted(set(args.case or cases))
    if set(selected) - set(cases):
        parser.error('unknown case')
    rows = []
    for name in selected:
        row = run_case(executable, args.suite, cases[name], reprove=args.reprove)
        rows.append(row)
        print(f"{name} {row['status']} {row['command_seconds']:.3f}s", file=sys.stderr)
    accepted = [row for row in rows if row['status'] == 'proved']
    from netx.application.toolchain import fingerprints

    report = {'suite': args.suite, 'platform': platform.platform(), 'toolchain': fingerprints(),
              'executable_sha256': sha256(executable.read_bytes()).hexdigest(),
              'per_case_seconds': PROFILES[args.suite]['seconds'],
              'command_seconds_total': sum(row['command_seconds'] for row in rows),
              'results': rows, 'proved': len(accepted), 'proved_cost': sum(row['cost'] for row in accepted)}
    encoded = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')
    return 0 if len(accepted) == len(rows) else 1


if __name__ == '__main__':
    raise SystemExit(main())
