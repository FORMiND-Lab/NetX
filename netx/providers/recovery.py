from netx.expr.ast import to_string, expr_to_verilog
from netx.flow.wolfex import _substitute_po_vars
from netx.verify.cec import check_expr


def recover(session, flow='netx', abc_timeout=10.0, egraph=False):
    if flow == 'netx':
        from netx.flow.netxflow import NetxFlow
        engine = NetxFlow(session.nl, seed=session.seed, abc_timeout=abc_timeout, use_egraph=egraph)
    else:
        from netx.flow.wolfex import WolfexFlow
        engine = WolfexFlow(session.nl, seed=session.seed, abc_timeout=abc_timeout, use_egraph=egraph)
    res = engine.run()
    rows = []
    solved = {p.po:p.expr for p in res.pos if p.expr is not None}
    outputs = {}
    signed = getattr(engine,'signed_words',set())
    for p in res.pos:
        row = {'po':p.po,'status':p.status,'method':p.method,'cost':p.cost,
               'expr':to_string(p.expr) if p.expr is not None else None}
        if p.expr is not None:
            w = next(w for w in session.nl.out_words if w.name==p.po)
            expanded = _substitute_po_vars(p.expr, solved)
            # Recheck expanded semantics; a presumed operand cannot promote a dependent PO.
            proof = check_expr(session.nl,w,expanded,signed_out=p.signed,signed_inputs=signed,abc_timeout=abc_timeout,legal=session.legal)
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
    if len(outputs)==len(session.nl.out_words):
        out['candidate_verilog'] = expr_to_verilog('top',session.nl.in_words,outputs,signed)
        out['artifact_status'] = 'unverified'
        if all_proved:
            from netx.circuit.netlist import Word
            from netx.providers.mixed import pack_outputs
            from netx.verify.cec import netlist_to_verilog, miter_texts
            po = Word('netx_all',list(session.nl.pos),False)
            original = netlist_to_verilog(session.nl,[po],'top')
            candidate = pack_outputs(out['candidate_verilog'],session.nl.in_words,session.nl.out_words)
            status,detail = miter_texts(original,candidate,session.nl.in_words,po,session.legal,abc_timeout,None)
            out['artifact_status'] = {'equiv':'proved','cex':'refuted','presumed':'unknown'}.get(status,status)
            out['artifact_proof'] = {'method':'yosys-abc-cec','detail':detail[-2000:]}
            out['status'] = out['artifact_status']
    return out
