"""Expose actual source-RTL cost separately from semantic proof/AST heuristics."""
from pathlib import Path
import hashlib


def audit_result(session, result):
    """Annotate a returned artifact; scoring failure never erases its proof.

    The optional scorer implements the published ICCAD 2022 formula, not the
    official executable. Its reduction denominator is the original primitive
    gate count. Original source cost remains a separate descriptive metric.
    """
    text=result.get('candidate_verilog')
    if not isinstance(text,str):return result
    audit={'status':'unavailable','metric':'independent published-formula source RTL audit, not official checker',
           'candidate_sha256':hashlib.sha256(text.encode()).hexdigest(),
           'candidate_cost':None,'original_cost':None,'reduction':None,
           'original_gate_count':None,'reduction_denominator':'input-primitive-gate-count',
           'required_reduction':0.7,'passes_reduction_threshold':None}
    result['rtl_cost_audit']=audit
    proved=result.get('status')=='proved' and result.get('artifact_status')=='proved'
    result['quality_accepted']=None if proved else False
    try:
        from exp.rtl_cost import source_cost,gate_reduction
        candidate=source_cost(text,top='top')
        audit.update(status='partial',parser=candidate['parser'],candidate_cost=candidate['cost'],
                     candidate_cost_by_operator=candidate['cost_by_operator'])
        path=Path(session.path)
        if path.suffix.lower() not in ('.v','.sv'):
            raise ValueError('original input is not source RTL')
        original_bytes=path.read_bytes()
        orig_sha=hashlib.sha256(original_bytes).hexdigest()
        audit['original_source_sha256']=orig_sha
        from netx.verify.cache import load_cached_source_cost, store_cached_source_cost
        parser_ver=candidate.get('parser','unknown')
        original=load_cached_source_cost(orig_sha, parser_ver)
        if original is None:
            original=source_cost(original_bytes.decode())
            store_cached_source_cost(orig_sha, parser_ver, original)
        audit.update(original_cost=original['cost'],original_top=original['top'],
                     original_cost_by_operator=original['cost_by_operator'])
        audit.update(status='measured',**gate_reduction(candidate['cost'],original))
        result['quality_accepted']=proved and audit['passes_reduction_threshold']
    except (ImportError,OSError,UnicodeError,ValueError,TypeError,RuntimeError) as exc:
        audit['reason']=f'{type(exc).__name__}: {exc}'[:1000]
    return result
