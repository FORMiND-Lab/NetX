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
               'proof_context': spec.get('context',[]), 'proof_binding_context': spec.get('bound_context',[]), 'semantics': 'two-state-bitvector-mod-2^width'}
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

def _packed_name(session):
    used={w.name for w in session.base.in_words+session.base.out_words}|set(session.words)
    name='netx_all'
    while name in used:name+='x'
    return name


def compose(session, names=None, *, public_outputs=False):
    """The composed design as Verilog `top`: the netlist's gates except the
    drivers of replaced nets, one module per replacement, groups as
    concatenations, all outputs as one word in `base.pos` order. Only the
    replacements in `names` (default: all) are replaced; the others keep
    their gates, and those a replaced module reads are outputs of the rest.
    public_outputs keeps native output buses instead of packing them."""
    base = session.base
    packed_name = _packed_name(session)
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
    exports = base.out_words if public_outputs else [Word(packed_name, list(base.pos), False)]
    rest.out_words = list(exports) + [Word(w.name, w.bits, False) for w in kept]
    rest.pis = [b for w in rest.in_words for b in w.bits]
    rest.pos = [b for w in rest.out_words for b in w.bits]
    name = ast.verilog_name
    span = lambda width: f"[{width - 1}:0] " if width > 1 else ""
    # A native public-output module can connect whole buses directly. Keep
    # the gate emitter when a retained word still needs its original cone.
    buses = {tuple(w.bits): w.name for w in rest.in_words}
    output_buses = [buses.get(tuple(w.bits)) for w in exports]
    if public_outputs and not kept and output_buses and all(n is not None for n in output_buses):
        ports = rest.in_words + rest.out_words
        lines = ['module netx_rest(' + ', '.join(name(w.name) for w in ports) + ');']
        lines += [f'  input {span(w.width)}{name(w.name)};' for w in rest.in_words]
        lines += [f'  output {span(w.width)}{name(w.name)};' for w in rest.out_words]
        lines += [f'  assign {name(w.name)} = {name(n)};' for w,n in zip(exports,output_buses)]
        modules = ['\n'.join(lines + ['endmodule'])]
    else:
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
    links = [f".{name(w.name)}({name(w.name)})" for w in rest.in_words + rest.out_words]
    ports = [name(w.name) for w in base.in_words + list(exports)]
    top = ([f"module top({', '.join(ports)});"] + [f"  input {span(w.width)}{name(w.name)};" for w in base.in_words] +
           [f"  output {span(w.width)}{name(w.name)};" for w in exports] + body +
           [f"  netx_rest rest({', '.join(links)});", "endmodule"])
    return "\n".join(modules + ["\n".join(top)]) + "\n"



def verify(session, abc_timeout=30.0):
    """Check emitted mixed representation against the full original bit graph.

    `netx_all` packs outputs in base.pos order. This is combinational (or
    arbitrary-state-step) equivalence, not reset-based sequential equivalence.
    """
    from netx.verify.cec import miter_texts
    po = Word(_packed_name(session), list(session.base.pos), False)
    original = netlist_to_verilog(session.base, [po], 'top')
    candidate = compose(session)
    status, detail = miter_texts(original, candidate, session.base.in_words,
                                 po, session.legal, abc_timeout, None)
    return {'status': 'unknown' if status == 'presumed' else status,
            'scope': 'arbitrary-state-step' if session.states else 'combinational-all-outputs',
            'method': 'yosys-abc-cec', 'detail': detail[-2000:],
            'verilog': candidate, 'output_bits': len(po.bits), 'packed_output_name':po.name}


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


def compose_public(session):
    """Lower native public buses without a packed-port adapter."""
    base=session.base
    if [b for w in base.out_words for b in w.bits]!=base.pos:
        raise ValueError('output word order does not partition base.pos')
    public=lambda name:'\\'+name+' '
    span=lambda width:f'[{width-1}:0] ' if width>1 else ''
    text=compose(session,public_outputs=True).replace('module top(', 'module netx_composed(',1)
    ports=base.in_words+base.out_words
    lines=[text,'module top('+', '.join(public(name) for name in base.formal_port_names())+');']
    lines += [f'input {span(w.width)}{public(w.name)};' for w in base.in_words]
    lines += [f'output {span(w.width)}{public(w.name)};' for w in base.out_words]
    links=[f'.{ast.verilog_name(w.name)}({public(w.name)})' for w in ports]
    lines += ['netx_composed recovered('+', '.join(links)+');']
    return '\n'.join(lines+['endmodule'])+'\n'


