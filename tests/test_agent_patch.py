import pytest
from netx.application.service import Investigation


def open_case(tmp_path):
    old='module top(a,b,y,z);input a,b;output y,z;xor g(y,a,b);and h(z,a,b);endmodule'
    new='module top(a,b,y,z);input a,b;output y,z;wire n;not k(n,a);xor g(y,n,b);and h(z,n,b);endmodule'
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    app=Investigation(tmp_path/'workspace')
    sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
    return app,sid,call


def test_agent_proposed_primary_input_patch_is_only_accepted_after_actual_cec(tmp_path):
    app,sid,call=open_case(tmp_path)
    wrong='module top_eco(a,a_in);input a_in;output a;buf g(a,a_in);endmodule'
    staged=call('propose_patch',{'verilog':wrong})
    assert staged['status']=='candidate'
    assert call('status',{})['result']['has_artifact_candidate']
    bad=call('combine',{})
    assert bad['status']=='refuted' and bad['result']['artifact_application']['status']=='refuted'
    assert 'solution' not in app.ledger.get(sid)[2]
    good=wrong.replace('buf g','not g')
    assert call('propose_patch',{'verilog':good})['status']=='candidate'
    result=call('combine',{})
    assert result['status']=='proved',result
    assert result['result']['artifact_application']['status']=='proved'
    assert result['result']['patch_cost_audit']['cost']==1
    assert app.ledger.get(sid)[2]['solution']['artifact_sha256']==result['result']['artifact_application']['artifact_sha256']


@pytest.mark.parametrize('text',[
    'module top_eco(a);output a;initial $system("false");endmodule',
    'module top_eco(missing);output missing;assign missing=1\'b0;endmodule',
    'module top_eco(a,z);input z;output a;buf g(a,z);endmodule', # a -> z -> a loop
])
def test_invalid_proposal_cannot_replace_staged_candidate(tmp_path,text):
    app,sid,call=open_case(tmp_path)
    good='module top_eco(a,a_in);input a_in;output a;not g(a,a_in);endmodule'
    call('propose_patch',{'verilog':good})
    result=call('propose_patch',{'verilog':text})
    assert result['status']=='error',result
    assert app.ledger.get(sid)[2]['artifact_candidate']==good


def test_directed_input_comparison_is_observation_not_proof(tmp_path):
    _,_,call=open_case(tmp_path)
    result=call('compare_inputs',{'stimuli':[{'a':0,'b':1},{'a':1,'b':1}]})
    assert result['status']=='observed'
    rows=result['result']['rows']
    assert rows[0]['g1']==rows[0]['r1']=={'y':1,'z':0}
    assert rows[0]['r2']=={'y':0,'z':1}
    assert rows[1]['g1']=={'y':0,'z':1} and rows[1]['r2']=={'y':1,'z':0}
    for stimuli in [[{'a':2,'b':1}],[{'a':0}]]:
        assert call('compare_inputs',{'stimuli':stimuli})['status']=='error'
    from jsonschema.exceptions import ValidationError
    with pytest.raises(ValidationError):call('compare_inputs',{'stimuli':[]})
