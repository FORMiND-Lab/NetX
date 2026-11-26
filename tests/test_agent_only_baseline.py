import json
from pathlib import Path
import sys
import time
import pytest
from benchmarks.agent_only import configuration,audit_trajectory,instructions
from benchmarks.agent_only_tools import Lab,linux_sandbox,safe_open,sandbox_profile


def test_paired_runner_keeps_frozen_order_and_one_arm_per_case(tmp_path, monkeypatch):
    from benchmarks import agent_only

    pure = {'suite':'eco2021','case':'test01','netx_policy':None,
            'grader':'raw','model':'mock-model','reasoning':'high'}
    guided = dict(pure, netx_policy='guided-eco')
    plan = tmp_path/'schedule.json'
    plan.write_text(json.dumps({'execution_order':[guided,pure]}))
    out = tmp_path/'run'
    observed = []

    def trial(args, suite, case, trial_out, _anonymous):
        observed.append((suite,case,args.netx_policy,trial_out.name))
        return {'status':'proved','quality_accepted':True,'within_case_deadline':True,
                'seconds':1.,'cost_audit':{'cost':3},'usage_complete':True,
                'usage':{'input_tokens':100,'cached_input_tokens':90,'output_tokens':5}}

    monkeypatch.setattr(agent_only,'run_trial',trial)
    monkeypatch.setattr(sys,'argv',['agent_only','--client','/codex','--arisca','/arisca',
                                   '--paired-plan',str(plan),'--out',str(out)])
    agent_only.main()
    assert observed == [
        ('eco2021','test01','guided-eco','00-eco2021-test01-guided-eco'),
        ('eco2021','test01',None,'01-eco2021-test01-pure'),
    ]
    summary = json.loads((out/'summary.json').read_bytes())
    assert summary['complete'] and summary['completed']==2
    assert summary['plan']['case_budgets']=={'eco2021':3600}
    pair, = summary['paired_metrics']
    assert pair['arms']['pure']['input_plus_output_tokens']==105
    assert pair['arms']['netx']['uncached_input_plus_output_tokens']==15
    assert pair['arms']['netx']['verified_cost']==3

    plan.write_text(json.dumps([guided,dict(pure, grader='partitioned')]))
    with pytest.raises(ValueError, match='same model, reasoning and grader'):
        agent_only.paired_plan(plan)


def test_plain_tools_and_no_netx_capabilities_in_configuration(tmp_path):
    config=configuration(tmp_path,tmp_path/'anonymous',tmp_path/'report',123,{'python':'/python'},'high')
    assert not config['features.shell_tool'] and not config['features.plugins']
    assert config['mcp_servers.lab.args']==['-m','benchmarks.agent_only_tools']
    assert not any(key.startswith('mcp_servers.netx') for key in config)
    assert 'test01' not in instructions('reverse',28800)


def test_read_write_and_listing_cannot_follow_external_links(tmp_path):
    root=tmp_path/'case';(root/'work').mkdir(parents=True);(root/'tmp').mkdir();secret=tmp_path/'secret';secret.write_text('not-available')
    lab=Lab(root,time.time()+10,{},tmp_path/'log.jsonl')
    assert lab.write_file('work/new/a.txt','hello')['bytes']==5
    assert lab.read_file('work/new/a.txt')['text']=='hello'
    (root/'work/leak').symlink_to(secret)
    (root/'work/linkdir').symlink_to(tmp_path,target_is_directory=True)
    with pytest.raises(OSError):lab.read_file('work/leak')
    with pytest.raises(OSError):lab.write_file('work/leak','overwrite')
    with pytest.raises(OSError):lab.list_files('work/linkdir')
    with pytest.raises(ValueError):lab.read_file('../secret')
    with pytest.raises(ValueError):lab.write_file('inputs/a.txt','x')
    assert secret.read_text()=='not-available'


def test_usage_preserves_raw_subsets_and_network_events_are_not_policy_violations(tmp_path):
    events=[{'type':'turn.completed','usage':{'input_tokens':100,'cached_input_tokens':80,'output_tokens':20,'reasoning_output_tokens':12}},
            {'type':'error','message':'Reconnecting...'},
            {'type':'item.completed','item':{'type':'mcp_tool_call','server':'lab','tool':'run_program','status':'completed'}},
            {'type':'item.completed','item':{'type':'mcp_tool_call','server':'netx','tool':'invoke'}}]
    path=tmp_path/'events';path.write_text('\n'.join(json.dumps(e) for e in events))
    result=audit_trajectory(path)
    assert result['usage']==events[0]['usage']
    assert len(result['client_diagnostics'])==1 and len(result['policy_violations'])==1


