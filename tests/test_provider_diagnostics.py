from types import SimpleNamespace
from netx.application import process


def test_response_limit_is_reported_even_without_worker_log(tmp_path,monkeypatch):
    def spawn(*args,**kwargs):
        with (tmp_path/'response.json').open('wb') as stream:stream.truncate(32*1024*1024+1)
        return SimpleNamespace(poll=lambda:0,returncode=0)
    monkeypatch.setattr(process.subprocess,'Popen',spawn)
    monkeypatch.setattr(process,'kill_tree',lambda p:None)
    result=process.run({},tmp_path,1)
    assert result['error']=='OutputLimit'
    assert '33554433 bytes' in result['reason'] and 'state not applied' in result['reason']


def test_missing_response_retains_exit_status(tmp_path,monkeypatch):
    monkeypatch.setattr(process.subprocess,'Popen',lambda *a,**kw:SimpleNamespace(poll=lambda:-9,returncode=-9))
    monkeypatch.setattr(process,'kill_tree',lambda p:None)
    result=process.run({},tmp_path,1)
    assert result['error']=='ProviderFailure' and 'exited -9' in result['reason']
