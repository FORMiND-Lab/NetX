"""Symmetric external grading of the final file, with optional untrusted hints."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import time
from benchmarks.agent_only_tools import safe_open


def grade_final_rtl(case,anonymous,out,timeout=120):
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
        answer=app.call({'session_id':opened['session_id'],'operation':'check_artifact',
                         'arguments':arguments,'timeout':900.})
        record=app.ledger.evidence(answer['evidence_id']);app.export(opened['session_id'],out/'hybrid-evidence.json')
        q=record['result'];proof=q.get('artifact_proof',{})
        if record['status']=='proved':
            if proof.get('status')!='proved' or proof.get('artifact_sha256')!=digest:raise ValueError('final-file certificate mismatch')
        audit=q.get('rtl_cost_audit',{});cost_audit=dict(audit,cost=audit.get('candidate_cost'))
        result.update(status=record['status'] if record['status'] in ('proved','refuted') else 'unknown',
                      proof=proof,evidence_id=record['evidence_id'],reason=record.get('reason'),
                      cost_audit=cost_audit)
    except FileNotFoundError:result.update(status='unknown',reason='final artifact missing')
    except Exception as exc:result.update(status='unknown',reason=f'{type(exc).__name__}: {exc}'[:2000])
    result.update(seconds=time.monotonic()-started,grading_scope='symmetric external final-file check; post-run time is separate from model workflow;900s outer operation cap')
    return result