def test_profile_is_case_scoped_and_has_no_network_allowance(tmp_path):
    profile=sandbox_profile(tmp_path,['/only/eda/binary'])
    assert '(deny default)' in profile and '(allow network' not in profile and '(allow mach-lookup)' not in profile
    assert '(subpath "/Users")' not in profile and '(subpath "/private")' not in profile
    assert '(literal "/only/eda/binary")' in profile


def test_linux_profile_binds_only_case_and_trusted_runtime(tmp_path):
    case = tmp_path/'case'
    arisca = tmp_path/'tools'/'arisca'
    command, programs = linux_sandbox(case, {'arisca':arisca})
    assert command[0] == '/usr/bin/bwrap'
    assert {'--unshare-net','--unshare-pid','--disable-userns','--die-with-parent'} <= set(command)
    mounts = {(option, command[i+1], command[i+2]) for i, option in enumerate(command)
              if option in ('--bind','--ro-bind','--ro-bind-try')}
    assert ('--ro-bind', str(case), '/case') in mounts
    assert programs == {'arisca':'/tools/arisca'}
    assert ('--ro-bind', str(arisca), programs['arisca']) in mounts
    assert {source for option, source, _ in mounts if option=='--bind'} == {
        str(case/'work'), str(case/'tmp')}
    assert {'/', '/usr', '/etc', '/home', str(tmp_path), str(arisca.parent)}.isdisjoint(
        source for _, source, _ in mounts)
    with pytest.raises(ValueError):
        linux_sandbox(case, {'arisca':case/'work'/'tool'})


def test_linux_profile_accepts_user_bwrap_and_out_of_runtime_yosys(tmp_path, monkeypatch):
    case = tmp_path/'case'
    prefix = tmp_path/'local'
    (prefix/'bin').mkdir(parents=True)
    (prefix/'share'/'yosys').mkdir(parents=True)
    yosys, abc = prefix/'bin'/'yosys', prefix/'bin'/'yosys-abc'
    monkeypatch.setenv('NETX_LAB_BWRAP', '/opt/bwrap-0.11/bin/bwrap')
    command, programs = linux_sandbox(case, {'yosys':yosys,'abc':abc})
    assert command[0] == '/opt/bwrap-0.11/bin/bwrap' and '--disable-userns' in command
    mounts = {(option, command[i+1], command[i+2]) for i, option in enumerate(command)
              if option in ('--bind','--ro-bind','--ro-bind-try')}
    share = str(prefix/'share'/'yosys')
    assert ('--ro-bind', share, share) in mounts
    assert ('--ro-bind', str(abc), '/tools/yosys-abc') in mounts
    assert programs == {'yosys':'/tools/yosys','abc':'/tools/abc'}
    monkeypatch.setenv('NETX_LAB_BWRAP', 'bwrap')
    with pytest.raises(ValueError):
        linux_sandbox(case, {'yosys':yosys})


def test_linux_profile_mounts_self_contained_eda_suite_prefix_read_only(tmp_path, monkeypatch):
    case = tmp_path/'case'
    suite = tmp_path/'oss-cad-suite'
    for rel in ('bin', 'lib', 'libexec'):
        (suite/rel).mkdir(parents=True)
    yosys = suite/'bin'/'yosys'
    yosys.write_text('#!/usr/bin/env bash\n')
    (suite/'libexec'/'yosys').write_text('')
    (suite/'lib'/'ld-linux-x86-64.so.2').write_text('')
    wrapper = tmp_path/'local_bin'/'yosys'
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nexec "{yosys}" "$@"\n')
    monkeypatch.setenv('NETX_LAB_BWRAP', '/opt/bwrap/bin/bwrap')
    command, programs = linux_sandbox(case, {'yosys': wrapper})
    mounts = {(option, command[i+1], command[i+2]) for i, option in enumerate(command)
              if option in ('--bind','--ro-bind','--ro-bind-try')}
    assert ('--ro-bind', str(suite), str(suite)) in mounts
    assert programs['yosys'] == str(yosys)
    symlinks = {(command[i+1], command[i+2]) for i, option in enumerate(command) if option == '--symlink'}
    assert (str(yosys), '/tools/yosys') in symlinks


