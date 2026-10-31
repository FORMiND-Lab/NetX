from __future__ import annotations
import random
from netx.api.session import Session, OpError
from netx.api.ops import run_op
from netx.expr.ast import to_string, variables
from netx.api.exprparse import parse_expr
from netx.circuit.netlist import Word


def restore(path, seed, state):
    s = Session(str(path), seed)
    s.fold_path = None  # persistent state is owned by the application transaction
    if not state:
        return s
    for name, bits in state.get('words', {}).items():
        s.words[name] = Word(name, bits, False)
    entries = state.get('entries', {})
    for spec in entries.values():
        if 'bound_context' in spec:
            context=spec['bound_context']
            if (not isinstance(context,list) or not context or any(not isinstance(n,str) for n in context)
                    or len(set(context))!=len(context) or spec.get('context')):
                raise OpError('invalid persisted bound proof context')
    order = state.get('entry_order')
    if order is not None:
        if not isinstance(order,list) or any(not isinstance(n,str) for n in order) or len(order)!=len(entries) or set(order)!=set(entries):
            raise OpError('invalid persisted word entry order')
    else:
        # Older snapshots used only a JSON object; canonical serialization
        # sorted its keys and lost the replacement sequence. Recover a
        # deterministic dependency order, never lexical forward references.
        widths=s.widths | {n:w.width for n,w in s.words.items()}
        pending=dict(entries);order=[]
        while pending:
            ready=[]
            for n,spec in pending.items():
                deps=(variables(parse_expr(spec['expr'],widths)) & entries.keys()) if 'expr' in spec else set()
                deps |= set(spec.get('context',[])) | set(spec.get('bound_context',[]))
                if deps <= set(order):ready.append(n)
            if not ready:raise OpError('cyclic or unresolved persisted word dependencies')
            order.extend(ready)
            for n in ready:del pending[n]
    seen=set();widths=s.widths | {n:w.width for n,w in s.words.items()}
    for n in order:
        spec=entries[n]
        deps=(variables(parse_expr(spec['expr'],widths)) & entries.keys()) if 'expr' in spec else set()
        deps |= set(spec.get('context',[])) | set(spec.get('bound_context',[]))
        if not deps<=seen:raise OpError('persisted word entry order has forward dependencies')
        seen.add(n)
    s.entries = {n:entries[n] for n in order}
    s.proof_links = state.get('proof_links', {})
    if state.get('focus'):
        s.focus(**state['focus'])
    s.bank = state.get('bank', s.bank)
    s.stats = state.get('stats', s.stats)
    widths = s.widths | {w.name: w.width for w in s.nl.out_words} | {n: w.width for n,w in s.words.items()}
    s.solved = {n: {**d, 'expr': parse_expr(d['expr'], widths)} for n,d in state.get('solved', {}).items()}
    def tuples(v):
        return tuple(tuples(x) for x in v) if isinstance(v, list) else v
    if 'random' in state:
        s.rng.setstate(tuples(state['random']))
    return s


def snapshot(s):
    return {'proof_links': getattr(s,'proof_links',{}), 'words': {n: w.bits for n,w in s.words.items()}, 'entries': s.entries, 'entry_order': list(s.entries),
            'focus': s.focus_spec, 'bank': s.bank, 'stats': s.stats,
            'random': s.rng.getstate(),
            'solved': {n: {**d, 'expr': to_string(d['expr'])} for n,d in s.solved.items()}}


def invoke(s, operation, arguments, check_proofs=None):
    if operation == 'commit':
        # The framework accepts only proofs, never the legacy contest timeout policy.
        args = dict(arguments)
        args.pop('status', None)
        # Only the host supplies these references after checking immutable
        # ledger hashes, target/provider identity and a successful check.
        # Recompute the full semantic key in this freshly restored view.
        key=s._proof_key(args['po'],s._parse(args['expr']),set(args.get('signed') or []) & set(s.widths))
        prior=next((p for p in (check_proofs or []) if p['proof_key']==key),None)
        if prior:
            s._verdicts[key]='verified'
            result=s.commit(**args,status='verified')
            result['proof_reuse']={'evidence_id':prior['evidence_id'],'proof_key':key,
                                   'method':prior.get('method'),'scope':'identical function/view/assumptions/bindings'}
            return result
        check = s.check(args['po'], args['expr'], args.get('signed'), args.get('abc_timeout', 30.0))
        if check['status'] != 'equiv':
            return dict(check, ok=False, reason='only proved expressions can be committed')
        return s.commit(**args, status='verified')
    if operation == 'egraph' and not arguments.get('exprs'):
        raise OpError('use egraph(exprs=...) for candidate optimization, then check and commit each result')
    if operation == 'state_map' and arguments.get('path'):
        raise OpError('path writes are not exposed; state mapping remains a checker input')
    if operation == 'rewrite':
        out = run_op(s, operation, arguments)
        # JSON snapshots deliberately do not serialize mutable polynomial objects.
        # extract recomputes its exact local polynomial on demand.
        return out
    if operation == 'extract' and (arguments['po'], arguments['k']) not in s.polys:
        s.rewrite(arguments['po'], arguments['k'])
    result=run_op(s, operation, arguments)
    if operation=='check' and result.get('status')=='equiv':
        result['proof_key']=s._proof_key(arguments['po'],s._parse(arguments['expr']),
                                       set(arguments.get('signed') or []) & set(s.widths))
    return result
