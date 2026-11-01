from itertools import product
import random
import pytest
from netx.eco.cut_dag import Library,truth_template,operation,neg,totalizer,settings,encode,emit
from netx.eco.constant_repair import _values
from netx.circuit.verilog import parse_verilog_netlist
from netx.sat.engine import Cnf,SatSolver
from netx.domain.patch_cost import eco_patch_cost


def value(expr,inputs):
    if expr[0]=='var':return inputs[expr[1]]
    if expr[0]=='const':return expr[1]
    args=[value(e,inputs) for e in expr[1:]]
    return int(not args[0]) if expr[0]=='not' else int(all(args)) if expr[0]=='and' else int(any(args)) if expr[0]=='or' else sum(args)%2


@pytest.mark.parametrize('k',[0,1,2,3])
def test_every_small_truth_table_template_replays_all_independent_assignments(k):
    for table in range(1<<(1<<k)):
        expr=truth_template(table,k)
        assert sum(value(expr,[(v>>i)&1 for i in range(k)])<<v for v in range(1<<k))==table


def test_seeded_four_leaf_tables_and_all_primitive_phases_replay_exactly():
    rng=random.Random(1453);tables={rng.randrange(65536) for _ in range(256)}
    for phase in range(16):
        for kind in ['and','or','xor']:
            t=sum(value(operation(kind,[neg(('var',i)) if phase>>i&1 else ('var',i) for i in range(4)]),[(v>>i)&1 for i in range(4)])<<v for v in range(16));tables|={t,t^65535}
    for table in tables:
        expr=truth_template(table,4);assert sum(value(expr,[(v>>i)&1 for i in range(4)])<<v for v in range(16))==table


def circuit():return parse_verilog_netlist('module top(a,b,c,y,q);input a,b,c;output y,q;buf(y,a);buf(q,b);endmodule')


def test_hash_cons_shared_logic_has_exact_global_cost_not_sum_of_option_costs():
    nl=circuit();bits={v:k for k,v in nl.net_names.items()};lib=Library();a,b,c=[('old',bits[n]) for n in ['a','b','c']]
    shared=lib.gate('xor',[a,b]);one=lib.gate('and',[shared,c]);two=lib.gate('or',[shared,c]);opts=[lib.describe(bits['y'],one),lib.describe(bits['q'],two)]
    assert lib.gate('xor',[b,a])==shared
    text,_,cost=emit(nl,opts,lib)
    assert cost==6==eco_patch_cost(text)['cost']
    assert cost<sum(lib.cost([o]) for o in opts)


def test_reconvergent_constants_and_complements_reduce_before_cost_encoding():
    lib=Library();a=('old',17);na=lib.invert(a)
    assert lib.gate('and',[a,na])==('const',0)
    assert lib.gate('or',[a,na])==('const',1)
    assert lib.gate('xor',[a,a,('const',1)])==('const',1)
    assert lib.gate('and',[a,('const',1)])==a
    assert lib.invert(na)==a


def test_forward_totalizer_bound_is_exact_for_every_weighted_assignment():
    for weights in [(1,1,1,1),(2,3,1),(4,1,2),(1,)]:
        cnf=Cnf();xs=[cnf.new_var() for _ in weights];flags=totalizer(cnf,[v for v,w in zip(xs,weights) for _ in range(w)],5);solver=SatSolver(cnf)
        for mask in product([False,True],repeat=len(weights)):
            literals=[v if on else -v for v,on in zip(xs,mask)]
            for bound in range(len(flags)):
                assert solver.solve(literals+[-flags[bound]]) is (sum(w for w,on in zip(weights,mask) if on)<=bound)


def test_feature_cost_bounds_match_actual_emission_for_every_selection():
    nl=circuit();bits={v:k for k,v in nl.net_names.items()};lib=Library();a,b,c=[('old',bits[n]) for n in ['a','b','c']]
    shared=lib.gate('xor',[a,b]);opts=[lib.describe(bits['y'],lib.gate('and',[shared,c])),lib.describe(bits['q'],lib.gate('or',[shared,lib.invert(c)]))]
    cnf=Cnf();choices,selected,bounds=settings(cnf,[o['target'] for o in opts],opts,lib,2,8);solver=SatSolver(cnf)
    for mask in product([False,True],repeat=2):
        chosen=[o for o,on in zip(opts,mask) if on];cost=emit(nl,chosen,lib)[2] if chosen else 0
        for bound,assumption in bounds.items():
            literals=[v if on else -v for v,on in zip(choices,mask)]+([assumption] if assumption else [])
            assert solver.solve(literals) is (cost<=bound)


