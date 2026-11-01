import json
import pytest
from benchmarks.gpt_agent import configuration,public_input,trajectory
from benchmarks.bound_mcp import available


def test_public_hash_gate_and_isolated_configuration(tmp_path,monkeypatch):
    path,row=public_input('reverse','test14')
    assert row['official_member'] and path.name=='test14'
    with pytest.raises(ValueError):public_input('reverse','../test14')
    monkeypatch.setenv('NETX_ARISCA','/example/arisca')
    config=configuration(tmp_path,tmp_path/'out','sid',123,'high','atomic')
    assert not config['features.shell_tool'] and not config['features.apps']
    assert config['mcp_servers.netx.env']['NETX_EVAL_SESSION']=='sid'
    assert config['mcp_servers.netx.tools.invoke.approval_mode']=='approve'
    assert config['mcp_servers.netx.env']['NETX_ARISCA']=='/example/arisca'


def test_policy_and_trajectory(tmp_path):
    class App:
        def operations(self,sid):return {k:{} for k in ('recover','recover_arithmetic','solve','rectify_all','replace','alias_candidates','check','finalize')}
    assert set(available(App(),'x','atomic'))=={'check','finalize'}
    assert set(available(App(),'x','mixed'))=={'check','replace','alias_candidates','finalize'}
    path=tmp_path/'events.jsonl'
    events=[{'type':'item.completed','item':{'type':'mcp_tool_call','server':'netx','tool':'invoke','status':'completed'}},
            {'type':'item.completed','item':{'type':'command_execution'}},
            {'type':'turn.completed','usage':{'input_tokens':10,'output_tokens':2}}]
    path.write_text('\n'.join(json.dumps(e) for e in events)+'\n{"type":')
    result=trajectory(path)
    assert result['usage']['input_tokens']==10 and result['policy_violations']==['command_execution']


def test_client_failure_is_not_an_algorithm_unknown_or_a_lost_proof():
    from benchmarks.gpt_agent import run_status
    assert run_status([],False,1,[], 'observed')=='infrastructure-error'
    assert run_status([],False,0,[{'type':'turn.failed'}], 'observed')=='infrastructure-error'
    assert run_status([],True,-15,[], 'observed')=='unknown'
    assert run_status([],False,0,[], 'observed')=='unknown'
    assert run_status([{'status':'proved'}],False,1,[], 'observed')=='proved'


def test_retry_diagnostics_are_not_tool_policy_violations(tmp_path):
    events=[{'type':'error','message':'Reconnecting...'},
            {'type':'item.completed','item':{'type':'error','message':'request timed out'}},
            {'type':'item.completed','item':{'type':'mcp_tool_call','server':'netx','tool':'invoke','status':'completed'}},
            {'type':'turn.completed','usage':{'input_tokens':10}},
            {'type':'item.completed','item':{'type':'command_execution'}},
            {'type':'item.completed','item':{'type':'mcp_tool_call','server':'other','tool':'execute'}}]
    path=tmp_path/'events.jsonl';path.write_text('\n'.join(json.dumps(e) for e in events))
    result=trajectory(path)
    assert len(result['client_diagnostics'])==2
    assert result['policy_violations']==['command_execution',None]
    assert result['usage']['input_tokens']==10 and not result['turn_errors']
