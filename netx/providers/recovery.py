import hashlib
import json
from pathlib import Path
import subprocess
import time

from netx.providers.rtl_cost import audit_result
from netx.expr.ast import cost, to_string, expr_to_verilog, variables
from netx.flow.wolfex import _substitute_po_vars
from netx.verify.cec import check_expr


def _portable_witnesses(session, expressions, signed, artifact_sha):
    """Offer PI-only expressions for a fresh check of the exported bytes."""
    from netx.expr.parse import parse_expr
    from netx.expr import ast

    if not artifact_sha or session.focus_spec or session.states:
        return None
    widths = {word.name:word.width for word in session.base.in_words}
    signed_inputs = {name:ast.Mod2k(ast.Var(name),width,True)
                     for name,width in widths.items() if name in signed and width>1}
    hints = {}
    for name, expr in expressions.items():
        if len(hints)==256:
            break
        try:
            if ast.variables(expr)-widths.keys():
                continue
            spelling = ast.to_string(ast.substitute(expr,signed_inputs))
            if 0<len(spelling)<=65536 and not (ast.variables(parse_expr(spelling,widths))-widths.keys()):
                hints[name] = spelling
        except (ValueError, TypeError, RecursionError):
            continue
    result = {'artifact_sha256':artifact_sha, 'outputs':hints}
    if hints and len(json.dumps(result,ensure_ascii=False).encode())<=1_000_000:
        return result
    return None


def propose_shifted_hierarchy(session, *, deadline_monotonic):
    from netx.regress.shifted_hierarchy import propose
    from netx.verify.component_chunks import plan_reuse

    if session.focus_spec or session.states or Path(session.path).suffix != '.v':
        return {'status':'unsupported','reason':'requires the original combinational Verilog target'}
    proposal = propose(session.base, deadline_monotonic)
    if proposal is None:
        return {'status':'unknown','reason':'bounded shifted hierarchy search found no complete candidate'}
    artifact, decomposition, schedule = proposal
    artifact_sha = hashlib.sha256(artifact.encode()).hexdigest()
    original_sha = hashlib.sha256(Path(session.path).read_bytes()).hexdigest()
    reuse_deadline = min(deadline_monotonic - .35, time.monotonic() + 5.)

    def reuse_remaining():
        left = reuse_deadline - time.monotonic()
        if left < .01:
            raise TimeoutError('component grouping budget')
        return left

    reused = {}
    if reuse_deadline > time.monotonic() + .5:
        try:
            reused = plan_reuse(session, artifact, decomposition, schedule, reuse_remaining)
        except (ValueError, TypeError, KeyError, RecursionError, OSError, subprocess.SubprocessError):
            pass
    schedule = [spec for spec in schedule if spec['word'] not in reused]
    return audit_result(session, {
        'status':'candidate','artifact_status':'unverified','candidate_verilog':artifact,
        'candidate_sha256':artifact_sha,'original_source_sha256':original_sha,
        'decomposition':decomposition,
        'partition_plan':{'artifact_sha256':artifact_sha,'components':schedule},
        'shared_component_proof_candidates':reused,
        'method':'shifted multiply-add hierarchy',
    })


