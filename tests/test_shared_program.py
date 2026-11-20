import itertools
import pytest
from netx.eco.shared_program import selectors,encode,decode,materialize,simple_cycles,TRUTHS
from netx.eco.constant_repair import _values
from netx.sat.engine import Cnf,SatSolver
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case


def bit(a,name):return next(n for n,v in a.net_names.items() if v==name)


def force(c,p,sources,program):
    for row,n in zip(p['sources'],program['imports']):
        for v,x in zip(row,sources):c.set_const(v,n==x)
    for row,options,desc in zip(p['gates'],p['gate_descriptors'],program['gates'],strict=True):
        for v,d in zip(row,options):c.set_const(v,desc is not None and tuple(d)==tuple(desc))
    chosen={r['target']:tuple(r['label']) for r in program['repairs']}
    for t,row in p['local'].items():
        for v,label in zip(row,p['labels']):c.set_const(v,chosen.get(t)==tuple(label))


def test_cycle_family_contains_every_directed_cycle_through_six_sources():
    assert [len(simple_cycles(k)) for k in range(1,7)]==[0,1,5,20,84,409]
    assert sorted(map(len,simple_cycles(4))).count(4)==6


def test_slot_prefixes_accept_exactly_the_strictly_increasing_selections():
    from netx.eco.shared_program import _order_slots

    cnf = Cnf()
    slots = [[cnf.new_var() for _ in range(4)] for _ in range(3)]
    _order_slots(cnf, slots)
    _order_slots(cnf, [[], []])
    solver = SatSolver(cnf)
    try:
        for choices in itertools.product(range(-1, 4), repeat=len(slots)):
            assumptions = [var if pos == selected else -var
                           for slot, selected in zip(slots, choices)
                           for pos, var in enumerate(slot)]
            used = [pos for pos in choices if pos >= 0]
            expected = list(choices) == sorted(set(used)) + [-1] * (len(slots) - len(used))
            assert solver.solve(assumptions) is expected, choices
    finally:
        solver.close()


@pytest.mark.parametrize('k',[1,2,3,4,5,6])
def test_old_source_cycles_of_each_length_are_excluded(k,tmp_path):
    old='module top(p,y);input ['+str(k-1)+':0] p;output ['+str(k-1)+':0] y;'+''.join(f'buf(y[{i}],p[{i}]);' for i in range(k))+'endmodule';c=case(tmp_path,old,old);a=c.g1
    sources=list(next(w for w in a.out_words if w.name=='y').bits);targets=list(next(w for w in a.in_words if w.name=='p').bits)
    program={'imports':sources,'gates':[],'repairs':[{'target':t,'label':('source',(i+1)%k,0)} for i,t in enumerate(targets)]}
    cnf=Cnf();p=selectors(cnf,a,sources,targets,k,0,k);force(cnf,p,sources,program);s=SatSolver(cnf)
    try:assert s.solve() is False
    finally:s.close()
    with pytest.raises(ValueError):materialize(a,program)


def test_a_constant_cut_breaks_an_otherwise_cyclic_old_source_path(tmp_path):
    old='module top(x,u,y);input x,u;output y;wire t;not(t,x);and(y,t,u);endmodule';c=case(tmp_path,old,old);a=c.g1;x,t,y=map(lambda n:bit(a,n),['x','t','y'])
    sources=[y];targets=[x,t];program={'imports':[y],'gates':[],'repairs':[{'target':x,'label':('source',0,0)},{'target':t,'label':('const',0)}]}
    cnf=Cnf();p=selectors(cnf,a,sources,targets,1,0,2);force(cnf,p,sources,program);s=SatSolver(cnf)
    try:assert s.solve() is True
    finally:s.close()
    _,actual,cost,_,_=materialize(a,program);assert cost==2
    for x0,u0 in itertools.product(range(2),repeat=2):assert _values(actual,{'x':x0,'u':u0})['y'][0]==0


