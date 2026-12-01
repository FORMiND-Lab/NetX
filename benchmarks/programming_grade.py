"""Symmetric external grading of the final file, with optional untrusted hints."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import time
from benchmarks.agent_only_tools import safe_open
from netx.application.partitioning import partition_jobs, prove_partitioned_artifact as _partition_check

PARTITION_GRADE_SECONDS = 7200.
EXTENDED_WITNESS_SECONDS = 300.


def _read_bytes(anonymous, path, maximum):
    with os.fdopen(safe_open(anonymous,path),'rb') as stream:
        data = stream.read(maximum+1)
    if len(data)>maximum:
        raise ValueError(f'{path} exceeds {maximum} bytes')
    return data


def _partition_jobs(anonymous, digest, decomposition, path='work/partition_plan.json'):
    """Read untrusted scheduling hints bound to the final artifact bytes."""
    plan = json.loads(_read_bytes(anonymous,path,65536))
    return partition_jobs(plan, digest, decomposition)


def _submission_arguments(case, anonymous, text, sha, timeout, witness_path, *,
                          extended_witness=False):
    witnesses={};decomposition=None;strategy=None;status='absent';ignored_fields=[]
    try:
        hints=json.loads(_read_bytes(anonymous,witness_path,1_000_000))
        if not isinstance(hints,dict) or hints.get('artifact_sha256')!=sha:
            raise ValueError('witness artifact SHA mismatch')
        # Validate optional hint sections independently so an invalid PI expression
        # does not discard a valid declarative strategy or decomposition.
        if 'outputs' in hints and hints['outputs'] is not None:
            try:
                outputs=hints['outputs']
                if not isinstance(outputs,dict) or len(outputs)>256:
                    raise ValueError('invalid witness outputs')
                if any(not isinstance(v,str) or not 0<len(v)<=65536 for v in outputs.values()):
                    raise ValueError('invalid witness expression')
                if outputs:
                    from netx.api.session import Session
                    from netx.expr.parse import parse_expr
                    from netx.expr.ast import variables
                    original=Session(str(case/'top_primitive.v'))
                    widths={w.name:w.width for w in original.base.in_words}
                    if set(outputs)-{w.name for w in original.base.out_words}:
                        raise ValueError('unknown witness output')
                    for expression in outputs.values():
                        if variables(parse_expr(expression,widths))-widths.keys():
                            raise ValueError('non-PI witness')
                witnesses=outputs
            except (ValueError,TypeError,AssertionError,OSError,RecursionError) as exc:
                ignored_fields.append(f'outputs: {exc}'[:300])
        if 'decomposition' in hints and hints['decomposition'] is not None:
            try:
                from netx.contracts.decomposition import validate
                decomposition=validate(hints['decomposition'])
            except (ValueError,TypeError,AssertionError,OSError,RecursionError) as exc:
                ignored_fields.append(f'decomposition: {exc}'[:300])
        if 'strategy' in hints and hints['strategy'] is not None:
            try:
                from netx.contracts.strategy import validate_strategy
                strategy=validate_strategy(hints['strategy'])
            except (ValueError,TypeError,AssertionError,OSError,RecursionError) as exc:
                ignored_fields.append(f'strategy: {exc}'[:300])
        if witnesses or decomposition is not None or strategy is not None or not ignored_fields:
            status='untrusted-proposals'
        else:
            status='ignored-invalid: '+'; '.join(ignored_fields)[:500]
    except FileNotFoundError:
        pass
    except (ValueError,TypeError,AssertionError,OSError,RecursionError) as exc:
        status='ignored-invalid: '+str(exc)[:500]
    backend_timeout = timeout
    if extended_witness and witnesses and decomposition is None:
        backend_timeout = max(timeout, EXTENDED_WITNESS_SECONDS)
    arguments={'verilog':text,'witnesses':witnesses,'abc_timeout':backend_timeout}
    if decomposition is not None:
        arguments['decomposition']=decomposition
    if strategy is not None:
        arguments['strategy']=strategy
    summary={'status':status,'outputs':sorted(witnesses),
             'decomposition_entries':len(decomposition['entries']) if decomposition else 0,
             'strategy_kind':next((k for k in ('cuts','split','bridge') if k in strategy),None) if isinstance(strategy,dict) and strategy else None}
    if ignored_fields and status=='untrusted-proposals':
        summary['ignored_fields']=ignored_fields
    if extended_witness:
        summary['backend_timeout_seconds'] = backend_timeout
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


def _verify_rewrite_reference(app, sid, case, anonymous, out, final_text, timeout, deadline,
                              *, extended_witness=False):
    try:
        data=_read_bytes(anonymous,'work/reference.v',2_000_000)
        text=data.decode()
    except FileNotFoundError:
        return None,None
    except (ValueError,OSError) as exc:
        return None,{'status':'ignored','reason':str(exc)[:500]}
    sha=hashlib.sha256(data).hexdigest()
    (out/'reference.v').write_bytes(data)
    arguments,witness=_submission_arguments(case,anonymous,text,sha,timeout,'work/reference_witnesses.json',
                                            extended_witness=extended_witness)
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


def grade_final_rtl(case,anonymous,out,timeout=120,*,partitioned=False,extended_witness=False):
    from netx.application.service import Investigation
    started=time.monotonic();result={'status':'unknown'}
    try:
        text_bytes=_read_bytes(anonymous,'work/candidate.v',2_000_000)
        text=text_bytes.decode();digest=hashlib.sha256(text_bytes).hexdigest()
        (out/'candidate.v').write_bytes(text_bytes);result['artifact_sha256']=digest
        arguments,result['witnesses']=_submission_arguments(case,anonymous,text,digest,timeout,'work/witnesses.json',
                                                            extended_witness=extended_witness)
        app=Investigation(out/'hybrid-grader-db');opened=app.open({'path':str(case/'top_primitive.v')})
        sid = opened['session_id']
        answer = None
        deadline = started+PARTITION_GRADE_SECONDS if partitioned else None
        if partitioned:
            answer,reference=_verify_rewrite_reference(app,sid,case,anonymous,out,text,timeout,deadline,
                                                       extended_witness=extended_witness)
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
