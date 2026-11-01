from itertools import product
import random
import pytest
from netx.circuit.verilog import parse_verilog_netlist
from netx.eco.cut_dag import Library,settings,emit
from netx.eco.cut_cycles import original_paths,cycle_clause,pair_cycles,new_orders,conditional_orders
from netx.sat.engine import Cnf,SatSolver


def setup():
    n=parse_verilog_netlist('module top(a,b,y);input a,b;output y;wire x,p;buf(x,a);buf(p,x);buf(y,p);endmodule')
    return n,{v:k for k,v in n.net_names.items()}


def test_necessary_path_clause_preserves_a_cycle_breaking_simultaneous_cut():
    n,b=setup();lib=Library();opts=[lib.describe(b['a'],('old',b['p'])),lib.describe(b['x'],('old',b['b']))];cnf=Cnf();cs,ss,_=settings(cnf,[o['target'] for o in opts],opts,lib);r=original_paths(cnf,n,list(ss),opts,cs,ss);sat=SatSolver(cnf)
    assert sat.solve([cs[0],-cs[1]]) is False
    assert sat.solve(cs) is True
    assert emit(n,opts,lib)[2]==2 and r['clauses']>=1


def test_old_source_endpoint_does_not_break_its_own_retained_driver_cycle():
    n,b=setup();lib=Library();opts=[lib.describe(b['a'],('old',b['x'])),lib.describe(b['x'],('old',b['b']))];cnf=Cnf();cs,ss,_=settings(cnf,[o['target'] for o in opts],opts,lib);original_paths(cnf,n,list(ss),opts,cs,ss);sat=SatSolver(cnf)
    assert sat.solve(cs) is False


def test_new_source_endpoint_can_break_the_original_path():
    n,b=setup();lib=Library();opts=[lib.describe(b['a'],('new',b['x'])),lib.describe(b['x'],('old',b['b']))];cnf=Cnf();cs,ss,_=settings(cnf,[o['target'] for o in opts],opts,lib);original_paths(cnf,n,list(ss),opts,cs,ss);sat=SatSolver(cnf)
    assert sat.solve([cs[0],-cs[1]]) is False
    assert sat.solve(cs) is True
    assert cycle_clause(n,opts,cs,ss)==(None,None)
    clause,_=cycle_clause(n,[opts[0]],[cs[0]],ss)
    assert set(clause)=={-cs[0],ss[b['x']]}


def test_seeded_all_selections_never_exclude_a_physically_acyclic_patch_and_cycles_are_exact():
    rng=random.Random(6071)
    for trial in range(24):
        names=['a','b','c'];gates=[]
        for i in range(5):
            x,y=rng.sample(names,2);out='x'+str(i);gates.append(rng.choice(['and','or','xor'])+'('+','.join([out,x,y])+');');names.append(out)
        n=parse_verilog_netlist('module top(a,b,c,x4);input a,b,c;output x4;wire '+','.join(names[3:-1])+';'+''.join(gates)+'endmodule');b={v:k for k,v in n.net_names.items()};lib=Library();ts=rng.sample(names,4)
        opts=[lib.describe(b[t],(rng.choice(['old','new']),b[rng.choice(names)])) for t in ts]
        cnf=Cnf();cs,ss,_=settings(cnf,[o['target'] for o in opts],opts,lib);original_paths(cnf,n,list(ss),opts,cs,ss);pair_cycles(cnf,opts,cs);new_orders(cnf,list(ss),opts,cs,ss);ordering=conditional_orders(cnf,n,list(ss),opts,cs,ss);assert ordering['edges_total']==ordering['edges_encoded'];solver=SatSolver(cnf)
        valid_masks=[];cycles=[]
        for mask in product([False,True],repeat=4):
            chosen=[o for o,on in zip(opts,mask) if on];ids=[c for c,on in zip(cs,mask) if on];clause,cycle=cycle_clause(n,chosen,ids,ss)
            try:
                if chosen:emit(n,chosen,lib)
                valid=True
            except ValueError as exc:assert 'cycl' in str(exc).lower();valid=False
            assert (cycle is None) is valid,(trial,mask,opts)
            assert solver.solve([c if on else -c for c,on in zip(cs,mask)]) is valid,(trial,mask,opts)
            if valid:
                assert solver.solve([c if on else -c for c,on in zip(cs,mask)]) is True;valid_masks.append(mask)
            else:cycles.append((mask,clause))
        # Learned clauses must preserve every valid extension, including cuts
        # at actual/new endpoints, and must reject the current cyclic program.
        for mask,clause in cycles:
            solver.add_clause(clause)
            assert solver.solve([c if on else -c for c,on in zip(cs,mask)]) is False
        for mask in valid_masks:assert solver.solve([c if on else -c for c,on in zip(cs,mask)]) is True


def test_unary_new_orders_block_three_cycle_and_preserve_all_acyclic_choices():
    n,b=setup();lib=Library();opts=[lib.describe(b['a'],('new',b['x'])),lib.describe(b['x'],('new',b['p'])),lib.describe(b['p'],('new',b['a']))];cnf=Cnf();cs,ss,_=settings(cnf,[o['target'] for o in opts],opts,lib);stats=new_orders(cnf,list(ss),opts,cs,ss);ordering=conditional_orders(cnf,n,list(ss),opts,cs,ss);assert ordering['edges_total']==ordering['edges_encoded'];solver=SatSolver(cnf)
    assert stats['edges_encoded']==3
    assert solver.solve(cs) is False
    # Ranking only direct selected references is a necessary constraint. Other
    # selections may still have an old-driver cycle, rejected by cycle_clause.
    for mask in product([False,True],repeat=3):
        chosen=[o for o,on in zip(opts,mask) if on];ids=[c for c,on in zip(cs,mask) if on]
        if cycle_clause(n,chosen,ids,ss)[0] is None:assert solver.solve([c if on else -c for c,on in zip(cs,mask)]) is True
