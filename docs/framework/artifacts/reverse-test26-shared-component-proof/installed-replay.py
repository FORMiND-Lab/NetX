from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from time import monotonic

d,lab,repo,mode=Path(sys.argv[1]),Path(sys.argv[2]),Path(sys.argv[3]),sys.argv[4]
source=repo/'benchmarks/iccad22/testcase/test26/top_primitive.v'
known=repo/'docs/framework/artifacts/iccad2022-a/test26.v'
source_hash,rtl_hash=sha256(source.read_bytes()).hexdigest(),sha256(known.read_bytes()).hexdigest()

def log(event, **fields):
    print(json.dumps(dict(event=event,**fields)),flush=True)

if mode=='app':
    from netx.application.service import Investigation
    from netx.application.partitioning import partition_jobs, prove_partitioned_artifact

    app=Investigation(d/'workspace')
    opened=app.open({'path':str(source)},timeout=30.)
    assert opened['status']=='observed'
    sid=opened['session_id']
    started=monotonic()
    invoke=app.call
    def observed(call):
        result=invoke(call)
        log(call['operation'], word=call.get('arguments',{}).get('word'),
            status=result['status'],seconds=result['seconds'],evidence_id=result.get('evidence_id'))
        return result
    app.call=observed
    proposed=app.call({'session_id':sid,'operation':'propose_shifted_hierarchy','arguments':{},'timeout':12.})
    assert proposed['status']=='candidate'
    p=app.ledger.evidence(proposed['evidence_id'])['result']
    text=p['candidate_verilog']
    assert p['original_source_sha256']==source_hash and sha256(text.encode()).hexdigest()==rtl_hash
    assert p['shared_component_proof_candidates']=={'tap1':'tap0','tap2':'tap0','tap3':'tap0'},p['shared_component_proof_candidates']
    log('plan',reused=p['shared_component_proof_candidates'],components=p['partition_plan']['components'])
    jobs=partition_jobs(p['partition_plan'],rtl_hash,p['decomposition'])
    check,attempts,reason=prove_partitioned_artifact(
        app,sid,{'verilog':text,'decomposition':p['decomposition']},jobs,started+1650.)
    assert check and check['status']=='proved',reason
    record=app.ledger.evidence(check['evidence_id'])['result']
    proof=record['artifact_proof']
    assert record['original_source_sha256']==source_hash and proof['artifact_sha256']==rtl_hash
    assert record['proved_outputs']==record['outputs_total']==2
    actual={row['word']:row['structural_reuse'] for row in proof['components'] if 'structural_reuse' in row}
    assert {k:v['reference_word'] for k,v in actual.items()}==p['shared_component_proof_candidates']
    assert all(c['status']=='proved' for c in proof['components']) and proof['original_bridge']['status']=='proved'
    assert proof['composition']['status']=='equiv' and proof['composition']['observed_component_input_buses']==44
    local=dict(status='proved',source_sha256=source_hash,artifact_sha256=rtl_hash,shared=actual,attempts=attempts,
               app_seconds=monotonic()-started,source_bridge_status=proof['original_bridge']['status'],
               wiring=proof['composition']['observed_component_input_buses'])
    (d/'app-report.json').write_text(json.dumps(local,indent=2)+'\n')
    log('app-proved',seconds=local['app_seconds'],shared=sorted(actual),wiring=44)
elif mode=='cli':
    from benchmarks.installed_contest import execute, grade_reverse
    from benchmarks.contest_rules import PROFILES

    work=d/'cli-case'
    work.mkdir()
    copy=work/'top_primitive.v'
    copy.write_bytes(source.read_bytes())
    selected=work/'output.v'
    log('cli-start',source_sha256=source_hash)
    result=execute([str(d/'installed/bin/netx-iccad22'),'-input',copy.name,'-output',selected.name],
                   work,PROFILES['reverse']['seconds'])
    assert result['exit_code']==0 and not result['timed_out'],result
    assert sha256(copy.read_bytes()).hexdigest()==source_hash
    assert sha256(selected.read_bytes()).hexdigest()==rtl_hash
    grade=grade_reverse(copy,selected.read_text(),known,source_hash,rtl_hash,reprove=False)
    assert grade['status']=='proved' and grade['cost']==46 and grade['positional']
    result.update(grade=grade,source_sha256=source_hash,artifact_sha256=rtl_hash)
    (d/'cli-report.json').write_text(json.dumps(result,indent=2)+'\n')
    log('cli-proved',seconds=result['command_seconds'],cost=grade['cost'])
else:
    raise ValueError(mode)
