"""Contest command-line adapters for the verified NetX application."""
from __future__ import annotations

import argparse
from hashlib import sha256
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic

from benchmarks.contest_rules import PROFILES

REVERSE_PACK_SECONDS = 25.
REVERSE_OUTPUT_RESERVE_SECONDS = 3.
MIN_PACKABLE_SOURCE_COST = 7


def _serial_environment():
    if sys.platform == 'linux':
        cpus = os.sched_getaffinity(0)
        os.sched_setaffinity(0, {min(cpus)})
    for name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS',
                 'NUMEXPR_NUM_THREADS', 'RAYON_NUM_THREADS', 'BLIS_NUM_THREADS'):
        os.environ[name] = '1'
    os.environ['NETX_ARISCA_MODE'] = 'single'


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds < .001:
        raise TimeoutError('contest deadline exhausted')
    return seconds


def _write_output(destination, text, deadline):
    # Stage on the destination filesystem so replacement is atomic.
    pending = None
    try:
        with NamedTemporaryFile(dir=destination.parent, prefix='.netx-output-', delete=False) as stream:
            pending = Path(stream.name)
            stream.write(text.encode())
        _remaining(deadline)
        pending.replace(destination)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _reverse_contract(original):
    from benchmarks.public_artifacts import port_contract
    from exp.rtl_cost import source_cost
    from netx.verify.source_patch import _primitive_keywords

    original_sha = sha256(original).hexdigest()
    source, _ = _primitive_keywords(original.decode())
    source_audit = source_cost(source)
    return original_sha, source_audit, port_contract(source, top=source_audit['top'])


def _check_reverse_output(contract, candidate, result, checksum):
    from benchmarks.public_artifacts import port_contract
    from exp.rtl_cost import gate_reduction, source_cost

    original_sha, source_audit, ports = contract
    proof = result.get('artifact_proof', {})
    total = result.get('outputs_total')
    if (result.get('proof_input_view') != 'original input/output interface'
            or result.get('original_source_sha256') != original_sha
            or result.get('artifact_status') != 'proved' or proof.get('status') != 'proved'
            or proof.get('artifact_sha256') != checksum
            or type(total) is not int or total < 1 or result.get('proved_outputs') != total):
        raise ValueError('recovery proof does not cover the original interface and emitted RTL')

    candidate_audit = source_cost(candidate)
    top = source_audit['top']
    if top != candidate_audit['top'] or ports != port_contract(candidate, top=top):
        raise ValueError('recovered RTL changes the original top or its ordered port declarations')
    if not gate_reduction(candidate_audit['cost'], source_audit)['passes_reduction_threshold']:
        raise ValueError('recovered RTL does not satisfy the 70% gate-count reduction requirement')
    return candidate_audit['cost']


def _pack_submission(app, session, evidence, checksum, contract, original_cost, deadline):
    from netx.application.artifacts import select_artifact

    seconds = min(REVERSE_PACK_SECONDS, deadline - monotonic() - REVERSE_OUTPUT_RESERVE_SECONDS)
    if original_cost < MIN_PACKABLE_SOURCE_COST or seconds < .05:
        return None
    try:
        reply = app.call({'session_id': session, 'operation': 'pack_weighted_sum',
                          'arguments': {'evidence_id': evidence, 'artifact_sha256': checksum},
                          'timeout': seconds})
        if reply['status'] != 'proved':
            return None
        optimized = reply['evidence_id']
        result = app.ledger.evidence(optimized)['result']
        new_sha = result.get('artifact_proof', {}).get('artifact_sha256')
        _, _, record, candidate = select_artifact(app.ledger, session, optimized, new_sha)
        cost = _check_reverse_output(contract, candidate, record['result'], new_sha)
        if cost < original_cost and deadline - monotonic() > REVERSE_OUTPUT_RESERVE_SECONDS:
            return candidate
    except (ValueError, OSError):
        # Optional optimization can leave the already checked incumbent ready for export.
        return None
    return None


