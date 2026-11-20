"""Check one weighted collection policy change against the original netlist."""

from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import sys
from textwrap import dedent
from time import monotonic

from netx.api.session import Session
from netx.poly import adders, weighted_moment


source, output = map(Path, sys.argv[1:])
old = weighted_moment.WeightedPolynomial.substitute
base = dedent(inspect.getsource(old))
control = 'max(4096, 2 * self.nodes_after_collection)'
trial = 'max(16384, 3 * self.nodes_after_collection)'
assert base.count(control) == 1
context = vars(weighted_moment).copy()
exec(compile(base.replace(control, trial), '<collection-pilot>', 'exec'), context)
replacement = context['substitute']
graph = Session(str(source), 0).base
assert len(os.sched_getaffinity(0)) == 1
report = {'source_sha256': sha256(source.read_bytes()).hexdigest(),
          'affinity': sorted(os.sched_getaffinity(0)), 'control': control, 'candidate': trial,
          'runtime_sha256': sha256(Path(weighted_moment.__file__).read_bytes()).hexdigest(), 'arms': {}}

for label, method in ('candidate', replacement), ('baseline', old):
    weighted_moment.WeightedPolynomial.substitute = method
    times = monotonic()
    polys, trace = adders.recover_polynomials(graph, deadline=times + 400., backend='weighted')
    assert len(polys) == 1 and all(value is not None for value in polys.values())
    p = trace['outputs'][0]
    result = {'operation_seconds': monotonic() - times, 'view_digest': trace['view_digest'],
              'relation_digest': trace['relation_digest'], 'queries': trace['queries'],
              'weighted_output': p}
    report['arms'][label] = result
    (output / f'{label}.json').write_text(json.dumps(result, indent=2) + '\n')
    print(label, result['operation_seconds'], p['seconds'], p['collections'], p['polynomial_digest'], flush=True)

before, after = (report['arms'][arm] for arm in ('baseline', 'candidate'))
assert all(before[key] == after[key] for key in ('view_digest', 'relation_digest', 'queries'))
assert before['weighted_output']['polynomial_digest'] == after['weighted_output']['polynomial_digest']
assert before['weighted_output']['terms'] == after['weighted_output']['terms']
(output / 'pair.json').write_text(json.dumps(report, indent=2) + '\n')
