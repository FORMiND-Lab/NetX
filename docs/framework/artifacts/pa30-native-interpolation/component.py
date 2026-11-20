from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic
from netx.application.service import Investigation

repo, out, name, arm = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
p=repo/'benchmarks/iccad22/testcase/test26/top_primitive.v'
a=repo/'docs/framework/artifacts/iccad2022-a/test26.v'
source=sha256(p.read_bytes()).hexdigest()
artifact=sha256(a.read_bytes()).hexdigest()
ref=json.loads(a.with_suffix('.proof.json').read_bytes())
assert ref['artifact_sha256']==artifact
spec=next(row for row in ref['partition']['components'] if row['word']==name)
state=Investigation(out/'ledger')
target=state.open({'path':str(p)},timeout=40.)
assert target['status']=='observed'
begin=monotonic()
r=state.call({'session_id':target['session_id'],'operation':'prove_component_chunk',
    'arguments':{'verilog':a.read_text(),'decomposition':ref['decomposition'],'word':name,
                 'controls':spec['controls'],'start':0,'count':spec['contexts'],'budget_s':900.,'allow_prefix':False},
    'timeout':910.})
seconds=monotonic()-begin
if r.get('result',{}).get('omitted'):
    r=state.ledger.evidence(r['evidence_id'])
proof=r['result']
assert r['status']=='observed' and proof['status']=='proved' and proof['complete']
assert proof['identity']['original_source_sha256']==source
assert proof['identity']['artifact_sha256']==artifact
assert proof['start']==0 and proof['count']==proof['planned']==spec['contexts']
ordered=[(x['index'],x['view_digest']) for x in proof['leaves'] if x['accepted']]
assert [i for i,_ in ordered]==list(range(proof['count']))
data={'arm':arm,'word':name,'controls':spec['controls'],'scope':proof['identity'],'covered':len(ordered),
      'evidence_id':r['evidence_id'],'raw_views_sha256':sha256(json.dumps(ordered,separators=(',',':')).encode()).hexdigest(),
      'leaves_digest':proof['leaves_digest'],'affinity':sorted(os.sched_getaffinity(0)),
      'bdd_calls':proof['bdd_calls'],'native_calls':proof['native_bdd_calls'],'native_proofs':proof['native_bdd_proofs'],
      'identical_cofactors_reused':proof['identical_cofactors_reused'],
      'operation_seconds':r['seconds'],'wall_seconds':seconds}
(out/'receipt.json').write_text(json.dumps(data,indent=2)+'\n')
print(json.dumps(data),flush=True)
