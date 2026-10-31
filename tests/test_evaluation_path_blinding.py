import argparse,json,os,shutil,sys
from pathlib import Path
import pytest
from benchmarks import gpt_agent
from netx.domain.identity import digest

@pytest.fixture
def run_args(tmp_path):
    client=tmp_path/'fake_client.py'
    client.write_text('#!'+sys.executable+'''\nimport json,sys,os
if '--version' in sys.argv:
 print('test-client');sys.exit(0)
cwd=sys.argv[sys.argv.index('-C')+1]
assert 'LEAKME-test09' not in cwd
assert os.getcwd()==cwd
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':cwd}}))
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}}))
''');client.chmod(0o755)
    return argparse.Namespace(client=str(client),suite='reverse',case='test14',model='test',reasoning='high',policy='atomic',response_view='compact',batch_calls=False,budget=5.,out=str(tmp_path/'LEAKME-test09'/'trial'))

def test_real_runner_uses_unlabeled_paths_and_preserves_exact_ledger(run_args):
    gpt_agent.run(run_args);out=Path(run_args.out)
    m=json.loads((out/'manifest.json').read_text());runtime=Path(m['runtime_paths']['workspace']).parent
    assert 'LEAKME-test09' not in str(runtime) and not runtime.exists()
    assert m['configuration']['mcp_servers.netx.env']['NETX_EVAL_WORKSPACE']==str(runtime/'workspace')
    assert 'LEAKME-test09' not in (out/'events.jsonl').read_text()
    bundle=json.loads((out/'evidence.json').read_text());assert 'LEAKME-test09' not in json.dumps(bundle)
    from netx.application.service import Investigation
    archive=Investigation(out/'workspace')
    for r in bundle['records']:
        assert digest({k:v for k,v in r.items() if k!='evidence_id'})==r['evidence_id']
        assert archive.ledger.evidence(r['evidence_id'])==r

def test_archive_failure_keeps_original_runtime(run_args,monkeypatch):
    original=gpt_agent.shutil.copytree
    def fail(*a,**k):raise OSError('test archive failure')
    monkeypatch.setattr(gpt_agent.shutil,'copytree',fail)
    with pytest.raises(OSError,match='archive failure'):gpt_agent.run(run_args)
    out=Path(run_args.out);m=json.loads((out/'manifest.json').read_text());runtime=Path(m['runtime_paths']['workspace']).parent
    try:assert runtime.exists() and (runtime/'workspace').exists()
    finally:shutil.rmtree(runtime)

def test_client_exception_is_terminated_before_runtime_cleanup(run_args,monkeypatch):
    original=gpt_agent.subprocess.Popen;seen=[]
    class Client:
        returncode=None
        def poll(self):return self.returncode
        def wait(self,timeout=None):raise RuntimeError('test client failure')
    def popen(cmd,*a,**k):
        if '--ignore-user-config' in cmd:
            obj=Client();seen.append(obj);return obj
        return original(cmd,*a,**k)
    def kill(obj):assert obj is seen[0];obj.returncode=-15
    monkeypatch.setattr(gpt_agent.subprocess,'Popen',popen);monkeypatch.setattr(gpt_agent,'kill_tree',kill)
    with pytest.raises(RuntimeError,match='client failure'):gpt_agent.run(run_args)
    assert seen[0].returncode==-15
    out=Path(run_args.out);m=json.loads((out/'manifest.json').read_text());assert not Path(m['runtime_paths']['workspace']).exists()
    assert (out/'workspace').exists()
