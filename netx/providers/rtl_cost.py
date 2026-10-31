"""Expose actual source-RTL cost separately from semantic proof/AST heuristics."""
from pathlib import Path
import hashlib


def audit_result(session, result):
    """Annotate a returned artifact; scoring failure never erases its proof.

    The optional scorer implements the published ICCAD 2022 formula, not the
    official executable. Never substitute gate count or expression cost for
    an unavailable original source score.
    """
    text=result.get('candidate_verilog')
    if not isinstance(text,str):return result
    audit={'status':'unavailable','metric':'independent published-formula source RTL audit, not official checker',
           'candidate_sha256':hashlib.sha256(text.encode()).hexdigest(),
           'candidate_cost':None,'original_cost':None,'reduction':None,
           'required_reduction':0.7,'passes_reduction_threshold':None}
    result['rtl_cost_audit']=audit
    proved=result.get('status')=='proved' and result.get('artifact_status')=='proved'
    result['quality_accepted']=None if proved else False
    try:
        from exp.rtl_cost import source_cost
        candidate=source_cost(text,top='top')
        audit.update(status='partial',parser=candidate['parser'],candidate_cost=candidate['cost'],
                     candidate_cost_by_operator=candidate['cost_by_operator'])
        path=Path(session.path)
        if path.suffix.lower() not in ('.v','.sv'):
            raise ValueError('original input is not source RTL')
        original_bytes=path.read_bytes()
        audit['original_source_sha256']=hashlib.sha256(original_bytes).hexdigest()
        original=source_cost(original_bytes.decode())
        audit.update(original_cost=original['cost'],original_top=original['top'],
                     original_cost_by_operator=original['cost_by_operator'])
        if original['cost']<=0:raise ValueError('percentage reduction requires positive original source cost')
        # Integer comparison avoids a rounding decision at exactly 70 percent.
        passes=10*candidate['cost']<=3*original['cost']
        audit.update(status='measured',reduction=1-candidate['cost']/original['cost'],
                     passes_reduction_threshold=passes)
        result['quality_accepted']=proved and passes
    except (ImportError,OSError,UnicodeError,ValueError,TypeError,RuntimeError) as exc:
        audit['reason']=f'{type(exc).__name__}: {exc}'[:1000]
    return result
