import pytest
from types import SimpleNamespace
from netx.circuit.verilog import parse_verilog_netlist
from netx.eco.target_rank import rank
from netx.application.service import Investigation


def case(old,new):
    return SimpleNamespace(g1=parse_verilog_netlist(old),r2=parse_verilog_netlist(new))


def app_case(tmp_path,old,new):
    for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/n).write_text(text)
    app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
    return call


SHARED='module top(a,b,c,y,z);input a,b,c;output y,z;wire t;and g(t,a,b);xor h(y,t,c);and j(z,t,c);endmodule'


def test_shared_gate_hypothesis_proves_actual_patch_and_typed_schema(tmp_path):
    from netx.application.registry import validate
    from jsonschema import ValidationError
    new=SHARED.replace('and g(t,a,b)','or g(t,a,b)');call=app_case(tmp_path,SHARED,new)
    validate('eco2021','rank_targets',{'logic_pool':4})
    with pytest.raises(ValidationError):validate('eco2021','rank_targets',{'logic_pool':'4'})
    r=call('rank_targets',{'patterns':128,'logic_pool':4});assert r['status']=='candidate'
    row=next(x for x in r['result']['targets'] if x['name']=='t')
    h=next(x for x in row['logic_hypotheses'] if x['kind']=='or')
    assert {x['signal'] for x in h['inputs']}=={'a','b'} and h['cost_estimate']==3
    assert row['logic_search']['signals_considered']==3
    assert call('propose_patch',{'verilog':h['patch_verilog']})['status']=='candidate'
    final=call('combine',{'abc_timeout':5});assert final['status']=='proved',final
    assert final['result']['artifact_application']['raw_source']['status']=='proved'


def test_primary_input_logic_uses_original_value_and_excludes_descendants(tmp_path):
    old='module top(a,b,c,d,y,z);input a,b,c,d;output y,z;and g(y,a,c);xor h(z,a,d);endmodule'
    new='module top(a,b,c,d,y,z);input a,b,c,d;output y,z;wire t;xor f(t,a,b);and g(y,t,c);xor h(z,t,d);endmodule'
    call=app_case(tmp_path,old,new);r=call('rank_targets',{'patterns':128,'logic_pool':4,'include_inputs':True})
    row=next(x for x in r['result']['targets'] if x['name']=='a')
    h=next(x for x in row['logic_hypotheses'] if x['kind']=='xor' and {i['signal'] for i in x['inputs']}=={'a_in','b'})
    assert any(x['old_input_value'] for x in h['inputs'])
    assert all(i['signal'] not in {'a','y','z'} for h in row['logic_hypotheses'] for i in h['inputs'])
    assert call('propose_patch',{'verilog':h['patch_verilog']})['status']=='candidate'
    final=call('combine',{'abc_timeout':5});assert final['status']=='proved',final
    assert final['result']['artifact_application']['raw_source']['status']=='proved'


def test_inverted_escaped_support_names_and_internal_name_collisions(tmp_path):
    old='module top(a,y,z);input [1:0] a;output y,z;wire __netx_logic_0,t;buf p(__netx_logic_0,a[0]);and g(t,__netx_logic_0,a[1]);buf h(y,t);not j(z,t);endmodule'
    new=old.replace('and g(t,__netx_logic_0,a[1])','wire n;not q(n,__netx_logic_0);and g(t,n,a[1])')
    call=app_case(tmp_path,old,new);r=call('rank_targets',{'patterns':128,'logic_pool':4})
    h=next(h for x in r['result']['targets'] if x['name']=='t' for h in x['logic_hypotheses'] if h['kind']=='and' and any(i['inverted'] and i['signal']=='__netx_logic_0' for i in h['inputs']))
    assert '\\a[1] ' in h['patch_verilog'] and '__netx_logic_0_' in h['patch_verilog']
    assert call('propose_patch',{'verilog':h['patch_verilog']})['status']=='candidate'
    final=call('combine',{'abc_timeout':5});assert final['status']=='proved',final


def test_sampled_hypothesis_fails_on_unsampled_rare_condition(tmp_path):
    old="module top(a,b,x,y,z);input a,b;input [19:0] x;output y,z;wire t;and g(t,a,b);buf h(y,t);not j(z,t);endmodule"
    literals=[f'x[{i}]' if (0x55555>>i)&1 else f'n{i}' for i in range(20)]
    inversions=''.join(f'not i{i}(n{i},x[{i}]);' for i in range(20) if not (0x55555>>i)&1)
    new='module top(a,b,x,y,z);input a,b;input [19:0] x;output y,z;wire t,base,rare,'+','.join(f'n{i}' for i in range(20) if not (0x55555>>i)&1)+';'+inversions+'and r(rare,'+ ','.join(literals)+');or u(base,a,b);xor g(t,base,rare);buf h(y,t);not j(z,t);endmodule'
    call=app_case(tmp_path,old,new);r=call('rank_targets',{'patterns':512,'logic_pool':4})
    h=next(h for x in r['result']['targets'] if x['name']=='t' for h in x['logic_hypotheses'] if h['kind']=='or' and {i['signal'] for i in h['inputs']}=={'a','b'})
    assert r['status']=='candidate'
    assert call('propose_patch',{'verilog':h['patch_verilog']})['status']=='candidate'
    final=call('combine',{'abc_timeout':5});assert final['status']=='refuted',final


def test_logic_pool_is_bounded_opt_in_and_respects_multi_target_infeasibility():
    c=case(SHARED,SHARED.replace('and g(t,a,b)','or g(t,a,b)'))
    default=rank(c,patterns=128);assert default['logic_pool_limit']==0 and all(not r['logic_hypotheses'] for r in default['targets'])
    for invalid in [True,-1,33,'4']:
        with pytest.raises(ValueError):rank(c,logic_pool=invalid)
    row=next(r for r in rank(c,patterns=128,logic_pool=2)['targets'] if r['name']=='t')
    assert row['logic_search']['signals_considered']==2 and row['logic_search']['pool_truncated']
    old='module top(a,b,y,z);input a,b;output y,z;buf g(y,a);buf h(z,b);endmodule'
    new=old.replace('buf g(y,a)','not g(y,a)').replace('buf h(z,b)','not h(z,b)')
    r=rank(case(old,new),patterns=128,logic_pool=4,include_inputs=True)
    assert r['eligible_single_targets']==0 and r['targets']==[]
