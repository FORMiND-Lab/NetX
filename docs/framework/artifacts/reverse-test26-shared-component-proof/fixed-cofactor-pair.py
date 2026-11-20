import json
from hashlib import sha256
from pathlib import Path
import sys
from time import monotonic

from netx.application.service import Investigation

root=Path.cwd()
work=Path(sys.argv[1])
case=root/'benchmarks/iccad22/testcase/test26/top_primitive.v'
artifact=root/'docs/framework/artifacts/iccad2022-a/test26.v'
candidate=artifact.read_text()
binding=json.loads(artifact.with_suffix('.proof.json').read_bytes())
artifact_hash=sha256(candidate.encode()).hexdigest()
source_hash=sha256(case.read_bytes()).hexdigest()
assert binding['artifact_sha256']==artifact_hash
region=next(c for c in binding['partition']['components'] if c['word']=='cut10')
assert region['contexts']==512
receipts={}
digests={}
identities={}
for name,size in [('combined',128),('control',32)]:
    app=Investigation(work/name)
    state=app.open({'path':str(case)},timeout=30.)
    assert state['status']=='observed'
    session=state['session_id']
    arm=[]
    rows={}
    start=monotonic()
    for offset in range(384,512,size):
        response=app.call({'session_id':session,'operation':'prove_component_chunk',
             'arguments':{'word':region['word'], 'controls':region['controls'],
                'start':offset,'count':size,'verilog':candidate,'decomposition':binding['decomposition'],
                'budget_s':260.,'allow_prefix':False},'timeout':265.})
        if response.get('result',{}).get('omitted'):
            response=app.ledger.evidence(response['evidence_id'])
        result=response['result']
        assert response['status']=='observed' and result['status']=='proved' and result['complete']
        assert result['planned']==512 and result['start']==offset and result['count']==size
        assert result['identity']['original_source_sha256']==source_hash
        assert result['identity']['artifact_sha256']==artifact_hash
        if name in identities:
            assert result['identity']==identities[name]
        identities[name]=result['identity']
        for leaf in result['leaves']:
            assert leaf['accepted'] and leaf['index'] not in rows
            rows[leaf['index']]=leaf['view_digest']
        rec={k:result[k] for k in ('start','count','bdd_calls','native_bdd_proofs','identical_cofactors_reused','leaves_digest')}
        rec.update(seconds=response['seconds'],evidence_id=response['evidence_id'])
        arm.append(rec)
        print(name, rec, flush=True)
    assert set(rows)==set(range(384,512))
    receipts[name]={'chunks':arm,'wall_seconds':monotonic()-start,'proof_seconds':sum(row['seconds'] for row in arm)}
    digests[name]=rows
assert digests['combined']==digests['control'] and identities['combined']==identities['control']
out={'source_sha256':source_hash,'artifact_sha256':artifact_hash,'scope':identities['combined'],
     'first':384,'end':512,'compared_views':len(digests['control']),'arms':receipts}
(work/'matched.json').write_text(json.dumps(out,indent=2)+'\n')
print('COMPLETE', [(name, r['wall_seconds']) for name,r in receipts.items()],flush=True)