def test_fifo_and_other_nonregular_artifacts_cannot_block_file_tools_or_grader(tmp_path):
    import os
    from benchmarks.agent_only import grade
    root=tmp_path/'case';(root/'work').mkdir(parents=True);(root/'tmp').mkdir()
    fifo=root/'work/candidate.v';os.mkfifo(fifo)
    lab=Lab(root,time.time()+10,{},tmp_path/'log.jsonl')
    with pytest.raises((ValueError,OSError)):lab.read_file('work/candidate.v')
    with pytest.raises((ValueError,OSError)):lab.write_file('work/candidate.v','bad')
    result=grade('reverse',tmp_path,root,tmp_path)
    assert result['status']=='invalid-artifact'


def test_post_tool_artifact_snapshots_are_hidden_content_addressed_and_timestamped(tmp_path):
    import hashlib
    root=tmp_path/'anonymous';(root/'work').mkdir(parents=True);(root/'tmp').mkdir()
    reports=tmp_path/'private-evaluation';reports.mkdir()
    lab=Lab(root,time.time()+10,{},reports/'tools.jsonl',artifact='candidate.v',started=time.monotonic()-2)
    lab.write_file('work/candidate.v','first')
    lab.read_file('work/candidate.v')  # Unchanged content does not add a version.
    lab.write_file('work/candidate.v','second')
    rows=[json.loads(s) for s in (reports/'artifact-observations.jsonl').read_text().splitlines()]
    assert len(rows)==2 and all(row['observed_elapsed_seconds']>=2 for row in rows)
    assert rows[0]['sha256']==hashlib.sha256(b'first').hexdigest()
    assert (reports/'artifact-snapshots'/rows[1]['snapshot']).read_text()=='second'
    with pytest.raises(ValueError):lab.read_file('../private-evaluation/artifact-observations.jsonl')


def test_generic_tool_server_has_no_netx_import_dependency():
    import ast
    import inspect
    from benchmarks import agent_only_tools
    tree=ast.parse(inspect.getsource(agent_only_tools))
    imports=[]
    for node in ast.walk(tree):
        if isinstance(node,ast.Import):imports += [name.name for name in node.names]
        elif isinstance(node,ast.ImportFrom) and node.module:imports.append(node.module)
    assert not any(name=='netx' or name.startswith('netx.') for name in imports)


def test_artifact_capture_completion_is_recorded_after_read_and_copy(tmp_path,monkeypatch):
    from benchmarks import agent_only_tools
    root=tmp_path/'anonymous';(root/'work').mkdir(parents=True)
    (root/'work/candidate.v').write_text('captured bytes')
    reports=tmp_path/'reports';reports.mkdir()
    lab=Lab(root,time.time()+10,{},reports/'tools.jsonl',artifact='candidate.v',started=5.)
    ticks=iter([10.,14.])
    monkeypatch.setattr(agent_only_tools.time,'monotonic',lambda:next(ticks))
    lab.observe_artifact()
    row=json.loads((reports/'artifact-observations.jsonl').read_text())
    assert row['schema']=='agent-only-artifact-observation.v2'
    assert row['observed_elapsed_seconds']==row['capture_started_elapsed_seconds']==5.
    assert row['capture_completed_elapsed_seconds']==9.
    assert (reports/'artifact-snapshots'/row['snapshot']).read_text()=='captured bytes'


def test_export_configuration_is_only_in_netx_arm_and_fixed_to_anonymous_work(tmp_path):
    anonymous=tmp_path/'anonymous';out=tmp_path/'report'
    config=configuration(tmp_path,anonymous,out,123,{'python':'/python'},'high',netx_binding={
        'session_id':'s','policy':'mixed','runtime_root':tmp_path/'private-runtime'})
    assert config['mcp_servers.netx.env']['NETX_ARTIFACT_DIRECTORY']==str(anonymous/'work')
    assert config['mcp_servers.netx.tools.export_artifact.approval_mode']=='approve'
    event={'type':'item.completed','item':{'type':'mcp_tool_call','server':'netx','tool':'export_artifact'}}
    path=tmp_path/'events.jsonl';path.write_text(json.dumps(event)+'\n')
    assert audit_trajectory(path)['policy_violations']
    assert not audit_trajectory(path,'mixed')['policy_violations']
    assert 'export_artifact' not in instructions('reverse',28800)
    assert 'netx.export_artifact' in instructions('reverse',28800,'mixed','hybrid')