@pytest.mark.parametrize('table',TRUTHS)
def test_shared_gate_polarities_and_literal_have_exact_global_cost(table,tmp_path):
    old='module top(a,b,y,z,k,l);input a,b;output y,z,k,l;buf(y,a);buf(z,b);buf(k,a);buf(l,b);endmodule';c=case(tmp_path,old,old);a=c.g1;sources=[bit(a,'a'),bit(a,'b')];targets=[bit(a,n) for n in ['y','z','k','l']]
    program={'imports':sources,'gates':[(0,1,table)],'repairs':[{'target':targets[0],'label':('gate',0,0)},{'target':targets[1],'label':('gate',0,1)},{'target':targets[2],'label':('const',0)},{'target':targets[3],'label':('const',1)}]}
    cnf=Cnf();p=selectors(cnf,a,sources,targets,2,1,4);force(cnf,p,sources,program);s=SatSolver(cnf)
    try:
        assert s.solve() is True
        assert sum(s.value(v) for v in p['features'])==4
        assert decode(p,s,sources)['imports']==sources
    finally:s.close()
    _,actual,cost,_,_=materialize(a,program);assert cost==4
    for av,bv in itertools.product(range(2),repeat=2):
        values=_values(actual,{'a':av,'b':bv});value=table>>(av|(bv<<1))&1
        assert values=={'y':[value],'z':[1-value],'k':[0],'l':[1]}


def test_four_two_leaf_truth_tables_fit_the_six_unit_partition(tmp_path):
    from benchmarks.eco_material_bound import _RepairSamples

    old = ('module top(a,b,y,z,k,l);input a,b;output y,z,k,l;'
           'buf(y,a);buf(z,b);buf(k,a);buf(l,b);endmodule')
    revised = ('module top(a,b,y,z,k,l);input a,b;output y,z,k,l;'
               'nor(y,a,b);xor(z,a,b);nand(k,a,b);wire c;not(c,b);and(l,a,c);endmodule')
    pair = case(tmp_path, old, revised)
    source = pair.g1
    targets = [bit(source, name) for name in ('y', 'z', 'k', 'l')]
    named = [bit(source, name) for name in ('a', 'b')] + targets
    query = _RepairSamples(source, pair.r2, named, 6, 2, 4, {'a': [0], 'b': [1]})
    for a, b in itertools.product(range(2), repeat=2):
        query.add({'a': a, 'b': b})
    program = {'imports': named[:2], 'gates': [(0, 1, t) for t in (1, 2, 6, 7)],
               'repairs': [{'target': target, 'label': ('gate', slot, 0)}
                           for target, slot in zip(targets, (0, 2, 3, 1), strict=True)]}
    force(query.cnf, query.program, named, program)
    solver = SatSolver(query.cnf)
    try:
        assert solver.solve() is True
        assert sum(solver.value(flag) for flag in query.program['features']) == 6
        assert materialize(source, decode(query.program, solver, named))[2] == 6
    finally:
        solver.close()


def test_gate_dependencies_are_included_in_source_cycle_checks(tmp_path):
    old='module top(x,u,y);input x,u;output y;and(y,x,u);endmodule';c=case(tmp_path,old,old);a=c.g1;sources=[bit(a,'u'),bit(a,'y')];t=bit(a,'x')
    program={'imports':sources,'gates':[(0,1,6)],'repairs':[{'target':t,'label':('gate',0,0)}]}
    cnf=Cnf();p=selectors(cnf,a,sources,[t],2,1,3);force(cnf,p,sources,program);s=SatSolver(cnf)
    try:assert s.solve() is False
    finally:s.close()


