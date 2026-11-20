"""Audit the installed ICCAD 2022 command against the 30 proved artifacts."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys

from benchmarks.installed_contest import execute, grade_reverse
from benchmarks.public_artifacts import FRAMEWORK, ROOT
from benchmarks.contest_rules import PROFILES
from netx.application.toolchain import fingerprints
from paired import dump, fingerprint


def run_lane(cases, core, out, command, installed):
    os.sched_setaffinity(0, {core})
    for reference in cases:
        case = reference['case']
        expected = reference['artifact_sha256']
        source_hash = reference['inputs']['top_primitive.v']
        source = ROOT / 'benchmarks' / 'iccad22' / 'testcase' / case / 'top_primitive.v'
        name = 'test07-low-slice' if case == 'test07' else case
        artifact = FRAMEWORK / 'artifacts' / 'iccad2022-a' / f'{name}.v'
        folder = out / case
        folder.mkdir()
        inp = folder / 'top_primitive.v'
        output = folder / 'candidate.v'
        inp.write_bytes(source.read_bytes())
        if fingerprint(inp) != source_hash or fingerprint(artifact) != expected:
            raise ValueError(f'{case} reference does not match its recorded SHA-256')

        # Start each solver with only the installed package and its dependencies.
        args = ['env', f'PYTHONPATH={installed}', str(command),
                '-input', inp.name, '-output', output.name]
        result = execute(args, folder, PROFILES['reverse']['seconds'])
        result.update(case=case, cpu=core, source_sha256=source_hash, status='failed')
        if result['exit_code'] == 0 and not result['timed_out'] and output.is_file() and not output.is_symlink():
            if fingerprint(inp) != source_hash:
                raise ValueError(f'{case} solver changed the input')
            text = output.read_text()
            result.update(grade_reverse(inp, text, artifact, source_hash, expected, reprove=False))
            result.update(artifact_sha256=fingerprint(output),
                          matches_proved_bytes=fingerprint(output) == expected)
        dump(folder / 'receipt.json', result)
        print(case, result['status'], result.get('cost'), round(result['command_seconds'], 3), flush=True)


def sibling_group(cpu):
    path = Path(f'/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list')
    return path.read_text().strip()


def main(lab):
    out = lab / 'reverse-run-01'
    reference_path = FRAMEWORK / 'installed-d0418da-results.json'
    reference = json.loads(reference_path.read_bytes())
    cases = sorted(reference['cases']['reverse'], key=lambda row: -row['command_seconds'])
    eco = json.loads((lab / 'run-01' / 'plan.json').read_bytes())
    groups = {sibling_group(cpu) for cpu in eco['lanes']}
    cores = []
    for cpu in sorted(os.sched_getaffinity(0)):
        group = sibling_group(cpu)
        if group not in groups:
            cores.append(cpu)
            groups.add(group)
        if len(cores) == 4:
            break
    if len(cores) != 4:
        raise ValueError('insufficient physical cores disjoint from the paired ECO run')

    # Spread predicted command durations across cores before launching.
    lanes = {core: [] for core in cores}
    weights = dict.fromkeys(cores, 0.)
    for case in cases:
        core = min(cores, key=weights.__getitem__)
        lanes[core].append(case)
        weights[core] += case['command_seconds']
    command = lab / 'after' / 'bin' / 'netx-iccad22'
    installed = f'{lab / "after"}:{lab / "deps"}'
    out.mkdir()
    plan = {'revision': (lab / 'after.revision').read_text().strip(),
            'reference_manifest_sha256': fingerprint(reference_path),
            'executable_sha256': fingerprint(command), 'toolchain': fingerprints(),
            'per_case_seconds': PROFILES['reverse']['seconds'],
            'arisca_sha256': fingerprint(Path(os.environ['NETX_ARISCA'])),
            'lanes': {core: [row['case'] for row in batch] for core, batch in lanes.items()}}
    dump(out / 'plan.json', plan)
    with ThreadPoolExecutor(max_workers=len(cores)) as pool:
        tasks = [pool.submit(run_lane, batch, core, out, command, installed) for core, batch in lanes.items()]
        for task in tasks:
            task.result()
    rows = [json.loads((out / case['case'] / 'receipt.json').read_bytes()) for case in cases]
    proved = [row for row in rows if row['status'] == 'proved']
    summary = {'proved': len(proved), 'cost': sum(row['cost'] for row in proved),
               'matches_proved_bytes': sum(row['matches_proved_bytes'] for row in proved),
               'command_seconds': sum(row['command_seconds'] for row in rows)}
    dump(out / 'report.json', dict(plan=plan, summary=summary, cases=rows))
    print(json.dumps(summary), flush=True)
    return int(len(proved) != len(cases))


if __name__ == '__main__':
    raise SystemExit(main(Path(sys.argv[1]).resolve()))
