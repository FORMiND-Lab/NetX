"""Symmetric external grading of the final file, with optional untrusted hints."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import time
from benchmarks.agent_only_tools import safe_open
from netx.contracts.decomposition import MAX_COMPONENT_CONTEXTS

PARTITION_GRADE_SECONDS = 7200.
COMPOSITION_RESERVE_SECONDS = 600.
MAX_PARTITION_PROOF_CALLS = 128


def _read_bytes(anonymous, path, maximum):
    with os.fdopen(safe_open(anonymous,path),'rb') as stream:
        data = stream.read(maximum+1)
    if len(data)>maximum:
        raise ValueError(f'{path} exceeds {maximum} bytes')
    return data


def _partition_jobs(anonymous, digest, decomposition, path='work/partition_plan.json'):
    """Read untrusted scheduling hints bound to the final artifact bytes."""
    plan = json.loads(_read_bytes(anonymous,path,65536))
    if (not isinstance(plan,dict) or set(plan)!={'artifact_sha256','components'}
            or plan['artifact_sha256']!=digest):
        raise ValueError('invalid partition plan or artifact SHA mismatch')
    specs = plan['components']
    if not isinstance(specs,list) or not 1<=len(specs)<=16:
        raise ValueError('partition plan requires 1..16 component specifications')
    available = {entry['name'] for entry in decomposition['entries'] if 'component' in entry}
    jobs = []
    seen = set()
    for spec in specs:
        if not isinstance(spec,dict) or set(spec)!={'word','controls','contexts','chunk_size'}:
            raise ValueError('invalid partition component specification')
        word, controls = spec['word'], spec['controls']
        contexts, size = spec['contexts'], spec['chunk_size']
        if (not isinstance(word,str) or word not in available or word in seen
                or not isinstance(controls,list) or not 1<=len(controls)<=14
                or any(not isinstance(name,str) or not 1<=len(name)<=4096 for name in controls)
                or len(set(controls))!=len(controls)):
            raise ValueError('invalid or duplicate partition word or controls')
        if (type(contexts) is not int or not 2<=contexts<=MAX_COMPONENT_CONTEXTS
                or contexts & (contexts-1) or type(size) is not int or not 1<=size<=contexts):
            raise ValueError('partition contexts must be a supported power of two and chunk_size must fit')
        if len(jobs) + (contexts+size-1)//size > 64:
            raise ValueError('partition plan exceeds 64 chunks')
        seen.add(word)
        jobs.extend({'word':word,'controls':controls,'start':start,'count':min(size,contexts-start),
                     'contexts':contexts} for start in range(0,contexts,size))
    return jobs


def _partition_check(app, sid, arguments, jobs, deadline):
    attempts, evidence_ids = [], []
    for job in jobs:
        start, count = job['start'], job['count']
        while count:
            if len(attempts)==MAX_PARTITION_PROOF_CALLS:
                return None, attempts, 'partition proof call limit exhausted'
            cap = min(1800., deadline-time.monotonic()-COMPOSITION_RESERVE_SECONDS)
            if cap<1:
                return None, attempts, 'partition budget exhausted before composition reserve'
            scope = {'word':job['word'],'controls':job['controls'],'start':start,'count':count}
            options = dict(scope, verilog=arguments['verilog'], decomposition=arguments['decomposition'],
                           budget_s=cap-.25, allow_prefix=True)
            receipt = app.call({'session_id':sid,'operation':'prove_component_chunk',
                                'arguments':options,'timeout':cap})
            result = receipt['result']
            attempt = {**scope,'evidence_id':receipt['evidence_id'],'seconds':receipt['seconds'],
                       'status':result.get('status',receipt['status']),'reason':receipt.get('reason')}
            attempts.append(attempt)
            proved = result.get('count')
            if not (receipt['status']=='observed' and result.get('status')=='proved'
                    and result.get('complete') is True and result.get('planned')==job['contexts']
                    and result.get('start')==start and type(proved) is int and 0<proved<=count
                    and (proved==count or result.get('requested_count')==count)):
                return None, attempts, 'inconclusive or incomplete independent chunk'
            attempt['proved_count'] = proved
            evidence_ids.append(receipt['evidence_id'])
            start += proved
            count -= proved
    cap = min(1800., deadline-time.monotonic())
    if cap<1:
        return None, attempts, 'partition budget exhausted before composition'
    options = dict(arguments, decomposition_backend='actual_refined', component_proofs=evidence_ids,
                   abc_timeout=cap-.25, arithmetic_timeout=0.)
    receipt = app.call({'session_id':sid,'operation':'check_artifact',
                        'arguments':options,'timeout':cap})
    attempts.append({'operation':'check_artifact','status':receipt['status'],
                     'evidence_id':receipt['evidence_id'],'seconds':receipt['seconds']})
    return receipt, attempts, receipt.get('reason')


def _submission_arguments(case, anonymous, text, sha, timeout, witness_path):
    witnesses={};decomposition=None;status='absent'
    try:
        hints=json.loads(_read_bytes(anonymous,witness_path,1_000_000))
        if not isinstance(hints,dict) or hints.get('artifact_sha256')!=sha:
            raise ValueError('witness artifact SHA mismatch')
        outputs=hints.get('outputs',{})
        if not isinstance(outputs,dict) or len(outputs)>256:
            raise ValueError('invalid witness outputs')
        if any(not isinstance(v,str) or not 0<len(v)<=65536 for v in outputs.values()):
            raise ValueError('invalid witness expression')
        from netx.api.session import Session
        from netx.api.exprparse import parse_expr
        from netx.expr.ast import variables
        original=Session(str(case/'top_primitive.v'))
        widths={w.name:w.width for w in original.base.in_words}
        if set(outputs)-{w.name for w in original.base.out_words}:
            raise ValueError('unknown witness output')
        for expression in outputs.values():
            if variables(parse_expr(expression,widths))-widths.keys():
                raise ValueError('non-PI witness')
        if 'decomposition' in hints:
            from netx.contracts.decomposition import validate
            decomposition=validate(hints['decomposition'])
        witnesses=outputs;status='untrusted-proposals'
    except FileNotFoundError:
        pass
    except (ValueError,TypeError,AssertionError,OSError) as exc:
        status='ignored-invalid: '+str(exc)[:500]
    arguments={'verilog':text,'witnesses':witnesses,'abc_timeout':timeout}
    if decomposition is not None:
        arguments['decomposition']=decomposition
    summary={'status':status,'outputs':sorted(witnesses),
             'decomposition_entries':len(decomposition['entries']) if decomposition else 0}
    return arguments,summary


def _verify_submission(app, sid, anonymous, arguments, sha, deadline=None,
                       plan_path='work/partition_plan.json'):
    answer = None
    plan = None
    if deadline is not None and 'decomposition' in arguments:
        try:
            jobs = _partition_jobs(anonymous,sha,arguments['decomposition'],plan_path)
            answer,attempts,reason = _partition_check(app,sid,arguments,jobs,deadline)
            plan = {'status':answer['status'] if answer else 'unknown',
                    'attempts':attempts,'reason':reason}
        except FileNotFoundError:
            plan = {'status':'absent'}
        except (ValueError,TypeError,AssertionError,OSError) as exc:
            plan = {'status':'ignored','reason':str(exc)[:500]}
    if answer is None or answer['status']!='proved':
        cap = min(900.,deadline-time.monotonic()) if deadline is not None else 900.
        if cap>=.001:
            answer=app.call({'session_id':sid,'operation':'check_artifact',
                             'arguments':arguments,'timeout':cap})
    return answer,plan


def _verify_rewrite_reference(app, sid, case, anonymous, out, final_text, timeout, deadline):
    try:
        data=_read_bytes(anonymous,'work/reference.v',2_000_000)
        text=data.decode()
    except FileNotFoundError:
        return None,None
    except (ValueError,OSError) as exc:
        return None,{'status':'ignored','reason':str(exc)[:500]}
    sha=hashlib.sha256(data).hexdigest()
    (out/'reference.v').write_bytes(data)
    arguments,witness=_submission_arguments(case,anonymous,text,sha,timeout,'work/reference_witnesses.json')
    answer,plan=_verify_submission(app,sid,anonymous,arguments,sha,deadline-60.,'work/reference_partition_plan.json')
    summary={'status':answer['status'] if answer else 'unknown','artifact_sha256':sha,
             'witnesses':witness,'partition_plan':plan,'evidence_id':answer['evidence_id'] if answer else None}
    if answer is None or answer['status']!='proved':
        return None,summary
    cap=min(900.,deadline-time.monotonic())
    if cap<1:
        summary.update(status='unknown',reason='reference proof used the rewrite budget')
        return None,summary
    reply=app.call({'session_id':sid,'operation':'check_rewrite','timeout':cap,'arguments':{
        'verilog':final_text,'evidence_id':answer['evidence_id'],
        'artifact_sha256':sha,'abc_timeout':min(timeout,cap-.25)}})
    summary.update(status=reply['status'],rewrite_evidence_id=reply['evidence_id'])
    return reply,summary


def grade_final_rtl(case,anonymous,out,timeout=120,*,partitioned=False):
    from netx.application.service import Investigation
    started=time.monotonic();result={'status':'unknown'}
    try:
        text_bytes=_read_bytes(anonymous,'work/candidate.v',2_000_000)
        text=text_bytes.decode();digest=hashlib.sha256(text_bytes).hexdigest()
        (out/'candidate.v').write_bytes(text_bytes);result['artifact_sha256']=digest
        arguments,result['witnesses']=_submission_arguments(case,anonymous,text,digest,timeout,'work/witnesses.json')
        app=Investigation(out/'hybrid-grader-db');opened=app.open({'path':str(case/'top_primitive.v')})
        sid = opened['session_id']
        answer = None
        deadline = started+PARTITION_GRADE_SECONDS if partitioned else None
        if partitioned:
            answer,reference=_verify_rewrite_reference(app,sid,case,anonymous,out,text,timeout,deadline)
            if reference is not None:
                result['rewrite_reference']=reference
        if answer is None or answer['status'] not in ('proved','refuted'):
            final,plan=_verify_submission(app,sid,anonymous,arguments,digest,deadline)
            if final is not None:
                answer=final
            if plan is not None:
                result['partition_plan']=plan
        if answer is None:
            result.update(reason='external partitioned grader deadline exceeded')
            app.export(sid,out/'hybrid-evidence.json')
            result.update(seconds=time.monotonic()-started,grading_scope='external grade with a shared 7200 s partition cap')
            return result
        record=app.ledger.evidence(answer['evidence_id']);app.export(sid,out/'hybrid-evidence.json')
        q=record['result'];proof=q.get('artifact_proof',{})
        if record['status']=='proved':
            if proof.get('status')!='proved' or proof.get('artifact_sha256')!=digest:raise ValueError('final-file certificate mismatch')
        audit=q.get('rtl_cost_audit',{});cost_audit=dict(audit,cost=audit.get('candidate_cost'))
        result.update(status=record['status'] if record['status'] in ('proved','refuted') else 'unknown',
                      proof=proof,evidence_id=record['evidence_id'],reason=record.get('reason'),
                      cost_audit=cost_audit)
    except FileNotFoundError:result.update(status='unknown',reason='final artifact missing')
    except Exception as exc:result.update(status='unknown',reason=f'{type(exc).__name__}: {exc}'[:2000])
    cap_description = 'shared 7200 s partition cap' if partitioned else '900 s outer operation cap'
    result.update(seconds=time.monotonic()-started,grading_scope=f'{cap_description} for external final-file checking; measured separately from the model workflow')
    return result