def _direct_recovery(session, engine, timeout, deadline_monotonic, shifted_proof_timeout):
    source = Path(session.path)
    if source.suffix != '.v' or session.focus_spec or session.states:
        return None
    from netx.expr.share import shared_cost
    from netx.regress.threshold import affine_threshold_hypotheses
    from netx.regress.comparison import (
        controlled_comparison_hypotheses, factor_signed_comparison_muxes, wide_comparison_hypotheses,
    )
    from netx.providers.rtl_artifact import check_artifact
    from netx.verify.artifact import verify_closed_source_pair
    from netx.verify.rtl_text import _primitive_keywords

    view = session.nl
    widths = {word.name: word.width for word in view.out_words}

    def proved(forms, label, method, source_sha, candidate, proof):
        rows = [dict(po=name, status='proved', method=label, cost=cost(expr),
                     expr=to_string(expr), proof=proof['method']) for name, expr in forms.items()]
        result = {
            'status': 'proved', 'outputs': rows, 'proved_outputs': len(rows), 'outputs_total': len(rows),
            'artifact_status': 'proved', 'artifact_proof': proof, 'candidate_verilog': candidate,
            'original_source_sha256': source_sha, 'recovery_method': method,
            'scope': 'combinational-all-original-outputs', 'legal_domain': dict(session.legal),
            'candidate_cost': shared_cost(forms), 'cost_metric': 'NetX expression shared cost (not official RTL cost)',
            'stats': dict(engine.stats),
        }
        hints = _portable_witnesses(session, forms, set(), proof.get('artifact_sha256'))
        if hints is not None:
            result['verification_hints'] = hints
        return result

    def emit(forms, fixed_width_literals):
        outputs = {name: (expr, widths[name], False) for name, expr in forms.items()}
        return expr_to_verilog('top', view.in_words, outputs,
                               fixed_width_negative_literals=fixed_width_literals,
                               port_order=session.base.port_order)

    def prove(forms, label, method, budget, *, fixed_width_literals=False, incumbent=None):
        candidate = emit(forms, fixed_width_literals)
        if incumbent is not None:
            try:
                from netx.providers.rtl_cost import source_cost
                before = source_cost(emit(incumbent, fixed_width_literals), top='top')['cost']
                after = source_cost(candidate, top='top')['cost']
            except (ImportError, ValueError, RuntimeError, KeyError):
                return None
            if after >= before:
                return None
        raw = source.read_bytes()
        text, normalizations = _primitive_keywords(raw.decode())
        interface = sorted((word.name, word.width, word.is_input) for word in view.in_words + view.out_words)
        if deadline_monotonic is not None:
            budget = min(budget, deadline_monotonic - time.monotonic())
        if min(timeout, budget) <= 0:
            return None
        proof = verify_closed_source_pair(text, session.base.name, candidate, interface, min(timeout, budget))
        if proof['status'] != 'proved' or raw != source.read_bytes():
            return None
        source_sha = hashlib.sha256(raw).hexdigest()
        proof.update(original_source_sha256=source_sha, primitive_keyword_normalizations=normalizations)
        return dict(proved(forms, label, method, source_sha, candidate, proof),
                    equivalence_argument='All named outputs of the actual artifact proved directly against the original source for all inputs.')

    threshold = affine_threshold_hypotheses(view)
    if threshold is not None:
        checked = prove(threshold, 'NetX affine thresholds', 'affine-thresholds', 5., fixed_width_literals=True)
        if checked is not None:
            return checked
    from netx.regress.weighted_accumulator import propose as propose_weighted_accumulator

    accumulator_deadline = time.monotonic() + 4.
    if deadline_monotonic is not None:
        accumulator_deadline = min(accumulator_deadline, deadline_monotonic)
    accumulator = propose_weighted_accumulator(view, accumulator_deadline)
    if accumulator is not None:
        forms, artifact, decomposition = accumulator
        checked = check_artifact(session, artifact, decomposition=decomposition,
                                 abc_timeout=min(timeout, 60.), arithmetic_timeout=0.,
                                 deadline_monotonic=deadline_monotonic)
        proof = checked.get('artifact_proof', {})
        if checked['status'] == 'proved' and proof.get('method') == 'external-decomposition-compositional-certificate':
            return dict(proved(forms, 'NetX weighted accumulator', 'weighted-accumulator',
                               checked['original_source_sha256'], artifact, proof),
                        equivalence_argument='The original word cuts, actual weighted component bodies, and all output and input connections prove.')

    if engine.modular_hypotheses is not None:
        _, shared = engine.modular_hypotheses
        checked = prove(shared, 'NetX modular quadratic', 'modular-quadratic', 30.)
        if checked is not None:
            return checked
    wide = wide_comparison_hypotheses(view)
    if wide is not None:
        checked = prove(wide, 'NetX wide comparisons', 'wide-comparisons', 5., fixed_width_literals=True)
        if checked is not None:
            return checked

    controlled = controlled_comparison_hypotheses(view)
    if controlled is not None:
        factored = factor_signed_comparison_muxes(controlled)
        if factored != controlled:
            checked = prove(factored, 'NetX shared signed comparison operands', 'factored-signed-comparisons',
                            7.5, fixed_width_literals=True, incumbent=controlled)
            if checked is not None:
                return checked
        checked = prove(controlled, 'NetX controlled comparisons', 'controlled-comparisons', 15.,
                        fixed_width_literals=True)
        if checked is not None:
            return checked

    from netx.regress.priority_affine import propose as propose_priority_affine

    priority_deadline = time.monotonic() + 8.
    if deadline_monotonic is not None:
        priority_deadline = min(priority_deadline, deadline_monotonic)
    for forms in propose_priority_affine(view, priority_deadline):
        checked = prove(forms, 'NetX priority affine arithmetic', 'priority-affine', 10.,
                        fixed_width_literals=True)
        if checked is not None:
            return checked

    from netx.regress.squared_comparison import propose as propose_squared_comparisons

    squared = propose_squared_comparisons(view)
    if squared is not None and timeout > 0:
        forms, artifact, decomposition = squared
        checked = check_artifact(session, artifact, decomposition=decomposition,
                                 abc_timeout=min(timeout, 45.), arithmetic_timeout=0.,
                                 deadline_monotonic=deadline_monotonic)
        proof = checked.get('artifact_proof', {})
        if checked['status'] == 'proved' and proof.get('method') == 'external-decomposition-compositional-certificate':
            return dict(proved(forms, 'NetX sum-of-squares comparisons', 'squared-comparisons',
                               checked['original_source_sha256'], artifact, proof),
                        equivalence_argument='The original cut replays, actual component bodies, and universal residual wiring all prove.')

    from netx.regress.shifted import full_input_shifted_hypothesis

    shifted = full_input_shifted_hypothesis(view)
    if shifted is None:
        return None

    output = view.out_words[0]
    candidate = expr_to_verilog('top', view.in_words, {output.name: (shifted, output.width, False)},
                               port_order=session.base.port_order)
    checked = check_artifact(session, candidate, witnesses={output.name: to_string(shifted)},
                             abc_timeout=shifted_proof_timeout, arithmetic_timeout=0.,
                             deadline_monotonic=deadline_monotonic)
    if checked['status'] != 'proved':
        return None
    return dict(proved({output.name: shifted}, 'NetX shifted polynomial', 'shifted-polynomial',
                       checked['original_source_sha256'], candidate, checked['artifact_proof']),
                equivalence_argument='The original and actual emitted output each prove against the same shifted-polynomial witness.')


