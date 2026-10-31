"""Optional fixed recovery before an Agent, charged to the same case clock.

This is a separate hybrid policy, not an atomic/mixed IR ablation. A fixed
result can terminate the trial only with a full artifact proof and an
independently recomputed published-formula quality gate.
"""
from __future__ import annotations
import hashlib
import math
import time
from netx.api.session import MAX_PROOF_TIMEOUT


def settings(args):
    seconds=getattr(args,'preflight_seconds',0.0)
    proof=getattr(args,'preflight_proof_timeout',5.0)
    if not math.isfinite(seconds) or not 0<=seconds<=28800:
        raise ValueError('invalid preflight seconds')
    if not math.isfinite(proof) or not 0<proof<=MAX_PROOF_TIMEOUT:
        raise ValueError('invalid preflight proof timeout')
    if seconds and args.suite!='reverse':
        raise ValueError('preflight currently requires suite reverse')
    return {'enabled':bool(seconds),'seconds':seconds,'proof_timeout_seconds':proof,
            'flow':'wolfex','egraph':False,
            'budget_semantics':'opening and recovery share this prefix of the original case deadline',
            'policy_semantics':'fixed recovery followed by the selected Agent tool policy; not a pure IR ablation'}


def reverse_cost(artifact,source):
    from exp.rtl_cost import source_cost
    score=source_cost(artifact,top='top')
    original=source_cost(source.read_text(),top='top')['cost']
    return {'cost':score['cost'],'parser':score['parser'],'original_cost':original,
            'reduction':1-score['cost']/original if original else None,
            'passes_reduction_threshold':10*score['cost']<=3*original,
            'metric':'independent published-formula audit, not official executable'}


def gate(record,source):
    result=record.get('result',{});proof=result.get('artifact_proof',{})
    artifact=result.get('candidate_verilog')
    if not (record.get('operation')=='recover' and record.get('status')=='proved'
            and result.get('status')=='proved' and result.get('artifact_status')=='proved'
            and proof.get('status')=='proved' and isinstance(artifact,str) and artifact):
        return False,None,'no complete proved recovery artifact'
    if hashlib.sha256(artifact.encode()).hexdigest()!=proof.get('artifact_sha256'):
        return False,None,'artifact hash does not match proof'
    original=result.get('outputs',[]);actual=proof.get('outputs',[])
    names={r.get('po') for r in original}
    if not (original and len(names)==len(original)==len(actual)==result.get('outputs_total')==result.get('proved_outputs')
            and None not in names and names=={r.get('po') for r in actual}
            and all(r.get('status')=='proved' and r.get('proof') for r in original)
            and all(r.get('status')=='proved' and r.get('method') for r in actual)):
        return False,None,'incomplete public output proof coverage'
    try:cost=reverse_cost(artifact,source)
    except Exception as exc:return False,{'status':'unavailable','reason':str(exc)},'cost audit unavailable'
    return cost['passes_reduction_threshold'],cost,'quality gate passed' if cost['passes_reduction_threshold'] else 'quality threshold not met'


def run(app,opened,source,started,case_budget,config):
    begin=time.monotonic()
    remaining=min(config['seconds'],case_budget)-(begin-started)
    phase={'configuration':config,'accepted':False,'evidence_id':None,'status':'not-run',
           'opening_seconds':begin-started,'operation_seconds':0.0,'model_tokens':0}
    if opened['status']=='error' or remaining<=0:
        phase['reason']='opening failed or exhausted preflight budget'
    else:
        effective=min(config['proof_timeout_seconds'],remaining/4)
        phase.update(operation_deadline_seconds=remaining,effective_backend_seconds=effective)
        result=app.call({'session_id':opened['session_id'],'operation':'recover',
                         'arguments':{'flow':config['flow'],'abc_timeout':effective,'egraph':False},'timeout':remaining})
        # Read the immutable full record even if the presentation was truncated.
        record=app.ledger.evidence(result['evidence_id'])
        assert record['session_id']==opened['session_id'] and record['target_digest']==opened['target_digest']
        phase.update(evidence_id=record['evidence_id'],status=record['status'],operation_seconds=time.monotonic()-begin)
        accepted,cost,reason=gate(record,source)
        phase.update(accepted=accepted,cost_audit=cost,reason=reason)
    phase['seconds_from_case_start']=time.monotonic()-started
    # Cleanup and cost auditing are charged too. A late result may be retained
    # as evidence but must not turn an exhausted whole-case budget into success.
    if phase['seconds_from_case_start']>=case_budget:
        phase.update(accepted=False,reason='case deadline exhausted before preflight acceptance')
    return phase
