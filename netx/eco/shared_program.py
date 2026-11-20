"""Factored old-driver imports and shared two-input Boolean material roots.

All original drivers see actual repaired fanins. Source-slot reachability
excludes structural cycles of every length up to the explicit <=4-source cap.
This module encodes/emits hypotheses and never admits a whole-artifact proof.
"""
from itertools import combinations,permutations
from .constant_repair import _atmost
from .joint_resubstitution import _gate
from .cut_dag import Library,truth_template,totalizer,emit

# One representative of each complementary essential two-input truth class.
# Free output polarity covers the remaining five functions.
TRUTHS=(1,2,4,6,7)


def simple_cycles(k):
    return [p for length in range(2,k+1) for p in permutations(range(k),length) if p[0]==min(p)]


def _order_slots(c, rows):
    """Require each selected slot to follow a strictly smaller selection."""
    for previous, current in zip(rows, rows[1:]):
        if not current:
            continue
        c.add([-current[0]])
        earlier = previous[0]
        for index, selector in enumerate(current[1:], 1):
            c.add([-selector, earlier])
            if index + 1 < len(current):
                prefix = c.new_var()
                c.gate_or(prefix, [earlier, previous[index]])
                earlier = prefix


def selectors(c,a,sources,targets,source_slots=4,gate_slots=3,max_cost=8,check=lambda:None,*,max_repairs=512,cascade=False):
    if type(source_slots) is not int or not 1<=source_slots<=4 or type(gate_slots) is not int or not 0<=gate_slots<=3:raise ValueError('source/gate slot bound')
    if type(max_repairs) is not int or not 1<=max_repairs<=512:
        raise ValueError('rectified site bound must be in [1, 512]')
    universe=sorted((set(a.pis)|set(a.driver_map()))-{a.const0,a.const1})
    if len(sources)!=len(set(sources)) or set(sources)-set(universe) or len(targets)!=len(set(targets)) or set(targets)-set(universe):raise ValueError('original source/target pool required')
    ss=[[c.new_var() for _ in sources] for _ in range(source_slots)];se=[]
    for row in ss:
        check();_atmost(c,row,1);v=c.new_var();c.gate_or(v,row);se.append(v)
    for i in range(1,source_slots):
        c.add([-se[i],se[i-1]])
    _order_slots(c,ss)
    descriptors=[(i,j,t) for i,j in combinations(range(source_slots),2) for t in TRUTHS]
    gate_descriptors = [
        [(i, j, table) for i, j in combinations(range(source_slots + index), 2) for table in TRUTHS]
        if cascade else descriptors
        for index in range(gate_slots)
    ]
    gs=[[c.new_var() for _ in options] for options in gate_descriptors];ge=[];uses=[];earlier_uses=[]
    for index, (row, options) in enumerate(zip(gs, gate_descriptors, strict=True)):
        check();_atmost(c,row,1);v=c.new_var();c.gate_or(v,row);ge.append(v)
        upstream = {}
        if cascade:
            for prior in range(index):
                operand = source_slots + prior
                via = c.new_var()
                c.gate_or(via, [flag for flag, (i, j, _) in zip(row, options) if operand in (i, j)])
                c.add([-via, ge[prior]])
                upstream[prior] = via
        earlier_uses.append(upstream)
        touched=[]
        for j in range(source_slots):
            routes = [flag for flag, (x, y, _) in zip(row, options) if j in (x, y)]
            for prior, via in upstream.items():
                inherited = c.new_var()
                c.gate_and(inherited, [via, uses[prior][j]])
                routes.append(inherited)
            z=c.new_var();c.gate_or(z,routes);touched.append(z)
        uses.append(touched)
        for flag, (i, j, _) in zip(row, options):
            for operand in (i, j):
                if operand < source_slots:
                    c.add([-flag, se[operand]])
    for i in range(1,gate_slots):
        c.add([-ge[i],ge[i-1]])
    if not cascade:
        _order_slots(c,gs)
    labels=[('const',0),('const',1)]+[('source',i,phase) for i in range(source_slots) for phase in (0,1)]+[('gate',i,phase) for i in range(gate_slots) for phase in (0,1)]
    local={t:[c.new_var() for _ in labels] for t in targets};selected={}
    for t,row in local.items():
        check();_atmost(c,row,1);v=c.new_var();c.gate_or(v,row);selected[t]=v
        for flag,label in zip(row,labels):
            if label[0]!='const':c.add([-flag,(se if label[0]=='source' else ge)[label[1]]])
    for j in range(source_slots):
        touched=[row[i] for row in local.values() for i,label in enumerate(labels) if label[0]=='source' and label[1]==j]
        touched += [row[j] for row in uses]
        c.add([-se[j]]+touched)
    for j in range(gate_slots):
        touched=[row[i] for row in local.values() for i,label in enumerate(labels) if label[0]=='gate' and label[1]==j]
        touched.extend(reads[j] for reads in earlier_uses if j in reads)
        c.add([-ge[j]]+touched)
    constant=c.new_var();c.gate_or(constant,[v for row in local.values() for v in row[:2]])
    features=se+ge+[constant];rhs=totalizer(c,features,max_cost+1,check=check)
    bounds={k:-rhs[k] if k<len(rhs) else None for k in range(1,max_cost+1)}
    if bounds[max_cost] is not None:c.add([bounds[max_cost]])
    dep={(i,j):c.new_var() for i in range(source_slots) for j in range(source_slots) if i!=j}
    def edge(i,j,conditions):c.add([-v for v in conditions]+([] if i==j else [dep[i,j]]))
    for i,row in enumerate(ss):
        old={n:c.new_var() for n in universe};new={t:c.new_var() for t in targets};actual={n:new.get(n,v) for n,v in old.items()}
        for n,flag in zip(sources,row):c.add([-flag,old[n]])
        for g in a.gates:
            check()
            for n in g.ins:
                if n in actual:c.add([-old[g.out],actual[n]])
        for t,row in local.items():
            check();c.add([-new[t],selected[t],old[t]])
            for flag,label in zip(row,labels):
                if label[0]=='source':edge(i,label[1],[new[t],flag])
                elif label[0]=='gate':
                    for j,used in enumerate(uses[label[1]]):edge(i,j,[new[t],flag,used])
    cycles=simple_cycles(source_slots)
    for cycle in cycles:c.add([-dep[cycle[j],cycle[(j+1)%len(cycle)]] for j in range(len(cycle))])
    if len(selected)>max_repairs:
        cardinality=totalizer(c,list(selected.values()),max_repairs+1,check=check)
        c.add([-cardinality[max_repairs]])
    return {'sources':ss,'source_enabled':se,'gates':gs,'gate_enabled':ge,'descriptors':descriptors,'gate_uses':uses,
        'gate_descriptors':gate_descriptors,'cascade':cascade,
        'labels':labels,'local':local,'selected':selected,'features':features,'bounds':bounds,'dependencies':dep,
        'cycle_clauses':cycles,'choices':[v for row in ss+gs+list(local.values()) for v in row]}