def _compact_mux_artifact(session, text, outputs, signed, timeout, deadline):
    from netx.expr.share import factor_mux_products, share_mux_addends
    from netx.verify.artifact import verify_export

    if deadline is not None:
        timeout = min(timeout, (deadline - time.monotonic()) / (4 * (len(outputs) + 1)))
    if timeout < 1.:
        return None
    forms = {name: expr for name, (expr, _, _) in outputs.items()}
    compact = share_mux_addends(forms)
    widths = {word.name: word.width for word in session.nl.in_words}
    products = {name: factor_mux_products(expr, widths, signed) for name, expr in compact.items()}
    emission = 'verified shared mux addends' if products == compact else 'verified mux product factors'
    compact = products
    if compact == forms:
        return None
    specs = {name: (expr, *outputs[name][1:]) for name, expr in compact.items()}
    candidate = expr_to_verilog('top', session.nl.in_words, specs, signed,
                               port_order=session.base.port_order)
    try:
        from netx.providers.rtl_cost import source_cost

        if source_cost(candidate, top='top')['cost'] >= source_cost(text, top='top')['cost']:
            return None
    except (ImportError, OSError, UnicodeError, ValueError, TypeError, RuntimeError):
        return None
    proof = verify_export(session.nl, candidate, outputs, signed, legal=session.legal, timeout=timeout)
    if proof['status'] == 'proved':
        return candidate, dict(proof, emission=emission)
    return None


