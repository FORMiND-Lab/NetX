"""Verify external RTL without admitting caller assertions into the word IR."""
from __future__ import annotations
import hashlib
from pathlib import Path
import tempfile
from netx.api.exprparse import parse_expr
from netx.expr.ast import variables
from netx.providers.rtl_cost import audit_result
from netx.verify.artifact import verify_hybrid_public
from netx.verify.rtl_text import lower_text,validate_text
from netx.verify.source_patch import _primitive_keywords


def check_artifact(session,verilog,witnesses=None,abc_timeout=30.0,decomposition=None):
    """Full original-interface check of independent candidate text.

    Optional PI-only expressions are untrusted witnesses, independently checked
    on both graphs. Existing solved expressions, words and proof labels are not
    consulted. This operation never stages a replacement or changes an IR word.
    """
    if session.focus_spec or session.states:
        return {'status':'unsupported','reason':'external RTL check requires the original combinational view'}
    validate_text(verilog)
    original_path=Path(session.path);raw=original_path.read_bytes()
    if original_path.suffix not in ('.v','.aig','.aag'):
        return {'status':'unsupported','reason':'unsupported original source format'}
    witnesses=witnesses or {};expected={w.name for w in session.base.out_words}
    if not isinstance(witnesses,dict) or set(witnesses)-expected:
        raise ValueError('witness keys must be original output names')
    widths={w.name:w.width for w in session.base.in_words};expressions={}
    for name,text in witnesses.items():
        if not isinstance(text,str) or not 0<len(text)<=65536:raise ValueError('witness must contain1..65536 characters')
        expr=parse_expr(text,widths)
        if variables(expr)-widths.keys():raise ValueError('witnesses may use original primary inputs only')
        expressions[name]=expr
    normalization=[]
    with tempfile.TemporaryDirectory(prefix='netx-rtl-original-') as directory:
        if original_path.suffix=='.v':
            # Independent Yosys frontend: proof does not rely on NetX's source
            # parser, overlay, committed expressions, or restored proof labels.
            text,normalization=_primitive_keywords(raw.decode())
            original=lower_text(text,Path(directory)/'original.aig',abc_timeout,session.base.name,max_source_bytes=128*1024*1024)
        else:original=session.base
        interface=lambda nl:{(w.name,w.width,w.is_input) for w in nl.in_words+nl.out_words}
        if interface(original)!=interface(session.base):
            return {'status':'unknown','reason':'independent original frontend interface disagrees with bound target'}
        attempt=None
        if decomposition is not None:
            from netx.verify.decomposition import verify as verify_decomposition
            attempt=verify_decomposition(session,verilog,decomposition,original,abc_timeout)
        if attempt is not None and attempt['status'] in ('proved','refuted'):proof=attempt
        else:
            proof=verify_hybrid_public(original,verilog,expressions,legal=session.legal,
                                       timeout=abc_timeout,strict_source=True)
            if attempt is not None:proof['decomposition_attempt']=attempt
    out={'status':proof['status'],'artifact_status':proof['status'],'artifact_proof':proof,
         'candidate_verilog':verilog,'scope':'combinational-all-original-outputs',
         'original_source_sha256':hashlib.sha256(raw).hexdigest(),
         'original_frontend':'independent closed Yosys RTL lowering' if original_path.suffix=='.v' else 'bound combinational AIGER',
         'original_primitive_case_normalization':normalization,'legal_domain':session.legal,
         'outputs_total':len(original.out_words),'proved_outputs':sum(o['status']=='proved' for o in proof['outputs']),
         'witness_policy':'PI proposals or explicit untrusted cut/component definitions; full source bridge and actual artifact required; no saved overlay assertions',
         'limitations':['two-state combinational RTL, one closed compilation unit; no preprocessor directives, external file tasks, state or black boxes',
                        'abc_timeout limits each proof backend; the application operation deadline bounds total work']}
    return audit_result(session,out)
