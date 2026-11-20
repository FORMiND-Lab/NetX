from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys

from benchmarks.contest_rules import PROFILES
from paired import dump, fingerprint, organizer_sources, run_arm

lab = Path(sys.argv[1])
out = lab/'eco-run-01'
out.mkdir()
original_plan = json.loads((lab/'run-01'/'plan.json').read_bytes())
lanes = original_plan['lanes']
sources = organizer_sources()
wheel, = (lab/'wheel-after').glob('*.whl')
plan = dict(lanes=lanes, revision=(lab/'after.revision').read_text().strip(),
            per_case_seconds=PROFILES['eco2021']['seconds'], sources=sources,
            wheel_sha256=fingerprint(wheel))
dump(out/'plan.json', plan)

def lane(cpu, cases):
    os.sched_setaffinity(0, {cpu})
    return [run_arm(case, 'after', cpu, out, lab, sources[case]) for case in cases]

with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
    jobs = [pool.submit(lane, int(cpu), cases) for cpu, cases in lanes.items()]
    rows = [row for job in jobs for row in job.result()]
proved = [row for row in rows if row['status']=='proved']
summary = {'proved':len(proved),'cost':sum(row['cost'] for row in proved),
           'command_seconds':sum(row['command_seconds'] for row in rows)}
dump(out/'report.json', dict(plan=plan, summary=summary, cases=rows))
print(json.dumps(summary), flush=True)
raise SystemExit(int(len(proved)!=len(sources)))