def _try_weighted_datapath(session, engine, timeout, deadline):
    """Schedule exact arithmetic first for a mixed-width quadratic datapath."""
    import random

    from netx.expr import ast
    from netx.regress.interp import modular_quadratic

    view = session.base
    if (session.nl is not view or session.focus_spec or session.states
            or session.fold_path is not None or Path(session.path).suffix != '.v'):
        return None
    if not 1024 < len(view.gates) <= 16384:
        return None
    inputs = [word.width for word in view.in_words]
    outputs = [word.width for word in view.out_words]
    if not (2 <= len(inputs) <= 8 and min(inputs) > 4 and max(inputs) <= 64
            and 2 <= len(outputs) <= 8 and max(outputs) <= 256
            and min(outputs) > 1 and max(outputs) >= 2 * max(inputs)
            and min(outputs) <= max(inputs) + 1):
        return None

    if deadline is not None and deadline - time.monotonic() <= .5:
        return None
    # Only the scheduling probe is sampled. The existing weighted provider
    # rediscovers the functions and binds the actual RTL to the raw source.
    rng = random.Random(0)
    zeros = dict.fromkeys(engine.widths, 0)
    nonlinear = False
    for output in view.out_words:
        names = [word.name for word in engine._support_words(output)]
        expression = modular_quadratic(
            lambda rows: engine._sim_po(output, [zeros | row for row in rows]),
            names, engine.widths, 1 << output.width, rng)
        if expression is None:
            return None
        pending = [expression]
        while pending and not nonlinear:
            term = pending.pop()
            if isinstance(term, ast.Mul) and isinstance(term.a, ast.Var) and isinstance(term.b, ast.Var):
                nonlinear = True
            pending.extend(ast.children(term))
    if not nonlinear:
        return None

    seconds = min(timeout, 15.)
    if deadline is not None:
        seconds = min(seconds, deadline - time.monotonic() - .25)
    if seconds <= .5:
        return None
    from netx.providers.arithmetic import recover_arithmetic

    result = recover_arithmetic(session, polynomial_backend='weighted', budget_s=seconds,
                                deadline_monotonic=deadline)
    proof = result.get('artifact_proof', {})
    artifact = result.get('candidate_verilog')
    if (result['status'] != 'proved' or proof.get('status') != 'proved'
            or result.get('proved_outputs') != len(outputs)
            or result.get('quality_accepted') is not True or not isinstance(artifact, str)
            or proof.get('artifact_sha256') != hashlib.sha256(artifact.encode()).hexdigest()):
        return None
    rows = [dict(po=row['po'], status=row['status'], method='NetX weighted datapath',
                 expr=row.get('expression'), proof=row['method'])
            for row in proof['outputs']]
    return dict(result, outputs=rows, stats=dict(engine.stats),
                recovery_method='weighted-datapath')


