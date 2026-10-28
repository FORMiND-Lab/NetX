"""Mixed bit/word overlay: bit nets are canonical; words are ordered views.

An overlay never erases the source graph. Only proved replacements participate
in lowering; grouping asserts bit order, not recovered functionality.
"""
from netx.domain.mixed import WordIdentity
from netx.expr.ast import variables
from netx.api.exprparse import parse_expr


def inspect(session, target_digest, offset=0, limit=100):
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError('invalid mixed IR page')
    words = []
    widths = {w.name: w.width for w in session.base.in_words} | {n:w.width for n,w in session.words.items()}
    for name, spec in session.entries.items():
        w = session.words[name]
        deps = sorted(variables(parse_expr(spec['expr'], widths)) & session.entries.keys()) if 'expr' in spec else []
        obj = {'name': name, 'bits_lsb_first': w.bits, 'width': w.width,
               'kind': 'replacement' if 'expr' in spec else 'group', 'definition': spec,
               'dependencies': deps, 'proof_reference': getattr(session,'proof_links',{}).get(name),
               'proof_context': spec.get('context',[]), 'semantics': 'two-state-bitvector-mod-2^width'}
        identity=WordIdentity(name,tuple(w.bits),spec.get('expr'),tuple(spec.get('signed',[])),tuple(spec.get('group',[])))
        words.append(dict(obj, object_id=identity.object_id(target_digest)))
    covered = session._replaced_nets()
    _, residual = session.base.fanin_cone(session.base.pos, covered)
    return {'schema_version': 1, 'target_digest': target_digest,
            'semantic_scope': 'arbitrary-state-step' if session.states else 'combinational',
            'word_nodes': words, 'bit_gates_total': len(session.base.gates),
            'residual_gates_total': len(residual),
            'residual_gates': [{'op':g.kind,'out':g.out,'inputs':list(g.ins)} for g in residual[offset:offset+limit]],
            'next_offset': offset+limit if offset+limit<len(residual) else None,
            'limitations': ['step-view proofs do not establish reset-based sequential equivalence'] if session.states else []}

from netx.circuit.netlist import Netlist, Word
from netx.expr import ast
from netx.verify.cec import netlist_to_verilog

def compose(session, names=None):
    """The composed design as Verilog `top`: the netlist's gates except the
    drivers of replaced nets, one module per replacement, groups as
    concatenations, all outputs as one word in `base.pos` order. Only the
    replacements in `names` (default: all) are replaced; the others keep
    their gates, and those a replaced module reads are outputs of the rest."""
    base = session.base
    widths = {w.name: w.width for w in session.base.in_words} | {n: w.width for n, w in session.words.items()}
    exprs = {n: parse_expr(e["expr"], widths) for n, e in session.entries.items()
             if "bits" in e and (names is None or n in names)}
    words = [session.words[n] for n in exprs]
    read = set().union(*map(ast.variables, exprs.values()))
    kept = [session.words[n] for n, e in session.entries.items() if "bits" in e and n not in exprs and n in read]
    replaced = {b for w in words for b in w.bits}
    rest = Netlist(name="rest", n_nets=base.n_nets, net_names=dict(base.net_names),
                   gates=[g for g in base.gates if g.out not in replaced], const0=base.const0, const1=base.const1)
    rest.in_words = base.in_words + [Word(w.name, w.bits, True) for w in words]
    rest.out_words = [Word("netx_all", list(base.pos), False)] + [Word(w.name, w.bits, False) for w in kept]
    rest.pis = [b for w in rest.in_words for b in w.bits]
    rest.pos = [b for w in rest.out_words for b in w.bits]
    name = ast.verilog_name
    span = lambda width: f"[{width - 1}:0] " if width > 1 else ""
    modules = [netlist_to_verilog(rest, rest.out_words, "netx_rest")]
    body = [f"  wire {span(w.width)}{name(w.name)};" for w in kept]
    for k, (word, entry) in enumerate(session.entries.items()):
        if "group" in entry:
            body.append(f"  wire {span(len(entry['group']))}{name(word)} = "
                        f"{{{', '.join(name(m) for m in reversed(entry['group']))}}};")
            continue
        if word not in exprs:
            continue
        e = exprs[word]
        inputs = [Word(v, [0] * widths[v], True) for v in sorted(ast.variables(e))]
        modules.append(ast.expr_to_verilog(f"netx_r{k}", inputs, {word: (e, len(entry["bits"]), False)},
                                           set(entry.get("signed", []))))
        links = [f".{name(w.name)}({name(w.name)})" for w in inputs] + [f".{name(word)}({name(word)})"]
        body += [f"  wire {span(len(entry['bits']))}{name(word)};", f"  netx_r{k} r{k}({', '.join(links)});"]
    out = name("netx_all")
    links = [f".{name(w.name)}({name(w.name)})" for w in rest.in_words + rest.out_words[1:]] + [f".{out}({out})"]
    ports = [name(w.name) for w in base.in_words] + [out]
    top = ([f"module top({', '.join(ports)});"] + [f"  input {span(w.width)}{name(w.name)};" for w in base.in_words] +
           [f"  output {span(len(base.pos))}{out};"] + body + [f"  netx_rest rest({', '.join(links)});", "endmodule"])
    return "\n".join(modules + ["\n".join(top)]) + "\n"



def verify(session, abc_timeout=30.0):
    """Check emitted mixed representation against the full original bit graph.

    `netx_all` packs outputs in base.pos order. This is combinational (or
    arbitrary-state-step) equivalence, not reset-based sequential equivalence.
    """
    from netx.verify.cec import miter_texts
    po = Word('netx_all', list(session.base.pos), False)
    original = netlist_to_verilog(session.base, [po], 'top')
    candidate = compose(session)
    status, detail = miter_texts(original, candidate, session.base.in_words,
                                 po, session.legal, abc_timeout, None)
    return {'status': 'unknown' if status == 'presumed' else status,
            'scope': 'arbitrary-state-step' if session.states else 'combinational-all-outputs',
            'method': 'yosys-abc-cec', 'detail': detail[-2000:],
            'verilog': candidate, 'output_bits': len(po.bits)}


def pack_outputs(text, in_words, out_words):
    """Wrap an emitted top with one packed output for the common CEC boundary."""
    name = ast.verilog_name
    span = lambda width: f'[{width-1}:0] ' if width > 1 else ''
    packed = name('netx_all')
    # The emitter owns top's spelling. Reject ambiguous interfaces explicitly.
    if 'netx_all' in {w.name for w in in_words + out_words}:
        raise ValueError('reserved packed proof port collides with original interface')
    body = [text.replace('module top(', 'module netx_candidate(', 1),
            'module top(' + ', '.join([name(w.name) for w in in_words] + [packed]) + ');']
    body += [f'input {span(w.width)}{name(w.name)};' for w in in_words]
    body += [f'output [{sum(w.width for w in out_words)-1}:0] {packed};']
    body += [f'wire {span(w.width)}{name(w.name)};' for w in out_words]
    body += ['netx_candidate candidate(' + ', '.join(f'.{name(w.name)}({name(w.name)})' for w in in_words+out_words) + ');',
             f'assign {packed} = ' + '{' + ', '.join(name(w.name) for w in reversed(out_words)) + '};', 'endmodule']
    return '\n'.join(body)
