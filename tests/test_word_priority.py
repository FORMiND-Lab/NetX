import pytest
from netx.eco.word_priority import propose as priority,observe
from netx.eco.word_rewire import propose as word_propose
from netx.eco.word_graph_probe import probe
from netx.circuit.verilog import parse_verilog_netlist
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case


def ordered_encoder(order,word='tokens',out='zq'):
    width=len(order);k=(width-1).bit_length();body=[];wires=[]
    for rank,i in enumerate(order):
        h='h'+str(i);wires.append(h)
        if rank:
            p='p'+str(i);v='v'+str(i);wires.extend([p,v]);body += ['or('+p+','+','.join(word+f'[{j}]' for j in order[:rank])+');','not('+v+','+p+');','and('+h+','+word+f'[{i}],'+v+');']
        else:body.append('buf('+h+','+word+f'[{i}]);')
    for bit in range(k):body.append('or('+out+f'[{bit}],'+','.join('h'+str(i) for i in range(width) if i>>bit&1)+');')
    body.append('or(ok,'+','.join(word+f'[{i}]' for i in range(width))+');')
    return f'module top({word},{out},ok);input [{width-1}:0] {word};output [{k-1}:0] {out};output ok;wire '+','.join(wires)+';'+''.join(body)+'endmodule'


def test_arbitrary_priority_orders_are_observed_without_port_name_or_index_templates(tmp_path):
    left=[2,6,1,5,7,0,3,4];right=[7,3,0,5,2,4,6,1];c=case(tmp_path,ordered_encoder(left,'renamed','result'),ordered_encoder(right,'renamed','result'))
    candidates,metadata=priority(c.g1,c.r2);assert candidates
    p=next(p for p in candidates if not p['words']['renamed']['complement']);perm=p['words']['renamed']['permutation']
    expected=list(range(8))
    for dst,src in zip(left,right):expected[dst]=src
    assert perm==expected
    fact=next(o for o in metadata['observations'] if o['g1']['active']==o['r2']['active']==1)
    assert fact['g1']['priority_order']==left and fact['r2']['priority_order']==right and fact['g1']['pair_count']==28


def test_nonstandard_local_priority_order_yields_small_completely_proved_word_patch(tmp_path):
    c=case(tmp_path,ordered_encoder([4,5,6,7,0,1,2,3]),ordered_encoder(list(reversed(range(8)))))
    r=word_propose(c,budget_s=15.,max_profiles=32,patterns_count=512);assert r['status']=='candidate',r
    good=[p for p in r['candidates'] if prove(c,p['patch_v'],5.)['status']=='proved'];assert good and min(p['cost'] for p in good)<=13,r
    assert any(p['input_profile']['label']=='observed-priority-order' for p in good)
    assert all(not p['whole_artifact_proved'] for p in r['candidates'])


def test_nonpriority_impulse_responses_are_not_silently_lifted_to_a_priority_word():
    n=parse_verilog_netlist('module top(bus,y);input [3:0] bus;output y;xor(y,bus[0],bus[1],bus[2],bus[3]);endmodule')
    assert observe(n,n.in_words[0],1,0) is None


def test_parsed_graph_probe_replays_counterexamples_and_never_admits_raw_artifacts():
    a=parse_verilog_netlist('module top(a,b,y);input a,b;output y;and(y,a,b);endmodule');b=parse_verilog_netlist('module top(a,b,y);input a,b;output y;xor(y,a,b);endmodule')
    positive=probe(a,a);negative=probe(a,b)
    assert positive['status']=='proved' and negative['status']=='refuted' and negative['counterexample_replayed']
    assert not positive['proof_admission'] and not negative['proof_admission']
    with pytest.raises(ValueError,match='interface mismatch'):probe(a,parse_verilog_netlist('module top(a,b,z);input a,b;output z;and(z,a,b);endmodule'))


def test_unknown_bounded_query_stays_unknown(monkeypatch):
    monkeypatch.setattr('netx.eco.word_graph_probe.SatSolver.solve',lambda *a,**kw:None)
    n=parse_verilog_netlist('module top(a,y);input a;output y;buf(y,a);endmodule');r=probe(n,n)
    assert r['status']=='unknown' and not r['proof_admission'] and r['counterexample'] is None


def test_counterexample_refinement_recovers_from_deliberately_weak_initial_patterns(tmp_path,monkeypatch):
    from netx.domain.identity import digest
    old='module top(a,b,y);input a,b;output y;and(y,a,b);endmodule';c=case(tmp_path,old,old.replace('and(','xor('))
    def weak(words,count,seed=48071):
        rows=[{w.name:0 for w in words} for _ in range(count)];return rows,{'patterns':count,'assignments_sha256':digest(rows),'scope':'deliberately incomplete test sample'}
    monkeypatch.setattr('netx.eco.word_rewire.patterns',weak)
    r=word_propose(c,budget_s=10.,patterns_count=128,max_profiles=16,max_refinements=2)
    assert r['status']=='candidate' and r['counterexamples'] and r['graph_checks'],r
    assert any(g['status']=='refuted' and g['counterexample_replayed'] for g in r['graph_checks'])
    assert r['candidates'][0]['parsed_graph_check']['status']=='proved' and prove(c,r['candidates'][0]['patch_v'],5.)['status']=='proved'
    assert not r['proof_admission'] and not r['candidates'][0]['whole_artifact_proved']
    from netx.eco.cut_dag import Library,emit
    from netx.eco.constant_repair import _values
    lib=Library();lib.nodes=[None]*(max(map(int,r['nodes']),default=-1)+1)
    for n,(kind,args) in r['nodes'].items():lib.nodes[int(n)]=(kind,tuple(tuple(a) for a in args))
    for candidate in r['candidates']:
        _,actual,_=emit(c.g1,candidate['repairs'],lib)
        assert all(_values(actual,v)==_values(c.r2,v) for v in r['counterexamples'])
