import hashlib
import json
import time
from benchmarks.agent_only import configuration,audit_trajectory,instructions,grade


def test_additive_configuration_keeps_identical_generic_lab_and_audits_each_server(tmp_path):
    base=configuration(tmp_path,tmp_path/'case',tmp_path/'out',123.,{'python':'/python'},'high','reverse',1.)
    enabled=configuration(tmp_path,tmp_path/'case',tmp_path/'out',123.,{'python':'/python'},'high','reverse',1.,
        {'session_id':'sid','policy':'mixed','runtime_root':tmp_path/'private'})
    assert {k:v for k,v in enabled.items() if not k.startswith('mcp_servers.netx.')}==base
    env=enabled['mcp_servers.netx.env'];assert env['NETX_EVAL_SESSION']=='sid' and env['NETX_EVAL_DEADLINE']=='123.0'
    assert env['NETX_EVAL_WORKSPACE']==str(tmp_path/'private/workspace')
    assert env['NETX_EVAL_BATCH_CALLS']=='1' and enabled['features.shell_tool'] is False
    events=[{'type':'item.completed','item':{'type':'mcp_tool_call','id':str(i),'server':server,'tool':tool}} for i,(server,tool) in enumerate([
        ('lab','run_program'),('netx','invoke_batch'),('netx','open_target'),('other','read_file')])]
    path=tmp_path/'events.jsonl';path.write_text('\n'.join(json.dumps(r) for r in events))
    assert audit_trajectory(path)['policy_violations']==['1','2','3']
    assert audit_trajectory(path,'mixed')['policy_violations']==['2','3']


def test_both_arms_get_same_final_file_hint_contract_and_no_benchmark_answers():
    a=instructions('reverse',28800,grader='hybrid');b=instructions('reverse',28800,'mixed','hybrid')
    assert 'work/witnesses.json' in a and 'work/witnesses.json' in b
    assert 'No prebuilt NetX' in a and 'No prebuilt NetX' not in b
    assert 'last' not in a or 'final file' in a
    assert 'Only the final file is graded' in b and 'test26' not in a+b
    assert 'check_artifact' not in a and 'check_artifact' in b


def fixture(tmp_path):
    case=tmp_path/'source';case.mkdir();(case/'top_primitive.v').write_text('module original(a,b,y);input a,b;output y;xor(y,a,b);endmodule')
    anonymous=tmp_path/'anonymous';(anonymous/'work').mkdir(parents=True);out=tmp_path/'evaluation';out.mkdir()
    return case,anonymous,out


def test_common_grader_binds_hints_to_actual_last_file_and_retains_full_evidence(tmp_path):
    case,anonymous,out=fixture(tmp_path);text='module top(input a,b,output y);assign y=a^b;endmodule'
    (anonymous/'work/candidate.v').write_text(text);h=hashlib.sha256(text.encode()).hexdigest()
    (anonymous/'work/witnesses.json').write_text(json.dumps({'artifact_sha256':h,'outputs':{'y':'a^b'}}))
    r=grade('reverse',case,anonymous,out,mode='hybrid');assert r['status']=='proved',r
    assert r['artifact_sha256']==h and r['proof']['outputs'][0]['method']=='shared-expression-certificate'
    assert (out/'hybrid-evidence.json').is_file()
    # The final file changes after an earlier proof; stale witness/NetX result
    # cannot cause the old artifact to be selected or the new one accepted.
    other=tmp_path/'evaluation2';other.mkdir();(anonymous/'work/candidate.v').write_text(text.replace('a^b','a|b'))
    r=grade('reverse',case,anonymous,other,mode='hybrid');assert r['status']=='refuted',r
    assert r['artifact_sha256']!=h and r['witnesses']['status'].startswith('ignored-invalid:')


def test_invalid_hint_and_external_symlink_do_not_certify_or_hide_correct_rtl(tmp_path):
    case,anonymous,out=fixture(tmp_path);(anonymous/'work/candidate.v').write_text('module top(input a,b,output y);assign y=a^b;endmodule')
    secret=tmp_path/'secret';secret.write_text('not a witness');(anonymous/'work/witnesses.json').symlink_to(secret)
    r=grade('reverse',case,anonymous,out,mode='hybrid');assert r['status']=='proved'
    assert r['witnesses']['outputs']==[] and r['witnesses']['status'].startswith('ignored-invalid:')
