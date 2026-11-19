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


def _partition_jobs(anonymous, digest, decomposition):
    """Read untrusted scheduling hints bound to the final artifact bytes."""
    path = 'work/partition_plan.json'
    with os.fdopen(safe_open(anonymous,path),'rb') as stream:
        data = stream.read(65537)
    if len(data)>65536:
        raise ValueError('partition plan exceeds 64 KiB')
    plan = json.loads(data)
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
        cap = min(1800., deadline-time.monotonic()-COMPOSITION_RESERVE_SECONDS)
        if cap<1:
            return None, attempts, 'partition budget exhausted before composition reserve'
        scope = {key:value for key,value in job.items() if key!='contexts'}
        options = dict(scope, verilog=arguments['verilog'], decomposition=arguments['decomposition'],
                       budget_s=cap-.25)
        receipt = app.call({'session_id':sid,'operation':'prove_component_chunk',
                            'arguments':options,'timeout':cap})
        result = receipt['result']
        attempts.append({**scope,'evidence_id':receipt['evidence_id'],'seconds':receipt['seconds'],
                         'status':result.get('status',receipt['status']),'reason':receipt.get('reason')})
        if not (receipt['status']=='observed' and result.get('status')=='proved'
                and result.get('complete') is True and result.get('planned')==job['contexts']):
            return None, attempts, 'inconclusive or incomplete independent chunk'
        evidence_ids.append(receipt['evidence_id'])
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


def grade_final_rtl(case,anonymous,out,timeout=120,*,partitioned=False):
    from netx.application.service import Investigation
    started=time.monotonic();result={'status':'unknown'}
    try:
        with os.fdopen(safe_open(anonymous,'work/candidate.v'),'rb') as stream:text_bytes=stream.read(2_000_001)
        if len(text_bytes)>2_000_000:raise ValueError('candidate exceeds2MB')
        text=text_bytes.decode();digest=hashlib.sha256(text_bytes).hexdigest()
        (out/'candidate.v').write_bytes(text_bytes);result['artifact_sha256']=digest
        witnesses={};decomposition=None;witness_status='absent'
        try:
            with os.fdopen(safe_open(anonymous,'work/witnesses.json'),'rb') as stream:data=stream.read(1_000_001)
            if len(data)>1_000_000:raise ValueError('witness file exceeds1MB')
            hints=json.loads(data);assert isinstance(hints,dict)
            if hints.get('artifact_sha256')!=digest:raise ValueError('witness artifact SHA mismatch')
            outputs=hints.get('outputs',{});assert isinstance(outputs,dict) and len(outputs)<=256
            if any(not isinstance(v,str) or not 0<len(v)<=65536 for v in outputs.values()):raise ValueError('invalid witness expression')
            # Validate names/syntax before verification, then discard malformed
            # hints symmetrically. They cannot invalidate otherwise correct RTL.
            from netx.api.session import Session
            from netx.api.exprparse import parse_expr
            from netx.expr.ast import variables
            original=Session(str(case/'top_primitive.v'));widths={w.name:w.width for w in original.base.in_words}
            if set(outputs)-{w.name for w in original.base.out_words}:raise ValueError('unknown witness output')
            for expression in outputs.values():
                if variables(parse_expr(expression,widths))-widths.keys():raise ValueError('non-PI witness')
            if 'decomposition' in hints:
                from netx.contracts.decomposition import validate as validate_decomposition
                try:decomposition=validate_decomposition(hints['decomposition'])
                except Exception as exc:raise ValueError('invalid decomposition schema: '+str(exc)[:300]) from exc
            witnesses=outputs;witness_status='untrusted-proposals'
        except FileNotFoundError:pass
        except (ValueError,TypeError,AssertionError,OSError) as exc:witness_status='ignored-invalid: '+str(exc)[:500]
        result['witnesses']={'status':witness_status,'outputs':sorted(witnesses),'decomposition_entries':len(decomposition['entries']) if decomposition else 0}
        app=Investigation(out/'hybrid-grader-db');opened=app.open({'path':str(case/'top_primitive.v')})
        arguments={'verilog':text,'witnesses':witnesses,'abc_timeout':timeout}
        if decomposition is not None:arguments['decomposition']=decomposition
        sid = opened['session_id']
        answer = None
        deadline = started+PARTITION_GRADE_SECONDS
        if partitioned and decomposition is not None:
            try:
                jobs = _partition_jobs(anonymous,digest,decomposition)
                answer,attempts,reason = _partition_check(app,sid,arguments,jobs,deadline)
                result['partition_plan'] = {'status':answer['status'] if answer else 'unknown',
                                            'attempts':attempts,'reason':reason}
            except FileNotFoundError:
                result['partition_plan'] = {'status':'absent'}
            except (ValueError,TypeError,AssertionError,OSError) as exc:
                result['partition_plan'] = {'status':'ignored','reason':str(exc)[:500]}
        if answer is None or answer['status']!='proved':
            cap = min(900.,deadline-time.monotonic()) if partitioned else 900.
            if cap>=.001:
                answer=app.call({'session_id':sid,'operation':'check_artifact',
                                 'arguments':arguments,'timeout':cap})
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