def _run_submission(task, source_paths, destination, started):
    from netx.application.artifacts import improvement_input, select_artifact
    from netx.application.service import Investigation
    from netx.domain.patch_cost import eco_patch_cost

    paths = [path.resolve(strict=True) for path in source_paths]
    if destination.exists() and any(destination.samefile(path) for path in paths):
        raise ValueError('output must be different from every input')
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError('output must be absent or a regular file')
    if not destination.parent.is_dir():
        raise ValueError('output directory does not exist')

    deadline = started + PROFILES[task]['seconds']
    with TemporaryDirectory(prefix='netx-contest-') as directory:
        scratch = Path(directory)
        app = Investigation(scratch / 'workspace')
        if task == 'reverse':
            # Investigation can read adjacent hints for interactive work. The
            # contest solver is given only the named input, even in that layout.
            original = paths[0].read_bytes()
            snapshot = scratch / 'input.v'
            snapshot.write_bytes(original)
            target = {'path': str(snapshot)}
            operation = 'recover_portfolio'
            arguments = {}
            field = 'candidate_verilog'
        else:
            r1, r2, g1 = (str(path) for path in paths)
            target = {'path': g1, 'task': task, 'golden': r2, 'old_spec': r1}
            operation = 'solve'
            arguments = {'strategy': 'guided'}
            field = 'patch_v'

        opened = app.open(target, timeout=min(_remaining(deadline), 30.))
        if opened['status'] != 'observed':
            raise ValueError(opened.get('reason') or 'cannot open contest input')
        session = opened['session_id']
        seconds = _remaining(deadline)
        if task == 'eco2021':
            arguments['budget_s'] = min(1800., seconds)
        reply = app.call({'session_id': session, 'operation': operation, 'arguments': arguments,
                          'timeout': seconds})
        if reply['status'] != 'proved':
            raise ValueError(reply.get('reason') or 'solver did not prove a complete submission')
        evidence = reply['evidence_id']
        candidate = app.ledger.evidence(evidence)['result'].get(field)
        if not isinstance(candidate, str) or not candidate:
            raise ValueError('proved operation did not export a submission')
        checksum = sha256(candidate.encode()).hexdigest()
        if task == 'reverse':
            _, _, record, candidate = select_artifact(app.ledger, session, evidence, checksum)
            contract = _reverse_contract(original)
            cost = _check_reverse_output(contract, candidate, record['result'], checksum)
            packed = _pack_submission(app, session, evidence, checksum, contract, cost, deadline)
            if packed is not None:
                candidate = packed
        else:
            _, bound = improvement_input(app.ledger, session, evidence, checksum)
            eco_patch_cost(bound['patch_v'])
    _write_output(destination, candidate, deadline)


def _submit(parser, task, inputs, output, started):
    try:
        _serial_environment()
        _run_submission(task, inputs, output, started)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')
    return 0


def eco_main(argv=None):
    started = monotonic()
    parser = argparse.ArgumentParser(prog='eco', description='ICCAD 2021 Problem A functional ECO')
    for file in ('r1', 'r2', 'g1', 'patch'):
        parser.add_argument(file, type=Path, metavar=f'{file}.v')
    args = parser.parse_args(argv)
    return _submit(parser, 'eco2021', (args.r1, args.r2, args.g1), args.patch, started)


def reverse_main(argv=None):
    started = monotonic()
    parser = argparse.ArgumentParser(prog='netx-iccad22', allow_abbrev=False,
                                     description='ICCAD 2022 Problem A gate-level recovery')
    parser.add_argument('-input', required=True, type=Path, metavar='netlist.v')
    parser.add_argument('-output', required=True, type=Path, metavar='rtl.v')
    args = parser.parse_args(argv)
    return _submit(parser, 'reverse', (args.input,), args.output, started)