def output_witnesses(session):
    """Expand word definitions into PI expressions for whole-word output matches.

    This is candidate construction, not proof reuse. Unmatched/residual outputs
    retain direct gate checking. Native widths and signed views stay explicit.
    """
    widths={w.name:w.width for w in session.base.in_words}
    raw={w.name:ast.Var(w.name) for w in session.base.in_words}
    witnesses={}
    for name,entry in session.entries.items():
        width=session.words[name].width
        if 'group' in entry:
            value=ast.Concat(tuple((raw[member],1) for member in reversed(entry['group'])))
        else:
            expr=parse_expr(entry['expr'],widths)
            marked=set(entry.get('signed',[]))
            value=ast.substitute(expr,{v:ast.Mod2k(raw[v],widths[v],True) if v in marked and widths[v]>1 else raw[v]
                                       for v in ast.variables(expr)})
        widths[name]=width;raw[name]=ast.Mod2k(value,width,False)
        if 'expr' in entry:
            for output in session.base.out_words:
                if output.bits==session.words[name].bits:witnesses[output.name]=raw[name]
    return witnesses


def finalize_public(session,abc_timeout=30.0):
    """Prove the actual public-interface hybrid artifact against original bits."""
    from netx.verify.artifact import verify_hybrid_public
    if session.states or session.focus_spec:
        return {'status':'unsupported','reason':'public hybrid export requires the original combinational view'}
    if not any('expr' in e for e in session.entries.values()):
        return {'status':'unknown','reason':'no proved word replacements; original gate copy is not recovery'}
    base=session.base;candidate=compose_public(session)
    # Even independent arithmetic overlays can make a full gate miter hard.
    # Prove each actual component and all residual/input wiring before falling
    # back to flattened output checks. The certificate replays original words;
    # no saved proof label or sampled candidate is trusted here.
    from netx.verify.compositional import verify as verify_composition
    composition=verify_composition(session,candidate,abc_timeout)
    if composition and composition['status']=='proved':proof=composition
    else:
        proof=verify_hybrid_public(base,candidate,output_witnesses(session),session.legal,abc_timeout)
        if composition:proof['compositional_attempt']=composition
    status=proof['status']
    _,residual=base.fanin_cone(base.pos,session._replaced_nets())
    result={'status':status,'artifact_status':status,'candidate_verilog':candidate,
            'scope':'combinational-all-outputs','representation':'mixed-bit-word',
            'outputs_total':len(base.out_words),'proved_outputs':sum(row['status']=='proved' for row in proof['outputs']),
            'word_replacements':sum('expr' in e for e in session.entries.values()),
            'original_gates':len(base.gates),'residual_gates':len(residual),
            'artifact_proof':proof,
            'limitations':['semantic proof does not imply the contest cost-reduction threshold is met']}

    from netx.providers.rtl_cost import audit_result
    try:result['verification_hints']=verification_hints(session,candidate)
    except (ValueError,KeyError,TypeError) as exc:result['verification_hints_unavailable']=str(exc)[:500]
    return audit_result(session,result)


def verification_hints(session,text):
    """Portable untrusted definitions for this native hierarchy's actual bytes."""
    import hashlib
    from netx.contracts.decomposition import validate
    entries=[];widths={w.name:w.width for w in session.base.in_words}
    for index,(name,spec) in enumerate(session.entries.items()):
        if 'group' in spec:entry={'name':name,'group':list(spec['group'])}
        else:
            expr=parse_expr(spec['expr'],widths);read=sorted(variables(expr))
            entry={'name':name,**{k:spec[k] for k in ('bits','expr','signed','context','bound_context') if k in spec},
                   'component':{'instance_path':['recovered','r'+str(index)],'output':ast.verilog_name(name),
                                'inputs':{n:ast.verilog_name(n) for n in read}}}
        entries.append(entry);widths[name]=session.words[name].width
    proposal=validate({'schema':'netx.decomposition.v1','entries':entries})
    return {'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'outputs':{},'decomposition':proposal}