def test_programmed_dag_matches_actual_emitted_patch_with_repaired_old_fanins():
    n=parse_verilog_netlist('module top(a,b,c,y,q);input a,b,c;output y,q;wire x;xor(x,a,b);and(y,x,c);buf(q,a);endmodule');bits={v:k for k,v in n.net_names.items()};lib=Library()
    opts=[lib.describe(bits['a'],('old',bits['b'])),lib.describe(bits['q'],('old',bits['a'])),lib.describe(bits['y'],lib.gate('or',[('old',bits['x']),('old',bits['c'])]))]
    _,actual,_=emit(n,opts,lib)
    for inputs in product([0,1],repeat=3):
        cnf=Cnf();choices,selected,_=settings(cnf,[o['target'] for o in opts],opts,lib);pi={}
        for name,v in zip(['a','b','c'],inputs):z=cnf.new_var();cnf.set_const(z,bool(v));pi[bits[name]]=z
        programmed=encode(cnf,n,[o['target'] for o in opts],opts,lib,choices,selected,pi);solver=SatSolver(cnf);assert solver.solve(choices)
        observed=_values(actual,dict(zip(['a','b','c'],inputs)))
        for w in n.out_words:assert int(solver.value(programmed[w.bits[0]]))==observed[w.name][0]


def test_closed_copy_requires_every_structural_frontier_to_be_bound():
    n=parse_verilog_netlist('module top(a,b,c,y);input a,b,c;output y;wire x;xor(x,a,b);and(y,x,c);endmodule');bits={v:k for k,v in n.net_names.items()};lib=Library()
    with pytest.raises(ValueError,match='structurally closed'):lib.closed_copy(n,bits['y'],{bits['a']:('old',11)})
    root=lib.closed_copy(n,bits['y'],{bits[n]:('old',i) for i,n in enumerate(['a','b','c'])})
    assert lib.describe(20,root)['inputs']==[0,1,2]


def test_bounded_truth_and_dag_nodes_fail_explicitly():
    with pytest.raises(ValueError):truth_template(65536,4)
    with pytest.raises(ValueError):truth_template(0,5)
    lib=Library(0)
    with pytest.raises(ValueError,match='node bound'):lib.gate('and',[('old',1),('old',2)])


def test_new_output_and_old_driver_cost_features_and_actual_names_are_distinct():
    n=circuit();b={v:k for k,v in n.net_names.items()};lib=Library();opts=[lib.describe(b['y'],('old',b['a'])),lib.describe(b['q'],lib.gate('xor',[('new',b['y']),('old',b['y'])]))]
    text,_,cost=emit(n,opts,lib);assert 'y_in' in text and cost==3
    cnf=Cnf();cs,ss,bounds=settings(cnf,[o['target'] for o in opts],opts,lib,2,8);solver=SatSolver(cnf)
    for mask in product([False,True],repeat=2):
        chosen=[o for o,on in zip(opts,mask) if on];actual_cost=emit(n,chosen,lib)[2] if chosen else 0
        for bound,assumption in bounds.items():assert solver.solve([c if on else -c for c,on in zip(cs,mask)]+([assumption] if assumption else [])) is (actual_cost<=bound)


def test_programmed_new_reference_uses_actual_value_while_old_ref_keeps_original_driver():
    n=circuit();b={v:k for k,v in n.net_names.items()};lib=Library();opts=[lib.describe(b['y'],lib.invert(('old',b['a']))),lib.describe(b['q'],lib.gate('xor',[('new',b['y']),('old',b['y'])]))]
    _,patched,_=emit(n,opts,lib)
    for a in [0,1]:
        cnf=Cnf();cs,ss,_=settings(cnf,[o['target'] for o in opts],opts,lib);pi={}
        for w in n.in_words:z=cnf.new_var();cnf.set_const(z,bool(a));pi[w.bits[0]]=z
        actual=encode(cnf,n,[o['target'] for o in opts],opts,lib,cs,ss,pi);solver=SatSolver(cnf);assert solver.solve(cs)
        assert solver.value(actual[b['q']]) is True and _values(patched,{'a':a,'b':a,'c':a})['q'][0]==1
