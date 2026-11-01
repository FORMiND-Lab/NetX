from pathlib import Path
import itertools,copy,subprocess,sys,os,json
import numpy as np
import pytest
from benchmarks.author_runeco import build,translate,run,targets_from_patch
from netx.eco.iccad21 import Case2021
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.netlist import Word
from netx.circuit.sim import simulate


def case(tmp_path,gold,old=None):
    old=old or 'module top(a,b,y);input a,b;output y;xor(y,a,b);endmodule'
    for n,s in [('g1.v',old),('r1.v',old),('r2.v',gold)]:(tmp_path/n).write_text(s)
    return Case2021(str(tmp_path))


def bit(n,name):return next(b for b,nm in n.net_names.items() if nm==name)


def test_old_drivers_receive_changed_fanins_and_free_new_values_stay_separate(tmp_path):
    old='module top(a,b,c,y,z);input a,b,c;output y,z;wire x;xor(x,a,b);and(y,x,c);xor(z,x,a);endmodule'
    c=case(tmp_path,old,old);a,x=bit(c.g1,'a'),bit(c.g1,'x');p=build(c,[a,x])
    text=p['implementation'].replace(');',',t_0,t_1);',1).replace('input ','input t_0,t_1;\ninput ',1)
    n=parse_verilog_netlist(text);oldx=bit(n,'n_'+str(x));olda=bit(n,'n_'+str(a))
    n.out_words.extend([Word('oldx',[oldx],False),Word('olda',[olda],False)]);n.pos.extend([oldx,olda])
    for values in itertools.product(range(2),repeat=5):
        aa,bb,cc,newa,newx=values
        data={f'n_{bit(c.g1,name)}':value for name,value in [('a',aa),('b',bb),('c',cc)]};data.update(t_0=newa,t_1=newx)
        actual=simulate(n,{w.bits[0]:np.array([data[w.name]],dtype=np.uint64) for w in n.in_words},1)
        result={w.name:int(actual[w.bits[0]][0])&1 for w in n.out_words}
        assert result=={'po_0':newx&cc,'po_1':newx^newa,'oldx':newa^bb,'olda':aa}


@pytest.mark.parametrize('which',['output','primary','alias','dependent','constant'])
def test_real_author_runeco_patch_passes_both_complete_checkers(tmp_path,which):
    if which=='output':
        old='module top(a,b,y);input a,b;output y;xor(y,a,b);endmodule';gold=old.replace('xor(y','and(y');patch='module top_eco(y,a,b);input a,b;output y;and(y,a,b);endmodule'
    elif which=='primary':
        old='module top(a,b,y);input a,b;output y;and(y,a,b);endmodule';gold='module top(a,b,y);input a,b;output y;wire n;not(n,a);and(y,n,b);endmodule';patch='module top_eco(a,a_in);input a_in;output a;not(a,a_in);endmodule'
    elif which=='alias':
        old='module top(a,b,y);input a,b;output y;wire x;xor(x,a,b);assign y=x;endmodule';gold=old.replace('xor(x','and(x');patch='module top_eco(x,a,b);input a,b;output x;and(x,a,b);endmodule'
    elif which=='constant':
        old='module top(a,b,y);input a,b;output y;and(y,a,b);endmodule';gold='module top(a,b,y);input a,b;output y;buf(y,1\'b1);endmodule';patch='module top_eco(y);output y;buf(y,1\'b1);endmodule'
    else:
        old='module top(a,b,y);input a,b;output y;wire x;xor(x,a,b);and(y,x,b);endmodule';gold='module top(a,b,y);input a,b;output y;and(y,a,b);endmodule';patch='module top_eco(a,x,a_in,b);input a_in,b;output a,x;not(a,a_in);and(x,a_in,b);endmodule'
    c=case(tmp_path,gold,old);r=run(c,patch,tmp_path/'attempt',10,10)
    assert r['status']=='proved' and r['graph_proof']['status']==r['raw_proof']['status']=='proved',r


@pytest.mark.parametrize('bad',[[999],[],[0,0]])
def test_invalid_target_bindings_rejected(tmp_path,bad):
    c=case(tmp_path,'module top(a,b,y);input a,b;output y;and(y,a,b);endmodule')
    with pytest.raises(ValueError):build(c,bad)


@pytest.mark.parametrize('raw',[
    'module patch(t_1,n_0);input n_0;output t_1;buf(t_1,n_0);endmodule',
    'module patch(t_0,po_0);input po_0;output t_0;buf(t_0,po_0);endmodule',
    'module patch(t_0,n_999);input n_999;output t_0;buf(t_0,n_999);endmodule'])
def test_missing_target_or_nonphysical_divisor_cannot_be_translated(tmp_path,raw):
    c=case(tmp_path,'module top(a,b,y);input a,b;output y;and(y,a,b);endmodule');p=build(c,[bit(c.g1,'y')])
    with pytest.raises(ValueError):translate(c,raw,p)


def test_public_pi_mapping_uses_names_and_bit_order(tmp_path):
    old='module top(a,b,y);input [1:0] a;input b;output y;xor(y,a[0],a[1],b);endmodule'
    gold='module top(b,a,y);input b;input [1:0] a;output y;and(y,a[0],a[1],b);endmodule'
    c=case(tmp_path,gold,old);p=build(c,[bit(c.g1,'y')]);f=parse_verilog_netlist(p['implementation'],allow_undriven=True);g=parse_verilog_netlist(p['specification'])
    assert [w.name for w in f.in_words]==[w.name for w in g.in_words]


def test_wrong_incumbent_cannot_supply_a_cost_improvement_claim(tmp_path):
    c=case(tmp_path,'module top(a,b,y);input a,b;output y;and(y,a,b);endmodule')
    r=run(c,'module top_eco(y,a,b);input a,b;output y;xor(y,a,b);endmodule',tmp_path/'attempt',10,10)
    assert r['status']=='unknown' and not r['improved'] and not r['whole_artifact_proved']
    assert r['incumbent_proof']['graph']['status']=='refuted' and not (tmp_path/'attempt/abc.stdout').exists()


def test_cli_freezes_inputs_pins_tools_and_refuses_overwrite(tmp_path):
    case(tmp_path,'module top(a,b,y);input a,b;output y;and(y,a,b);endmodule')
    patch=tmp_path/'input-patch.v';patch.write_text('module top_eco(y,a,b);input a,b;output y;and(y,a,b);endmodule')
    root=Path(__file__).resolve().parents[1];out=tmp_path/'result'
    command=[sys.executable,'-m','benchmarks.author_runeco','--case',str(tmp_path),'--incumbent',str(patch),
             '--out',str(out),'--abc-timeout','10','--proof-timeout','10']
    env=dict(os.environ,PYTHONPATH=str(root))
    r=subprocess.run(command,cwd=root,env=env,capture_output=True,text=True,check=True)
    assert json.loads(r.stdout)['status']=='proved'
    plan=json.loads((out/'plan.json').read_text());result=json.loads((out/'result.json').read_text())
    assert plan['tools']['yosys-abc']['sha256'] and len(plan['input_sha256'])==4
    assert result['incumbent_proof']['raw_source']['status']=='proved'
    before=(out/'result.json').read_bytes()
    repeated=subprocess.run(command,cwd=root,env=env,capture_output=True,text=True)
    assert repeated.returncode!=0 and (out/'result.json').read_bytes()==before
