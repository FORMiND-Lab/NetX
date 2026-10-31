"""Prove original-node aliases, then exhaust a normalized free-word region.

Sampling proposes aliases only. A complete original-input CEC certifies every
used alias before the rewrite. A free-boundary counterexample is inconclusive.
The original graph, word definitions and caller's legal domain are never changed.
"""
from __future__ import annotations
import math
import time
import subprocess
import tempfile
from pathlib import Path
import numpy as np
from netx.circuit.netlist import Netlist, Word, Gate
from netx.circuit.sim import simulate
from netx.expr import ast
from netx.domain.identity import digest
from .diagnostics import emit

MAX_BOUND_BITS = 24
MAX_ALIASES = 512
MAX_GATES = 100000
MAX_REFINEMENTS = 8
SAMPLE_LANES = 16


def _graph(nl, gates, outputs):
    return Netlist(nl.name,nl.n_nets,dict(nl.net_names),list(gates),list(nl.pis),
                   [b for w in outputs for b in w.bits],list(nl.in_words),list(outputs),nl.const0,nl.const1)



def _validate_dag(nl):
    known=set(nl.pis)|{b for b in (nl.const0,nl.const1) if b is not None}
    outputs=[g.out for g in nl.gates]
    if len(set(outputs))!=len(outputs) or set(outputs)&known:
        raise ValueError('multiple drivers or driven input/constant')
    for gate in nl.topo_gates():
        if any(b not in known for b in gate.ins):raise ValueError('cycle or undriven cone input')
        known.add(gate.out)
    if not set(nl.pos)<=known:raise ValueError('undriven output')


def _discover(nl, po, bound):
    roots=[b for w in [po]+bound for b in w.bits]
    _,gates=nl.fanin_cone(roots)
    if len(gates)>MAX_GATES:raise ValueError('alias discovery cone limit')
    probe=_graph(nl,gates,[po]+bound)
    _validate_dag(probe)
    rng=np.random.default_rng(0)
    pis={b:rng.integers(0,np.iinfo(np.uint64).max,size=SAMPLE_LANES,dtype=np.uint64,endpoint=True) for b in nl.pis}
    values=simulate(probe,pis,SAMPLE_LANES)
    signatures={}
    anchors={b for w in bound for b in w.bits}
    for w in bound:
        for i,b in enumerate(w.bits):
            signatures.setdefault(values[b].tobytes(),(w.name,i,b,False))
            signatures.setdefault((~values[b]).tobytes(),(w.name,i,b,True))
    target_nets,_=nl.fanin_cone(po.bits)
    rows=[]
    for net in sorted(target_nets-set(nl.pis)-anchors-{nl.const0,nl.const1}):
        if net not in values:continue
        match=signatures.get(values[net].tobytes())
        if match is not None:
            word,bit,anchor,inverted=match
            rows.append({'net':net,'word':word,'bit':bit,'anchor':anchor,'inverted':inverted})
    if len(rows)>MAX_ALIASES:raise ValueError('too many candidate aliases')
    return rows


