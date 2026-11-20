"""Repeat the two ECO cases that previously reached the unit floor."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from statistics import median
import sys

from paired import ARMS, dump, organizer_sources, run_arm


def repeats(lab, out, case, core, sources):
    os.sched_setaffinity(0, {core})
    trials = []
    for index in range(1, 4):
        order = ARMS if (index + int(case[-2:])) % 2 else ARMS[::-1]
        trial = {arm: run_arm(case, arm, core, out / str(index), lab, sources) for arm in order}
        if any(row['status'] != 'proved' or row['cost'] != 2 for row in trial.values()):
            raise ValueError(f'{case} trial {index} did not emit two proved cost-two patches')
        trials.append(trial)
    return {'case': case, 'trials': trials, 'median_command_seconds': {
        arm: median(row[arm]['command_seconds'] for row in trials) for arm in ARMS}}


def main(lab):
    out = lab / 'eco-floor-repeats'
    out.mkdir()
    organizer = organizer_sources()
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(repeats, lab, out, case, core, organizer[case])
                for case, core in [('test06', 25), ('test07', 26)]]
        results = [job.result() for job in jobs]
    dump(out / 'report.json', {'results': results})
    return 0


if __name__ == '__main__':
    raise SystemExit(main(Path(sys.argv[1]).resolve()))
