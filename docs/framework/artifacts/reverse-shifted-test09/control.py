import json
from pathlib import Path
from time import monotonic

from netx.api.session import Session
from netx.providers.rtl_artifact import check_artifact
from netx.verify import artifact

root = Path.cwd()
s = Session(str(root / 'benchmarks/iccad22/testcase/test09/top_primitive.v'))
reference = root / 'docs/framework/artifacts/iccad2022-a/test09.v'
witness = json.loads(reference.with_suffix('.proof.json').read_bytes())['outputs']
base = artifact.check_expr

def trace(*args, **kwargs):
    start = monotonic()
    result = base(*args, **kwargs)
    print(json.dumps(dict(timing='check_expr', seconds=monotonic()-start, status=result.status,
                          method=result.detail, diagnostics=result.proof_diagnostics)), flush=True)
    return result

artifact.check_expr = trace
t = monotonic()
result = check_artifact(s, reference.read_text(), witness, abc_timeout=300., arithmetic_timeout=0.,
                        deadline_monotonic=t+900.)
print(json.dumps(dict(timing='full-artifact-check', seconds=monotonic()-t, status=result['status'],
                      artifact_sha256=result['artifact_proof']['artifact_sha256'],
                      original_source_sha256=result.get('original_source_sha256'),
                      outputs=result['artifact_proof']['outputs'])), flush=True)
raise SystemExit(int(result['status'] != 'proved'))
