from pathlib import Path
from itertools import permutations,product
from types import SimpleNamespace
import asyncio,copy,hashlib,json,os,random,subprocess,sys
import pytest
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.netlist import Gate
from netx.eco.iccad21 import Case2021
from netx.eco.npn_rewire import (mask,canonical,alignments,transform,enumerate_cuts,_emit,propose)
from netx.providers.eco_proof import prove


def tt(k,fn):return sum(int(fn(*[(v>>i)&1 for i in range(k)]))<<v for v in range(1<<k))


@pytest.mark.parametrize('k,count',[(0,1),(1,2),(2,4),(3,14)])
def test_complete_small_npn_class_counts(k,count):
    assert len({canonical(t,k) for t in range(1<<(1<<k))})==count


def test_four_variable_alignment_certificates_replay_every_assignment():
    left=tt(4,lambda a,b,c,d:(a and b) or ((not a) and (c^d)))
    for perm in permutations(range(4)):
        for phase in range(16):
            right=transform(left,perm,phase)^mask(4)
            assert canonical(left,4)==canonical(right,4)
            matches=alignments(left,right,4);assert matches
            p,neg,out=matches[-1]
            for values in product(range(2),repeat=4):
                original=[values[p[i]]^((neg>>i)&1) for i in range(4)]
                lv=(left>>sum(x<<i for i,x in enumerate(original)))&1
                rv=(right>>sum(x<<i for i,x in enumerate(values)))&1
                assert lv^out==rv


@pytest.mark.parametrize('kind',['and','nand','or','nor','xor','xnor'])
def test_exact_four_leaf_primitive_cuts(kind):
    n=parse_verilog_netlist(f'module top(a,b,c,d,y);input a,b,c,d;output y;{kind}(y,a,b,c,d);endmodule')
    cuts,stats=enumerate_cuts(n,12);by_name={v:k for k,v in n.net_names.items()};leaves=tuple(sorted(by_name[x] for x in ['a','b','c','d']))
    r=next(c for c in cuts[n.pos[0]] if c.leaves==leaves)
    def function(*values):
        v=all(values) if kind in ('and','nand') else any(values) if kind in ('or','nor') else sum(values)%2
        return not v if kind in ('nand','nor','xnor') else v
    assert r.table==tt(4,function) and stats['work']>0


def test_reconvergent_repeated_leaf_can_reduce_to_a_real_constant():
    n=parse_verilog_netlist('module top(a,y);input a;output y;wire x;xor(x,a,a);buf(y,x);endmodule')
    cuts,_=enumerate_cuts(n)
    assert any(c.leaves==() and c.table==0 for c in cuts[n.pos[0]])


def test_dead_gates_and_unsorted_multi_level_cones_are_enumerated():
    n=parse_verilog_netlist('module top(a,b,c,y);input a,b,c;output y;wire x,dead;and(y,x,c);xor(x,a,b);or(dead,a,c);endmodule')
    cuts,_=enumerate_cuts(n);names={v:k for k,v in n.net_names.items()}
    assert names['dead'] in cuts
    leaves=tuple(sorted(names[x] for x in ['a','b','c']))
    def function(*values):
        assigned=dict(zip(leaves,values));return (assigned[names['a']]^assigned[names['b']])&assigned[names['c']]
    assert next(c for c in cuts[n.pos[0]] if c.leaves==leaves).table==tt(3,function)


def case(tmp_path,old,new):
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    return Case2021(str(tmp_path))


MUX_A='module top(a,b,c,y);input a,b,c;output y;wire na,x,z;not(na,a);and(x,a,b);and(z,na,c);or(y,x,z);endmodule'
MUX_B='module top(a,b,c,y);input a,b,c;output y;wire nb,x,z;not(nb,b);and(x,b,a);and(z,nb,c);or(y,x,z);endmodule'


def test_npn_primary_input_permutation_reuses_existing_mux_structure(tmp_path):
    c=case(tmp_path,MUX_A,MUX_B);r=propose(c,budget_s=20.,beam=8,depth=8)
    assert r['status']=='candidate' and not r['proof_admission'],r
    positives=[p for p in r['candidates'] if p['cost']<=2 and prove(c,p['patch_v'],5.)['status']=='proved']
    assert positives,r
    assert all(p['status']=='candidate' and not p['whole_artifact_proved'] for p in r['candidates'])


def test_originally_equal_output_stays_in_the_complete_output_obligation(tmp_path):
    old=MUX_A.replace('c,y);','c,y,q);').replace('output y;','output y,q;buf(q,a);')
    new=MUX_B.replace('c,y);','c,y,q);').replace('output y;','output y,q;buf(q,a);')
    c=case(tmp_path,old,new);r=propose(c,budget_s=20.,beam=8,depth=8)
    good=[p for p in r['candidates'] if p['cost']<=3 and prove(c,p['patch_v'],5.)['status']=='proved']
    assert good,r


