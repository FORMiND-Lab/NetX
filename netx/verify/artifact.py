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
import time
from netx.circuit.aiger import parse_aiger
from netx.expr import ast
from netx.verify.cec import _to_aig, check_expr


def _rename(value, names):
    vals = []
    stack = [(value, False)]
    while stack:
        cur, done = stack.pop()
        if not done:
            if isinstance(cur, ast.Var):
                vals.append(ast.Var(names[cur.name]))
            elif isinstance(cur, ast.Expr):
                stack.append((cur, True))
                fields = [getattr(cur, k) for k in cur.__dataclass_fields__]
                for fv in reversed(fields):
                    stack.append((fv, False))
            elif isinstance(cur, (tuple, list)):
                stack.append((cur, True))
                for x in reversed(cur):
                    stack.append((x, False))
            else:
                vals.append(cur)
        else:
            if isinstance(cur, ast.Expr):
                keys = list(cur.__dataclass_fields__)
                n = len(keys)
                svals = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                vals.append(type(cur)(**dict(zip(keys, svals))))
            elif isinstance(cur, tuple):
                n = len(cur)
                svals = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                vals.append(tuple(svals))
            elif isinstance(cur, list):
                n = len(cur)
                svals = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                vals.append(list(svals))
    return vals[0]


def verify_closed_source_pair(original, original_top, candidate, expected_ports, timeout):
    """Direct complete named combinational CEC on the exact two source texts."""
    from .cec import _abc_cec
    from .rtl_text import lower_text

    deadline = time.monotonic() + timeout
    proof = {'status': 'unknown', 'method': 'direct closed-source whole-output CEC',
             'artifact_sha256': hashlib.sha256(candidate.encode()).hexdigest()}
    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('complete source CEC deadline')
        return left

    with tempfile.TemporaryDirectory(prefix='netx-source-pair-') as directory:
        left = Path(directory) / 'original.aig'
        right = Path(directory) / 'candidate.aig'
        try:
            a = lower_text(original, left, remaining(), original_top, max_source_bytes=128 * 1024 * 1024)
            b = lower_text(candidate, right, remaining())
            for graph in (a, b):
                interface = sorted((word.name, word.width, word.is_input)
                                   for word in graph.in_words + graph.out_words)
                if interface != expected_ports:
                    return dict(proof, reason='named port interface differs from the original scope')
            status, detail = _abc_cec(str(left), str(right), remaining())
            remaining()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return dict(proof, reason=f'{type(exc).__name__}: {exc}'[:1200])
        proof['detail'] = detail[-2000:]
        if status == 'equiv':
            proof.update(status='proved', outputs=[
                {'po': word.name, 'width': word.width, 'status': 'proved'} for word in a.out_words])
    return proof

def verify_polynomial_export(original, text, outputs, signed_inputs, timeout):
    """Prove the exact emitted words with an independent typed RTL frontend."""
    from .polynomial_rtl import actual_outputs, specification
    from .rtl_text import validate_text

    if timeout <= 0 or set(outputs) != {word.name for word in original.out_words}:
        return None
    deadline = time.monotonic() + timeout
    widths = {word.name: word.width for word in original.in_words}
    cap = 20_000
    try:
        validate_text(text)
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        actual, _ = actual_outputs(text, original.in_words, original.out_words, left, cap=cap)
        checks = []
        for word in original.out_words:
            expr, width, _signed = outputs[word.name]
            if width != word.width or actual[word.name] != specification(expr, widths, width, signed_inputs, cap):
                return None
            checks.append({'po': word.name, 'width': width, 'status': 'proved',
                           'expression': ast.to_string(expr), 'signed_inputs': sorted(signed_inputs)})
        if checks and time.monotonic() < deadline:
            return {'status': 'proved', 'method': 'typed-rtl-polynomial-output-certificates',
                    'artifact_sha256': hashlib.sha256(text.encode()).hexdigest(), 'outputs': checks}
    except (OSError, KeyError, ValueError, RecursionError, subprocess.SubprocessError):
        pass
    return None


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