def test_cascade_dependencies_reject_cycles_through_intermediate_gates(tmp_path):
    old='module top(x,u,v,y);input x,u,v;output y;and(y,x,u);endmodule'
    target=case(tmp_path,old,old)
    a=target.g1
    sources=[bit(a,name) for name in ('u','y','v')]
    cut=bit(a,'x')
    repairs=[{'target':cut,'label':('gate',1,0)}]
    encoded={'imports':sources,'gates':[(0,1,6),(2,3,6)],'repairs':repairs}
    cnf=Cnf()
    program=selectors(cnf,a,sources,[cut],3,2,5,cascade=True)
    force(cnf,program,sources,encoded)
    solver=SatSolver(cnf)
    try:
        assert solver.solve() is False
    finally:
        solver.close()
    decoded=dict(encoded,gates=[(0,1,6),(2,('gate',0),6)])
    with pytest.raises(ValueError,match='cyclic'):
        materialize(a,decoded)


def test_cross_target_old_drivers_and_actual_repaired_fanins_match_program(tmp_path):
    old='module top(a,b,control,x,y,z,guard);input a,b,control;output x,y,z,guard;wire q,r;and(q,a,b);or(r,a,b);buf(x,q);buf(y,r);xor(z,q,r);xor(guard,b,control);endmodule';c=case(tmp_path,old,old);a=c.g1
    names=['a','control','q','r'];sources=[bit(a,n) for n in names];targets=[bit(a,n) for n in ['a','control','x','y','z']]
    # Three shared roots include both cross-target old imports and two old
    # internal drivers. Upstream PI/control are changed independently.
    descriptors=[(0,1,6),(1,2,7),(2,3,6)]
    program={'imports':sources,'gates':descriptors,'repairs':[{'target':targets[0],'label':('source',0,1)},{'target':targets[1],'label':('source',1,1)},{'target':targets[2],'label':('gate',1,0)},{'target':targets[3],'label':('gate',0,1)},{'target':targets[4],'label':('gate',2,0)}]}
    text,actual,cost,_,_=materialize(a,program);assert cost==7
    for av,bv,cv in itertools.product(range(2),repeat=3):
        q=(1-av)&bv;r=(1-av)|bv;expected={'x':[1-(cv&q)],'y':[1-(av^cv)],'z':[q^r],'guard':[bv^(1-cv)]}
        assert _values(actual,{'a':av,'b':bv,'control':cv})==expected
        cnf=Cnf();p=selectors(cnf,a,sources,targets,4,3,7);force(cnf,p,sources,program);inputs={}
        for n,v in [(sources[0],av),(bit(a,'b'),bv),(sources[1],cv)]:x=cnf.new_var();cnf.set_const(x,bool(v));inputs[n]=x
        out=encode(cnf,p,inputs,a,sources,targets);s=SatSolver(cnf)
        try:
            assert s.solve() is True and sum(s.value(v) for v in p['features'])==7
            assert {w.name:[int(s.value(out[n])) for n in w.bits] for w in a.out_words}==expected
        finally:s.close()


def test_exhaustive_three_source_programs_agree_with_actual_cycle_application(tmp_path):
    old='module top(p,y);input [2:0] p;output [2:0] y;buf(y[0],p[0]);buf(y[1],p[1]);buf(y[2],p[2]);endmodule';c=case(tmp_path,old,old);a=c.g1
    sources=list(a.out_words[0].bits);targets=list(a.in_words[0].bits)
    for labels in itertools.product(range(5),repeat=3):
        # keep, constant0, or one of three old drivers. Pack only used slots.
        used=sorted({choice-2 for choice in labels if choice>=2});index={n:i for i,n in enumerate(used)}
        imports=[sources[n] for n in used]+[None]*(3-len(used));repairs=[]
        for target,choice in zip(targets,labels):
            if choice:repairs.append({'target':target,'label':('const',0) if choice==1 else ('source',index[choice-2],0)})
        program={'imports':imports,'gates':[],'repairs':repairs};actual_acyclic=True
        if repairs:
            try:materialize(a,program)
            except ValueError as exc:
                assert 'cyclic' in str(exc).lower();actual_acyclic=False
        cnf=Cnf();p=selectors(cnf,a,sources,targets,3,0,4);force(cnf,p,sources,program);s=SatSolver(cnf)
        try:assert s.solve()==actual_acyclic,(program,actual_acyclic)
        finally:s.close()