def test_copy_frontier_ignores_raw_equivalence_that_rewiring_invalidates(tmp_path):
    text='module top(a,b,y);input a,b;output y;wire x;xor(x,a,b);not(y,x);endmodule'
    c=case(tmp_path,text,text);an={name:bit for bit,name in c.g1.net_names.items()};bn={name:bit for bit,name in c.r2.net_names.items()}
    anchors={bn[name]:(an[name],False) for name in ['a','b','x']}
    plan={an['a']:('old',an['b'],0),an['y']:('copy',bn['y'],0)}
    patch,cost=_emit(c.g1,c.r2,anchors,plan)
    assert prove(c,patch,5.)['status']=='proved' and cost>0


def test_rewire_and_reuse_an_originally_dead_npn_equivalent_mux(tmp_path):
    old='module top(a,b,c,y);input a,b,c;output y;wire na,x,z,unused;not(na,a);and(x,a,b);and(z,na,c);or(unused,x,z);and(y,a,b);endmodule'
    c=case(tmp_path,old,MUX_B)
    r=propose(c,budget_s=20.,beam=8,depth=8,donor_cap=8)
    good=[p for p in r['candidates'] if p['cost']<=3 and prove(c,p['patch_v'],5.)['status']=='proved']
    assert good and r['statistics']['donors_considered']>0,r


def test_new_patch_outputs_are_distinct_from_old_driver_imports(tmp_path):
    c=case(tmp_path,MUX_A,MUX_B);names={name:bit for bit,name in c.g1.net_names.items()}
    with pytest.raises(ValueError):
        _emit(c.g1,c.r2,{}, {names['a']:('new',names['b'],0),names['b']:('new',names['a'],0)})
    with pytest.raises(ValueError,match='not a selected patch output'):
        _emit(c.g1,c.r2,{}, {names['a']:('new',names['b'],0)})


@pytest.mark.parametrize('changes',[{'cut_cap':1},{'beam':0},{'depth':33},{'max_pairs':0},{'budget_s':float('inf')},{'budget_s':True}])
def test_invalid_search_limits_rejected(tmp_path,changes):
    c=case(tmp_path,MUX_A,MUX_B)
    with pytest.raises(ValueError):propose(c,**changes)


def test_corrupt_cyclic_graph_never_becomes_a_free_input(tmp_path):
    c=case(tmp_path,MUX_A,MUX_B);y=c.g1.pos[0];c.g1.gates.append(Gate('not',c.g1.pis[0],(y,)))
    r=propose(c,budget_s=1.)
    assert r['status']=='unknown' and not r['candidates']


def open_app(tmp_path):
    from netx.application.service import Investigation
    case(tmp_path,MUX_A,MUX_B);app=Investigation(tmp_path/'db')
    sid=app.open({'path':str(tmp_path/'g1.v'),'task':'eco2021','golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')})['session_id']
    return app,sid


def test_application_proposals_do_not_stage_or_admit_selected_patch(tmp_path):
    app,sid=open_app(tmp_path);before=copy.deepcopy(app.ledger.get(sid)[2])
    response=app.call({'session_id':sid,'operation':'propose_npn','arguments':{'budget_s':10.,'beam':8,'depth':8},'timeout':30.})
    assert response['status']=='candidate' and app.ledger.get(sid)[2]==before
    record=app.ledger.evidence(response['evidence_id']);assert not record['result']['proof_admission']
    c=Case2021(str(tmp_path));chosen=next(p for p in record['result']['candidates'] if p['cost']<=2 and prove(c,p['patch_v'],5.)['status']=='proved')
    app.call({'session_id':sid,'operation':'propose_patch','arguments':{'verilog':chosen['patch_v']},'timeout':30.})
    result=app.call({'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.})
    assert result['status']=='proved',result
    saved=app.ledger.evidence(result['evidence_id'])['result']
    assert saved['artifact_application']['raw_source']['status']=='proved'
    assert hashlib.sha256(saved['patch_v'].encode()).hexdigest()==saved['artifact_application']['artifact_sha256']


def test_cli_and_stdio_mcp_use_same_npn_candidate_provider(tmp_path):
    app,sid=open_app(tmp_path);root=Path(__file__).resolve().parents[1];env=dict(os.environ,PYTHONPATH=str(root));before=copy.deepcopy(app.ledger.get(sid)[2])
    command=[sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_npn',
             '--args',json.dumps({'budget_s':10.,'beam':8,'depth':8}),'--timeout','30']
    result=subprocess.run(command,cwd=root,env=env,capture_output=True,text=True,check=True)
    value=json.loads(result.stdout);assert value['status']=='candidate'
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                r=await client.call_tool('invoke',{'session_id':sid,'operation':'propose_npn',
                    'arguments':{'budget_s':10.,'beam':8,'depth':8},'timeout':30.})
                return r.structuredContent or json.loads(r.content[0].text)
    mcp=asyncio.run(run());assert mcp['status']=='candidate'
    a=app.ledger.evidence(value['evidence_id']);b=app.ledger.evidence(mcp['evidence_id'])
    assert [r['artifact_sha256'] for r in a['result']['candidates']]==[r['artifact_sha256'] for r in b['result']['candidates']]
    assert app.ledger.get(sid)[2]==before