def recover(session, flow='netx', abc_timeout=10.0, egraph=False, *,
            shifted_proof_timeout=None, deadline_monotonic=None):
    if flow == 'netx':
        from netx.flow.netxflow import NetxFlow
        engine = NetxFlow(session.nl, seed=session.seed, abc_timeout=abc_timeout,
                          use_egraph=egraph, deadline_monotonic=deadline_monotonic)
        if not egraph:
            direct = _direct_recovery(session, engine, abc_timeout, deadline_monotonic,
                                      abc_timeout if shifted_proof_timeout is None else shifted_proof_timeout)
            if direct is not None:
                return audit_result(session, direct)
            weighted = _try_weighted_datapath(session, engine, abc_timeout, deadline_monotonic)
            if weighted is not None:
                return weighted
    else:
        from netx.flow.wolfex import WolfexFlow
        engine = WolfexFlow(session.nl, seed=session.seed, abc_timeout=abc_timeout, use_egraph=egraph)
    res = engine.run()
    rows = []
    solved = {p.po:p.expr for p in res.pos if p.expr is not None}
    incomplete_many_pos = len(solved) < len(session.nl.out_words) and len(session.nl.out_words) > 32
    outputs = {}
    # Flow views also include signed, recovered PO words used for sharing.
    # After PO expansion only primary-input signedness belongs to the checker
    # and RTL emitter; output labels are not candidate input ports.
    signed = set(getattr(engine, 'signed_words', set())) & {w.name for w in session.nl.in_words}
    for p in res.pos:
        row = {'po':p.po,'status':p.status,'method':p.method,'cost':p.cost,
               'expr':to_string(p.expr) if p.expr is not None else None}
        if p.expr is not None:
            if incomplete_many_pos:
                row.update(status='unknown', reason='incomplete recovery')
                rows.append(row)
                continue
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic - 0.05:
                row.update(status='unknown', reason='deadline')
                rows.append(row)
                continue
            w = next(w for w in session.nl.out_words if w.name==p.po)
            expanded = _substitute_po_vars(p.expr, solved)
            unresolved=variables(expanded)-{v.name for v in session.nl.in_words}
            if unresolved:
                row.update(status='unknown',reason='unresolved output dependencies',dependencies=sorted(unresolved))
                rows.append(row)
                continue
            # Recheck expanded semantics; a presumed operand cannot promote a dependent PO.
            check_budget = abc_timeout
            if deadline_monotonic is not None:
                check_budget = max(0.05, min(abc_timeout, deadline_monotonic - time.monotonic()))
            proof = check_expr(session.nl,w,expanded,signed_out=p.signed,signed_inputs=signed,abc_timeout=check_budget,legal=session.legal)
            row['status'] = {'equiv':'proved','cex':'refuted','presumed':'unknown'}.get(proof.status,proof.status)
            row['proof'] = proof.detail
            if proof.cex is not None: row['cex'] = proof.cex
            outputs[p.po] = (expanded,w.width,p.signed)
        rows.append(row)
    all_proved = len(rows)==len(session.nl.out_words) and all(r['status']=='proved' for r in rows)
    out = {'status':'proved' if all_proved else 'unknown','outputs':rows,
           'proved_outputs':sum(r['status']=='proved' for r in rows),'outputs_total':len(session.nl.out_words),
           'candidate_cost':res.total_cost,'cost_metric':'NetX expression shared cost (not independently scored official RTL cost)',
           'stats':res.stats}
    if rows and all(row['method']=='NetX modular quadratic' for row in rows):
        out['recovery_method']='modular-quadratic'
    if len(outputs)==len(session.nl.out_words):
        text = expr_to_verilog('top', session.nl.in_words, outputs, signed,
                               port_order=session.base.port_order)
        out['candidate_verilog'] = text
        out['artifact_status'] = 'unverified'
        if all_proved:
            from netx.verify.artifact import verify_export, verify_polynomial_export
            compact = None
            if flow == 'netx':
                compact = _compact_mux_artifact(session, text, outputs, signed,
                                                min(5., abc_timeout), deadline_monotonic)
                if compact is None:
                    narrowed = expr_to_verilog('top', session.nl.in_words, outputs, signed,
                                               narrow_unsigned_squares=True,
                                               port_order=session.base.port_order)
                    if narrowed != text:
                        budget = min(5., abc_timeout)
                        if deadline_monotonic is not None:
                            budget = min(budget, deadline_monotonic - time.monotonic())
                        checked = verify_polynomial_export(session.nl, narrowed, outputs, signed, budget)
                        if checked is not None:
                            compact = narrowed, checked
            if compact is None:
                artifact = verify_export(session.nl, text, outputs, signed,
                                         legal=session.legal, timeout=abc_timeout)
            else:
                out['candidate_verilog'], artifact = compact
            out['artifact_status'] = artifact['status']
            out['artifact_proof'] = artifact
            out['equivalence_argument'] = 'Every original and emitted output is proved equal to the same expanded expression, with identical input interpretation and legal domain.'
            out['status'] = artifact['status']
            if artifact['status']=='proved':
                hints = _portable_witnesses(session, {name:data[0] for name,data in outputs.items()},
                                            signed, artifact.get('artifact_sha256'))
                if hints is not None:
                    out['verification_hints'] = hints
    if out.get('status') != 'proved' and not session.focus_spec and not session.states:
        if len(session.base.out_words) >= 8 and len(session.base.pos) >= 16:
            rem_prof = 1.5 if deadline_monotonic is None else min(1.5, max(0.0, deadline_monotonic - time.monotonic() - 0.1))
            if rem_prof >= 0.2:
                try:
                    from netx.verify.control_profile import summarize_control_structure

                    profile = summarize_control_structure(session.base, max_seconds=rem_prof)
                    if profile is not None:
                        out['control_profile'] = profile
                except Exception:
                    pass
    return audit_result(session,out)


