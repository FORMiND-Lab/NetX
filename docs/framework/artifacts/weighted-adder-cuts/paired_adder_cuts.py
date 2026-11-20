"""Compare ordered exact cut records and selected identities on one core."""

from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import sys
from time import monotonic

from netx.api.session import Session
from netx.domain.identity import digest
from netx.poly import adders


alternate, corpus, scratch = map(Path, sys.argv[1:])
spec = spec_from_file_location('netx.poly.adders_trial', alternate)
candidate = module_from_spec(spec)
sys.modules[spec.name] = candidate
spec.loader.exec_module(candidate)
assert len(os.sched_getaffinity(0)) == 1
measurements = []
for name, order in [('test22', ('baseline', 'candidate')), ('test24', ('candidate', 'baseline'))]:
    source = corpus / name / 'top_primitive.v'
    graph = adders._snapshot(Session(str(source), 0).base)
    info = {'case': name, 'source_sha256': sha256(source.read_bytes()).hexdigest(), 'arms': {}}
    for arm in order:
        kernel = adders if arm == 'baseline' else candidate
        started = monotonic()
        matches, stats = kernel._enumerate_cuts(graph, kernel.Budget(started + 240.))
        interval = monotonic() - started
        relations = kernel._local_relations(graph, matches)
        hasher = sha256()
        for leaves, values in matches.items():
            hasher.update(json.dumps([leaves, values], separators=(',', ':')).encode())
        info['arms'][arm] = {
            'enumeration_seconds': interval, 'cut_records': sum(map(len, matches.values())),
            'cut_keys': len(matches), 'ordered_tables_sha256': hasher.hexdigest(),
            'relations': len(relations), 'ordered_relation_digest': digest(relations),
        }
        print(json.dumps(dict(info['arms'][arm], case=name, arm=arm)), flush=True)
        del matches, relations
    fields = set(info['arms']['baseline']) - {'enumeration_seconds'}
    assert all(info['arms']['baseline'][key] == info['arms']['candidate'][key] for key in fields)
    measurements.append(info)
document = {'cpu_affinity': sorted(os.sched_getaffinity(0)), 'candidate_sha256': sha256(alternate.read_bytes()).hexdigest(),
            'baseline_sha256': sha256(Path(adders.__file__).read_bytes()).hexdigest(), 'measurements': measurements}
(scratch / 'paired.json').write_text(json.dumps(document, indent=2) + '\n')
