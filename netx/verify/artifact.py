"""Independent validation of emitted RTL against proved output expressions.

The caller separately proves every original output against an expression.
Checking every emitted output against that SAME expression establishes complete
combinational equivalence by transitivity. This avoids re-solving a hard
original-versus-emitted multiplier miter, without accepting an unknown result.
"""
from __future__ import annotations
import hashlib
from pathlib import Path
import subprocess
import tempfile
from netx.circuit.aiger import parse_aiger
from netx.expr import ast
from netx.verify.cec import _to_aig, check_expr


def _rename(value, names):
    if isinstance(value, ast.Var):
        return ast.Var(names[value.name])
    if isinstance(value, ast.Expr):
        return type(value)(**{key:_rename(getattr(value,key),names) for key in value.__dataclass_fields__})
    if isinstance(value, tuple):return tuple(_rename(x,names) for x in value)
    if isinstance(value, list):return [_rename(x,names) for x in value]
    return value


def verify_export(original, text, outputs, signed_inputs, legal=None, timeout=30.0):
    """Prove emitted `top` has exactly the specified interface and output values.

    outputs maps ORIGINAL output names to (expanded expression, width, signed).
    Result proves only this artifact/expression relation, not the original graph.
    """
    proof={'method':'emitted-aig-output-certificates',
           'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'outputs':[]}
    names={w.name:ast.verilog_name(w.name) for w in original.in_words}
    expected_in={(names[w.name],w.width) for w in original.in_words}
    expected_out={(ast.verilog_name(w.name),w.width) for w in original.out_words}
    if set(outputs)!={w.name for w in original.out_words}:
        return {'status':'error','reason':'incomplete output specification',**proof}
    with tempfile.TemporaryDirectory(prefix='netx-artifact-') as tmp:
        source,aig=Path(tmp)/'candidate.v',Path(tmp)/'candidate.aig'
        source.write_text(text)
        try:
            _to_aig(str(source),str(aig),'top',max(timeout,1.0))
            candidate=parse_aiger(str(aig))
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            return {'status':'unknown','reason':f'artifact synthesis: {exc}',**proof}
        for words,expected in ((candidate.in_words,expected_in),(candidate.out_words,expected_out)):
            if {(w.name,w.width) for w in words}!=expected or len(words)!=len(expected):
                return {'status':'refuted','reason':'emitted artifact interface mismatch',**proof}
        marked={names[n] for n in signed_inputs}
        constraints={names[n]:v for n,v in (legal or {}).items()}
        by_name={w.name:w for w in candidate.out_words}
        for w in original.out_words:
            expr,width,is_signed=outputs[w.name]
            if width!=w.width:
                return {'status':'error','reason':'output width disagrees with specification',**proof}
            result=check_expr(candidate,by_name[ast.verilog_name(w.name)],_rename(expr,names),
                              signed_out=is_signed,signed_inputs=marked,legal=constraints,abc_timeout=timeout)
            status={'equiv':'proved','cex':'refuted','presumed':'unknown'}.get(result.status,result.status)
            proof['outputs'].append({'po':w.name,'status':status,'method':result.detail,
                                     'expression':ast.to_string(expr),'signed_inputs':sorted(signed_inputs),
                                     'width':width,'counterexample':result.cex})
    states=[r['status'] for r in proof['outputs']]
    status='refuted' if 'refuted' in states else 'proved' if states and all(s=='proved' for s in states) else 'unknown'
    return {'status':status,**proof}