def verify_hybrid_public(original, text, expressions, legal=None, timeout=30.0, *,
                         strict_source=False, reference_rtl=None, canonical_original=None):
    """Prove every actual public output, with optional expression witnesses.

    A witness is checked against BOTH the original gates and the emitted AIG.
    Closed RTL pairs can also match via exact typed arithmetic. The remaining
    outputs use direct gate miters. The reference RTL must be the exact source
    text of the supplied original graph.
    """
    from netx.verify.cec import CecResult, miter_texts, netlist_to_verilog
    from .shifted import _unwrapped, prove_canonical_shift

    use_canonical_shift = (strict_source and canonical_original is not None
                           and len(original.out_words) == 1
                           and 1024 < len(canonical_original.gates) <= 16384
                           and len(canonical_original.gates) < len(original.gates))
    proof={'method':'public-hybrid-output-certificates',
           'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'outputs':[]}
    deadline = time.monotonic() + timeout
    verdict=lambda status:{'equiv':'proved','cex':'refuted','presumed':'unknown'}.get(status,status)
    with tempfile.TemporaryDirectory(prefix='netx-hybrid-artifact-') as tmp:
        source,aig=Path(tmp)/'candidate.v',Path(tmp)/'candidate.aig';source.write_text(text)
        try:
            if strict_source:
                from .rtl_text import lower_text
                candidate=lower_text(text,aig,timeout)
            else:
                _to_aig(str(source),str(aig),'top',max(timeout,1.0));candidate=parse_aiger(str(aig))
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            return {'status':'unknown','reason':f'artifact synthesis: {exc}',**proof}
        for actual,expected in ((candidate.in_words,original.in_words),(candidate.out_words,original.out_words)):
            if len(actual)!=len(expected) or {(w.name,w.width) for w in actual}!={(w.name,w.width) for w in expected}:
                return {'status':'refuted','reason':'emitted artifact interface mismatch',**proof}
        ports={w.name:w for w in candidate.out_words}
        widths={w.name:w.width for w in original.in_words}
        polynomial_model = None
        tried_polynomial_model = False
        matched = {}
        if strict_source and reference_rtl is not None:
            from .polynomial_pair import matching_outputs
            matched = matching_outputs(reference_rtl, text, original.in_words, original.out_words,
                                       min(timeout / 4, 5.0))

        def emitted_witness_certificate(word, expr):
            nonlocal polynomial_model, tried_polynomial_model
            from . import polynomial_rtl
            from .range_casts import strip_proven_casts

            # The strict source frontend above validated this exact text. Both
            # polynomials are over independent named public input bits.
            cap = 20_000
            try:
                expr, _ = strip_proven_casts(expr, widths)
                if not tried_polynomial_model:
                    tried_polynomial_model = True
                    module = polynomial_rtl._checked_polynomial_module(
                        text, original.in_words, original.out_words, min(timeout, 5.0))
                    polynomial_model = polynomial_rtl.PolynomialRTL(module, widths, cap), module['ports']
                if polynomial_model is None:
                    return None
                normal, output_ports = polynomial_model
                bits = output_ports[word.name]['bits']
                shifted = _unwrapped(expr, word.width)
                if isinstance(shifted, ast.Shr):
                    actual = normal.word_before_shift(bits, shifted.k)
                    if actual is not None:
                        expected = polynomial_rtl.specification(
                            shifted.a, widths, word.width + shifted.k, set(), cap=cap)
                        if actual == expected:
                            return 'typed-rtl-shifted-polynomial'
                expected = polynomial_rtl.specification(expr, widths, word.width, set(), cap=cap)
                if normal.wire(bits, word.width) == expected:
                    return 'typed-rtl-polynomial'
            except (KeyError, OSError, ValueError, RecursionError, subprocess.SubprocessError):
                return None
            return None

        for w in original.out_words:
            expr=expressions.get(w.name);row={'po':w.name,'width':w.width}
            if w.name in matched:
                row.update(status='proved', method='typed-rtl-polynomial-computed-bits', **matched[w.name])
                proof['outputs'].append(row)
                continue
            if expr is not None:
                # The witness is only a proposal until both independent checks pass.
                # Cap untrusted witness effort so direct orig-vs-candidate CEC retains budget on fallback.
                rem_w = max(0.5, deadline - time.monotonic())
                witness_budget = max(0.5, min(rem_w * 0.50, timeout * 0.50))
                original_certificate = certificate = None
                if use_canonical_shift and isinstance(_unwrapped(expr, w.width), ast.Shr):
                    certificate = emitted_witness_certificate(w, expr)
                    if certificate == 'typed-rtl-shifted-polynomial':
                        original_certificate = prove_canonical_shift(
                            canonical_original, original, w, expr, min(witness_budget, 25.0), Path(tmp))
                if original_certificate:
                    first = CecResult('equiv', detail='canonical-weighted-shifted-residual-and-raw-source-cec')
                else:
                    first = check_expr(original, w, expr, signed_inputs=set(), legal=legal, abc_timeout=witness_budget)
                if strict_source and first.status == 'equiv':
                    certificate = certificate or emitted_witness_certificate(w, expr)
                if certificate and first.status == 'equiv':
                    second=CecResult('equiv',detail=certificate)
                elif first.status in ('equiv', 'cex'):
                    rem_s = max(0.5, min(deadline - time.monotonic(), witness_budget))
                    second=check_expr(candidate,ports[w.name],expr,signed_inputs=set(),legal=legal,abc_timeout=rem_s)
                else:
                    second=CecResult('presumed',detail='skipped after undecided original witness check')
                checks=[{'side':side,'status':verdict(r.status),'method':r.detail,'counterexample':r.cex}
                        for side,r in (('original',first),('emitted',second))]
                if original_certificate:
                    checks[0]['certificate'] = original_certificate
                states=[r['status'] for r in checks]
                status='proved' if all(s=='proved' for s in states) else 'refuted' if set(states)=={'proved','refuted'} else 'unknown'
                row.update(method='shared-expression-certificate',expression=ast.to_string(expr),checks=checks,status=status)
            if expr is None or row['status']=='unknown':
                # Two failed witness checks do not refute equivalence: both
                # circuits may simply differ from the same incorrect proposal.
                rem_m = deadline - time.monotonic()
                if rem_m > 0.5:
                    status,detail=miter_texts(netlist_to_verilog(original,[w],'top'),
                                              netlist_to_verilog(candidate,[ports[w.name]],'top'),
                                              original.in_words,w,legal or {},rem_m,None)
                    row.update(status=verdict(status),method='direct-output-miter' if expr is None else 'witness-fallback-output-miter',detail=detail[-2000:])
                else:
                    row.update(status='unknown',method='direct-output-miter' if expr is None else 'witness-fallback-output-miter',detail='deadline reached before direct fallback miter')
            proof['outputs'].append(row)
    states=[r['status'] for r in proof['outputs']]
    status='proved' if states and all(s=='proved' for s in states) else 'refuted' if 'refuted' in states else 'unknown'
    return {'status':status,**proof}
