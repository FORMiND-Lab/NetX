"""Run a source-bound, CPU-paired comparison of installed ICCAD2021 ECO commands."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
from time import monotonic, sleep

from benchmarks.contest_rules import PROFILES
from benchmarks.paired_eco import CASES, CORPUS, organizer_sources
from netx.application.toolchain import fingerprints
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import verify

# Start the longest pairs first. Each physical core runs only one pair at a time.
ORDER = (9, 10, 3, 13, 2, 8, 14, 6, 7, 1, 5, 4, 12, 11)
ARMS = ('before', 'after')
BUDGET = PROFILES['eco2021']['seconds']
LIB_THREADS = dict(OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1',
                   MKL_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1')


def fingerprint(path):
    return sha256(path.read_bytes()).hexdigest()


def dump(path, document):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(document, indent=2) + '\n')
    tmp.replace(path)


def cpu_times():
    rows = {}
    for row in Path('/proc/stat').read_text().splitlines():
        name, *values = row.split()
        if not name.startswith('cpu') or not name[3:].isdigit():
            continue
        times = [int(value) for value in values[:8]]
        rows[int(name[3:])] = (times[3] + times[4], sum(times))
    return rows


def choose_cores(count):
    start = cpu_times()
    sleep(1)
    stop = cpu_times()

    def busy(cpu):
        old_idle, old_total = start[cpu]
        idle, total = stop[cpu]
        return 1 - (idle - old_idle) / max(1, total - old_total)

    chosen = []
    sibling_groups = set()
    for cpu in sorted(os.sched_getaffinity(0), key=lambda number: (busy(number), number)):
        group = Path(f'/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list').read_text().strip()
        if group in sibling_groups:
            continue
        sibling_groups.add(group)
        chosen.append(cpu)
        if len(chosen) == count:
            return chosen
    raise ValueError('insufficient distinct physical cores')


def run_arm(case, arm, core, directory, lab, source_hashes):
    folder = directory / case / arm
    folder.mkdir(parents=True)
    for name, expected in source_hashes.items():
        data = (CORPUS / case / name).read_bytes()
        if sha256(data).hexdigest() != expected:
            raise ValueError(f'official source changed for {case}/{name}')
        (folder / name).write_bytes(data)
    env = {**os.environ, **LIB_THREADS, 'PYTHONDONTWRITEBYTECODE': '1',
           'PYTHONPATH': f'{lab / arm}:{lab / "deps"}'}
    cmd = ['taskset', '-c', str(core), str(lab / arm / 'bin/eco'),
           'r1.v', 'r2.v', 'g1.v', 'patch.v']
    started = monotonic()
    with (folder / 'command.log').open('wb') as log:
        with subprocess.Popen(cmd, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT, start_new_session=True) as proc:
            timed_out = False
            try:
                proc.wait(timeout=BUDGET)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
    elapsed = monotonic() - started

    report = {'case': case, 'arm': arm, 'cpu': core, 'command_seconds': elapsed,
              'exit_code': proc.returncode, 'timed_out': timed_out,
              'source_sha256': source_hashes, 'status': 'failed'}
    patch = folder / 'patch.v'
    if not timed_out and proc.returncode == 0 and patch.is_file() and not patch.is_symlink():
        for name, expected in source_hashes.items():
            if fingerprint(folder / name) != expected:
                raise ValueError(f'command modified an official input for {case}/{name}')
        text = patch.read_text()
        proof = verify(folder / 'g1.v', folder / 'r2.v', text, 120.)
        exact_scope = {name: source_hashes[name] for name in ('g1.v', 'r2.v')}
        patch_sha = fingerprint(patch)
        if (proof.get('artifact_sha256') != patch_sha
                or proof.get('source_sha256') != exact_scope):
            raise ValueError(f'{case}/{arm} verifier used different input or patch bytes')
        report.update(status=proof['status'], cost=eco_patch_cost(text)['cost'],
                      artifact_sha256=patch_sha, raw_proof=proof)
    dump(folder / 'receipt.json', report)
    print(case, arm, core, report['status'], report.get('cost'), round(elapsed, 3), flush=True)
    return report


def run_lane(lab, directory, core, cases, organizer):
    # On Linux pid 0 selects the calling thread. Proof subprocesses then inherit this core.
    os.sched_setaffinity(0, {core})
    for case in cases:
        arms = ARMS if int(case[-2:]) % 2 else ARMS[::-1]
        for arm in arms:
            run_arm(case, arm, core, directory, lab, organizer[case])


def summarize(directory):
    pairs = []
    for case in CASES:
        before, after = (json.loads((directory / case / arm / 'receipt.json').read_bytes())
                         for arm in ARMS)
        if before['cpu'] != after['cpu'] or before['source_sha256'] != after['source_sha256']:
            raise ValueError(f'{case} did not receive matched conditions')
        pairs.append({'case': case, 'before': before, 'after': after})
    summary = {
        arm: {'proved': sum(pair[arm]['status'] == 'proved' for pair in pairs),
              'proved_cost': sum(pair[arm]['cost'] for pair in pairs if pair[arm]['status'] == 'proved'),
              'command_seconds': sum(pair[arm]['command_seconds'] for pair in pairs)}
        for arm in ARMS
    }
    both = [row for row in pairs if row['before']['status'] == row['after']['status'] == 'proved']
    summary['matched'] = {
        'proved_pairs': len(both),
        'equal_cost': sum(row['before']['cost'] == row['after']['cost'] for row in both),
        'lower_cost': sum(row['after']['cost'] < row['before']['cost'] for row in both),
        'higher_cost': sum(row['after']['cost'] > row['before']['cost'] for row in both),
        'byte_identical': sum(row['after']['artifact_sha256'] == row['before']['artifact_sha256']
                              for row in both),
    }
    return {'summary': summary, 'pairs': pairs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('lab', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--jobs', type=int, default=4)
    args = parser.parse_args()
    lab, output = args.lab.resolve(), args.output.resolve()
    output.mkdir()
    cores = choose_cores(args.jobs)
    cases = [f'test{i:02d}' for i in ORDER]
    lanes = [cases[i::len(cores)] for i in range(len(cores))]
    organizer = organizer_sources()
    for case in CASES:
        for filename, checksum in organizer[case].items():
            if fingerprint(CORPUS / case / filename) != checksum:
                raise ValueError(f'{case}/{filename} does not match organizer archive bytes')
    arms = {}
    for arm in ARMS:
        wheel, = (lab / f'wheel-{arm}').glob('*.whl')
        arms[arm] = {'revision': (lab / f'{arm}.revision').read_text().strip(),
                     'wheel_sha256': fingerprint(wheel),
                     'entry_point_sha256': fingerprint(lab / arm / 'bin/eco')}
    plan = {'schema': 'netx.eco-unit-floor-pair.v1', 'platform': platform.platform(),
            'toolchain': fingerprints(), 'per_case_seconds': BUDGET,
            'deps_sha256': fingerprint(lab / 'dependencies.txt'),
            'driver_sha256': fingerprint(Path(__file__)), 'arms': arms,
            'lanes': {str(cpu): items for cpu, items in zip(cores, lanes, strict=True)},
            'order': 'before/after on odd cases and after/before on even cases',
            'inputs': {case: organizer[case] for case in CASES}}
    dump(output / 'plan.json', plan)
    with ThreadPoolExecutor(max_workers=len(cores)) as pool:
        pending = [pool.submit(run_lane, lab, output, core, items, organizer)
                   for core, items in zip(cores, lanes, strict=True)]
        for task in pending:
            task.result()
    result = summarize(output)
    dump(output / 'report.json', result)
    print(json.dumps(result['summary']), flush=True)
    return 0 if result['summary']['matched']['proved_pairs'] == len(CASES) else 1


if __name__ == '__main__':
    raise SystemExit(main())
