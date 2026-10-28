from __future__ import annotations
import random
from netx.api.session import Session, OpError
from netx.api.ops import run_op
from netx.expr.ast import to_string
from netx.api.exprparse import parse_expr
from netx.circuit.netlist import Word


def restore(path, seed, state):
    s = Session(str(path), seed)
    s.fold_path = None  # persistent state is owned by the application transaction
    if not state:
        return s
    for name, bits in state.get('words', {}).items():
        s.words[name] = Word(name, bits, False)
    s.entries = state.get('entries', {})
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
    return {'proof_links': getattr(s,'proof_links',{}), 'words': {n: w.bits for n,w in s.words.items()}, 'entries': s.entries,
            'focus': s.focus_spec, 'bank': s.bank, 'stats': s.stats,
            'random': s.rng.getstate(),
            'solved': {n: {**d, 'expr': to_string(d['expr'])} for n,d in s.solved.items()}}


def invoke(s, operation, arguments):
    if operation == 'commit':
        # The framework accepts only proofs, never the legacy contest timeout policy.
        args = dict(arguments)
        args.pop('status', None)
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
    return run_op(s, operation, arguments)