def prove(nl,po,expr,bound,signed,timeout,workdir=None):
    """Return a method only after alias CEC and complete timely free proof."""
    started=time.monotonic()
    if (isinstance(timeout,bool) or not isinstance(timeout,(int,float))
            or not math.isfinite(timeout) or timeout<=0):return None
    deadline=started+timeout
    used=ast.variables(expr)
    bound=[w for w in bound if w.name in used]
    bits=[b for w in bound for b in w.bits]
    flat=[b for w in nl.in_words for b in w.bits]
    names=[w.name for w in nl.in_words+bound]
    if (not bound or not 1<=len(bits)<=MAX_BOUND_BITS or len(set(bits))!=len(bits)
            or set(bits)&set(nl.pis) or set(bits)&set(po.bits)
            or len(names)!=len(set(names)) or po.name in names or any(w.width<=0 for w in nl.in_words+bound)
            or len(flat)!=len(set(flat)) or set(flat)!=set(nl.pis) or len(nl.pis)!=len(set(nl.pis))
            or not set(bits)<=set(nl.driver_map())):
        emit('eligibility',stage='bound-aliases',status='unsupported',reason='requires distinct internal bound words and complete nonoverlapping original PIs')
        return None
    observation=emit('bound-alias-certificate',status='unknown',budget_seconds=timeout,
                     proof_scope='original raw-input alias identities plus universal normalized free-word region; no imported proof labels',
                     source_digest=digest({'inputs':[(w.name,w.bits) for w in nl.in_words],
                        'gates':[(g.kind,g.out,g.ins) for g in nl.gates],'target':(po.name,po.bits),
                        'bound':[(w.name,w.bits) for w in bound],'expr':ast.to_string(expr),
                        'signed':sorted(signed),'const0':nl.const0,'const1':nl.const1}))
    def remaining():
        left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('bound alias proof deadline')
        return left
    try:
        from .cec import _bound_candidate,_to_aig,_abc_cec,netlist_to_verilog,_exhaustive,_cases,EXHAUSTIVE_CASES
        rows=_discover(nl,po,bound);remaining()
        observation.update(candidate_aliases=len(rows),aliases=rows)
        if not rows:return None
        if len(rows)>MAX_ALIASES:raise ValueError('too many candidate aliases')
        # Revalidate proposals even when discovery is replaced or refactored.
        anchors={w.name:w for w in bound};seen=set();driver=nl.driver_map()
        for row in rows:
            w=anchors[row['word']];i=row['bit'];net=row['net']
            if (type(i) is not int or not 0<=i<w.width or row['anchor']!=w.bits[i]
                    or type(row['inverted']) is not bool or type(net) is not int or net in seen or net in bits
                    or net in nl.pis or net not in driver):raise ValueError('invalid proposed alias')
            seen.add(net)
        label='netx_alias_targets'
        while label in names or label==po.name:label+='x'
        observation['refinements']=[]
        from .cec import _parse_cex
        for refinement in range(MAX_REFINEMENTS):
            target=Word(label,[r['net'] for r in rows],False)
            parts=[]
            for r in reversed(rows):
                bit=ast.Slice(ast.Var(r['word']),r['bit'],r['bit'])
                parts.append((ast.BitXor(bit,ast.Const(1)) if r['inverted'] else bit,1))
            expected=ast.Concat(tuple(parts))
            candidate=_bound_candidate(nl,target,expected,bound,False,set())
            with tempfile.TemporaryDirectory(prefix='netx-alias-proof-',dir=workdir) as tmp:
                root=Path(tmp);va,vb,aa,ab=(root/n for n in ('original.v','candidate.v','original.aig','candidate.aig'))
                va.write_text(netlist_to_verilog(nl,[target],'top'));vb.write_text(candidate)
                _to_aig(str(va),str(aa),'top',remaining())
                _to_aig(str(vb),str(ab),'top',remaining())
                if max(aa.stat().st_size,ab.stat().st_size)>64<<20:raise ValueError('alias AIG size limit')
                status,detail=_abc_cec(str(aa),str(ab),remaining())
            observation.update(alias_status=status,alias_detail=detail[-500:])
            attempt={'candidates':len(rows),'status':status,'detail':detail[-500:]}
            observation['refinements'].append(attempt)
            remaining()
            if status=='equiv':break
            if status!='cex':return None
            raw=_parse_cex(detail,nl.in_words)
            if raw is None:return None
            # The parsed pattern only removes proposals. Even an incomplete or
            # malformed backend pattern can never establish an alias identity.
            pis={b:np.array([(raw[w.name]>>i)&1],dtype=np.uint64)
                 for w in nl.in_words for i,b in enumerate(w.bits)}
            probe=_graph(nl,nl.gates,[target]+bound)
            values=simulate(probe,pis,1)
            kept=[r for r in rows if (int(values[r['net']][0])&1)==
                  ((int(values[r['anchor']][0])&1)^r['inverted'])]
            attempt.update(removed=len(rows)-len(kept),filter_pattern=raw)
            if not kept or len(kept)==len(rows):return None
            rows=kept
        else:
            observation['reason']='alias refinement limit'
            return None
        observation.update(aliases=rows,proved_aliases=len(rows))
        cut=set(bits)|{r['net'] for r in rows}
        gates=[g for g in nl.gates if g.out not in cut]
        gates += [Gate('not' if r['inverted'] else 'buf',r['net'],(r['anchor'],)) for r in rows]
        normalized=_graph(nl,gates,[po])
        view=normalized.cut([po],bound)
        # A candidate may read a native input that the target ignores.
        present={w.name for w in view.in_words}
        for w in nl.in_words:
            if w.name in used and w.name not in present:view.in_words.append(w)
        view.pis=[b for w in view.in_words for b in w.bits]
        if len(view.pis)!=len(set(view.pis)):raise ValueError('overlapping normalized inputs')
        if used-set(w.name for w in view.in_words):raise ValueError('unbound candidate variable')
        _validate_dag(view)
        count=_cases(view.in_words,{})
        observation.update(normalized_gates=len(view.gates),free_inputs=[{'name':w.name,'width':w.width} for w in view.in_words],planned_cases=count)
        if count>EXHAUSTIVE_CASES:
            observation['reason']='normalized free domain exceeds exhaustive limit'
            return None
        remaining()
        result=_exhaustive(view,view.out_words[0],expr,signed,{},deadline=deadline)
        remaining()
        observation['region_status']=result.status if result else 'unknown'
        if not result or result.status!='equiv':return None
        observation.update(status='equiv',complete_coverage=True,proved_cases=count)
        return f'bound-alias-exhaustive({len(rows)} original aliases; {count} free input cases)'
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        observation['reason']=f'{type(exc).__name__}: {exc}'[:500]
        return None
    finally:observation['seconds']=time.monotonic()-started