def finalize(session, abc_timeout=30.0, mode="auto"):
    """Reprove committed expressions and the emitted artifact at the base view.

    Every output keeps its own signed input interpretation, encoded as explicit
    fixed-width casts before combining outputs. No union of signed input sets.
    Bound internal words need hybrid export instead of this PI-expression path.
    """
    from netx.expr import ast
    from netx.verify.artifact import verify_export
    if session.focus_spec or session.states:
        return {'status':'unsupported','reason':'finalize requires the original combinational view; use verify_ir for step/focused work'}
    if mode not in ('auto','expressions','mixed'):raise ValueError('unknown export mode')
    if mode=='mixed':
        from netx.providers.mixed import finalize_public
        return finalize_public(session,abc_timeout)
    original=session.base
    missing=[w.name for w in original.out_words if w.name not in session.solved]
    if missing and mode=='auto' and any('expr' in e for e in session.entries.values()):
        from netx.providers.mixed import finalize_public
        return finalize_public(session,abc_timeout)
    if missing:return {'status':'unknown','reason':'outputs remain unsolved','unresolved_outputs':missing}
    widths={w.name:w.width for w in original.in_words}
    outputs={};rows=[]
    def explicit(value, marked):
        if isinstance(value,ast.Var):return ast.Mod2k(value,widths[value.name],value.name in marked)
        if isinstance(value,ast.Expr):
            return type(value)(**{key:explicit(getattr(value,key),marked) for key in value.__dataclass_fields__})
        if isinstance(value,tuple):return tuple(explicit(x,marked) for x in value)
        return value
    for w in original.out_words:
        saved=session.solved[w.name]
        expanded=session._pi_expr(saved['expr'])
        if ast.variables(expanded)-widths.keys():
            if mode=='auto' and any('expr' in e for e in session.entries.values()):
                from netx.providers.mixed import finalize_public
                return finalize_public(session,abc_timeout)
            return {'status':'unsupported','reason':'internal bound words require hybrid export','output':w.name}
        e=explicit(expanded,set(saved['signed']))
        proof=check_expr(original,w,e,signed_inputs=set(),legal=session.legal,abc_timeout=abc_timeout)
        status={'equiv':'proved','cex':'refuted','presumed':'unknown'}.get(proof.status,proof.status)
        rows.append({'po':w.name,'status':status,'expression':ast.to_string(e),'method':proof.detail,'counterexample':proof.cex})
        outputs[w.name]=(e,w.width,False)
    out={'status':'unknown','outputs':rows,'outputs_total':len(rows),
         'proved_outputs':sum(r['status']=='proved' for r in rows),'scope':'combinational-all-outputs',
         'legal_domain':session.legal}
    if any(r['status']=='refuted' for r in rows):out['status']='refuted'
    if not all(r['status']=='proved' for r in rows):return out
    text=ast.expr_to_verilog('top',original.in_words,outputs,set(),port_order=original.port_order)
    artifact=verify_export(original,text,outputs,set(),legal=session.legal,timeout=abc_timeout)
    out.update(status=artifact['status'],artifact_status=artifact['status'],artifact_proof=artifact,candidate_verilog=text,
               equivalence_argument='Original and actual emitted outputs are independently proved equal to identical expressions with explicit per-output signed casts.')
    return audit_result(session,out)
