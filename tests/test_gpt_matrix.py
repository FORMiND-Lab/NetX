from benchmarks.gpt_matrix import plan,summarize


def test_full_denominators_policy_order_and_partial_results():
    planned=plan(['reverse','eco2021'],['atomic','mixed'],2)
    assert len(planned)==176 and len({r['id'] for r in planned})==176
    assert [r['policy'] for r in planned[:4]]==['atomic','mixed','mixed','atomic']
    result=summarize(planned,{planned[0]['id']:{'status':'proved','quality_accepted':False},
                              planned[1]['id']:{'status':'unknown','quality_accepted':False}})
    assert not result['complete'] and result['completed']==2
    assert result['groups']['reverse/atomic']['planned']==60
    assert result['groups']['reverse/atomic']['proved']==1
    assert result['groups']['reverse/atomic']['quality_accepted']==0


def test_resume_keeps_completed_cases_and_rejects_source_change(tmp_path,monkeypatch):
    import argparse,json
    from pathlib import Path
    import pytest
    from benchmarks import gpt_matrix as matrix
    code=tmp_path/'source';(code/'benchmarks').mkdir(parents=True)
    harness=code/'benchmarks/gpt_matrix.py';harness.write_text('# frozen test harness\n')
    monkeypatch.setattr(matrix,'__file__',str(harness))
    monkeypatch.setattr(matrix,'implementation_id',lambda:'implementation')
    monkeypatch.setattr(matrix,'fingerprints',lambda:{'test':'tool'})
    monkeypatch.setattr(matrix,'public_input',lambda *args:None)
    monkeypatch.setattr(matrix,'plan',lambda *args:[{'id':'one','suite':'reverse','case':'test01','policy':'atomic','repeat':1}])
    calls=[]
    def execute(command,**kwargs):
        if '--version' in command:return argparse.Namespace(stdout='test-client 1\n',returncode=0)
        calls.append(command);out=Path(command[command.index('--out')+1]);out.mkdir()
        (out/'report.json').write_text(json.dumps({'status':'proved','quality_accepted':False}))
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(matrix.subprocess,'run',execute)
    args=argparse.Namespace(out=str(tmp_path/'results'),suite='reverse',policies='atomic',repeats=1,
                            arisca=None,client='/test-client',model='test-model',reasoning='high',resume=False)
    matrix.run(args);assert len(calls)==1
    summary=json.loads((tmp_path/'results/summary.json').read_text())
    assert summary['complete'] and summary['groups']['reverse/atomic']['quality_accepted']==0
    args.resume=True;matrix.run(args);assert len(calls)==1
    harness.write_text('# changed\n')
    with pytest.raises(ValueError,match='configuration/source mismatch'):matrix.run(args)