def encode(c,p,inputs,a,sources,targets,check=lambda:None):
    old={n:inputs[n] if n in inputs else c.new_var() for n in range(a.n_nets)}
    for n,v in [(a.const0,False),(a.const1,True)]:
        if n is not None:c.set_const(old[n],v)
    actual=dict(old);actual.update({t:c.new_var() for t in targets})
    for i,g in enumerate(a.gates):
        if i%128==0:check()
        _gate(c,g.kind,old[g.out],[actual[n] for n in g.ins])
    values=[c.new_var() for _ in p['sources']]
    for row,value in zip(p['sources'],values):
        for n,flag in zip(sources,row):c.add([-flag,-value,old[n]]);c.add([-flag,value,-old[n]])
    gates=[c.new_var() for _ in p['gates']]
    operands = values + gates
    for row,value,options in zip(p['gates'],gates,p['gate_descriptors'],strict=True):
        check()
        for flag,(i,j,table) in zip(row,options):
            for state in range(4):c.add([-flag,-operands[i] if state&1 else operands[i],-operands[j] if state&2 else operands[j],value if table>>state&1 else -value])
    for t,row in p['local'].items():
        check();out=actual[t];selected=p['selected'][t];c.add([selected,-out,old[t]]);c.add([selected,out,-old[t]])
        for flag,label in zip(row,p['labels']):
            if label[0]=='const':c.add([-flag,out if label[1] else -out]);continue
            value=(values if label[0]=='source' else gates)[label[1]];value=-value if label[2] else value
            c.add([-flag,-out,value]);c.add([-flag,out,-value])
    return actual


def decode(p,solver,sources):
    imported=[next((n for n,v in zip(sources,row) if solver.value(v)),None) for row in p['sources']]
    gates=[next((tuple(d) for d,v in zip(options,row) if solver.value(v)),None)
           for row,options in zip(p['gates'],p['gate_descriptors'],strict=True)]
    if p['cascade']:
        count = len(imported)
        def operand(index):
            return index if index < count else ('gate', index - count)
        gates = [None if gate is None else (operand(gate[0]), operand(gate[1]), gate[2])
                 for gate in gates]
    repairs=[{'target':t,'label':label} for t,row in p['local'].items() for label,v in zip(p['labels'],row) if solver.value(v)]
    return {'imports':imported,'gates':gates,'repairs':repairs}


def materialize(a,program):
    lib=Library();imports=program['imports'];roots=[]
    def operand(key):
        if type(key) is int:
            return ('old', imports[key])
        kind, index = key
        if kind != 'gate' or not 0 <= index < len(roots) or roots[index] is None:
            raise ValueError('binary material requires an earlier active gate')
        return roots[index]
    for gate in program['gates']:
        if gate is None:roots.append(None);continue
        i,j,table=gate;roots.append(lib.instantiate(truth_template(table,2),[operand(i),operand(j)]))
    repairs=[];constant_target=None;constant_value=None
    for row in program['repairs']:
        t=row['target'];label=row['label']
        if label[0]=='const':
            value=label[1]
            if constant_target is None:constant_target=t;constant_value=value
            root=('const',value) if value==constant_value else lib.invert(('new',constant_target))
        else:
            root=('old',imports[label[1]]) if label[0]=='source' else roots[label[1]]
            if label[2]:root=lib.invert(root)
        repairs.append(lib.describe(t,root))
    text,actual,cost=emit(a,repairs,lib)
    return text,actual,cost,repairs,{str(i):node for i,node in enumerate(lib.nodes)}
