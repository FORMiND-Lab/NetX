import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
import time
from pathlib import Path
import pytest
from netx.verify import diagnostics, cec, arith
from netx.circuit.verilog import parse_verilog_netlist
from netx.expr import ast


@pytest.fixture(autouse=True)
def isolate_legacy_backend_diagnostics(monkeypatch):
    from netx.verify import scoped_polynomial
    monkeypatch.setattr(scoped_polynomial, 'prove', lambda *a, **k: {'status':'unknown', 'reason':'legacy backend diagnostic isolation'})


def circuit():
    return parse_verilog_netlist('module top(x,y); input [31:0] x; output [31:0] y; assign y=x; endmodule')


@pytest.fixture
def failing_backend(tmp_path, monkeypatch):
    tool=tmp_path/'prover'
    tool.write_text('#!'+sys.executable+'\nprint("diagnostic backend failure")\nraise SystemExit(3)\n')
    tool.chmod(0o755);monkeypatch.setenv('NETX_ARISCA',str(tool))
    monkeypatch.setenv('NETX_ARISCA_MODE','single')
    return tool


def test_real_failed_arithmetic_backend_falls_back_to_real_abc(failing_backend):
    nl=circuit();r=cec.check_expr(nl,nl.out_words[0],ast.Var('x'),abc_timeout=5,sim_patterns=32)
    assert r.status=='equiv' and r.detail=='abc'
    attempts=r.proof_diagnostics['attempts']
    backend=next(a for a in attempts if a['kind']=='backend')
    assert backend['status']=='unknown' and 'exit 3' in backend['reason']
    assert 0<backend['budget_seconds']<=5 and backend['seconds']>=0
    assert backend['scope']==['arithmetic']
    assert any(a.get('stage')=='abc-miter-including-preprocessing' and a['status']=='equiv' for a in attempts)


def test_real_backend_timeout_survives_in_trace(tmp_path,monkeypatch):
    tool=tmp_path/'slow';tool.write_text('#!'+sys.executable+'\nimport time\ntime.sleep(10)\n');tool.chmod(0o755)
    monkeypatch.setattr(arith,'binary',lambda name:tool)
    @diagnostics.traced
    def exercise():
        report=arith.prove_aig(tmp_path/'unused.aag','[32]',False,tmp_path,.05,'arisca')
        assert report['status']=='unknown'
        return cec.CecResult('presumed')
    r=exercise();a=r.proof_diagnostics['attempts'][0]
    assert r.status=='presumed' and a['status']=='unknown' and a['reason']=='timeout'
    assert 0<a['budget_seconds']<=.05 and a['seconds']>=.04


def test_backend_difference_without_cex_is_not_refutation(tmp_path,monkeypatch):
    monkeypatch.setattr(arith,'run_backend',lambda *a,**k:('Verification failed',''))
    monkeypatch.setattr(arith,'binary',lambda name:Path('/unused-prover'))
    monkeypatch.setattr(cec,'_miter',lambda *a,**k:('presumed','ABC timeout'))
    nl=circuit();r=cec.check_expr(nl,nl.out_words[0],ast.Var('x'),sim_patterns=16)
    assert r.status=='presumed' and r.cex is None
    assert any(a.get('backend')=='arisca' and a['status']=='different' for a in r.proof_diagnostics['attempts'])
    assert r.proof_diagnostics['attempts'][-1]['reason']=='ABC timeout'


def test_unavailable_backend_and_simulation_counterexample_stay_distinct(monkeypatch):
    monkeypatch.setattr(arith,'binary',lambda name:None)
    nl=circuit();r=cec.check_expr(nl,nl.out_words[0],ast.Var('x'),abc_timeout=5,sim_patterns=16)
    assert r.status=='equiv'
    assert any(a.get('backend')=='arisca' and a['status']=='unavailable' and a['budget_seconds'] is None for a in r.proof_diagnostics['attempts'])
    bad=cec.check_expr(nl,nl.out_words[0],ast.Const(0),sim_patterns=16)
    assert bad.status=='cex' and bad.cex is not None
    assert [a['stage'] for a in bad.proof_diagnostics['attempts']]==['simulation']
    assert bad.proof_diagnostics['attempts'][0]['status']=='counterexample'


def test_shift_preprocessing_timeout_remains_unknown(monkeypatch):
    monkeypatch.setattr(cec,'sim_refute',lambda *a,**k:None)
    monkeypatch.setattr(cec,'_to_aig',lambda *a,**k:(_ for _ in ()).throw(subprocess.TimeoutExpired('test-yosys',.01)))
    monkeypatch.setattr(cec,'_miter',lambda *a,**k:('presumed','ABC timeout'))
    nl=circuit();r=cec.check_expr(nl,nl.out_words[0],ast.Shr(ast.Mul(ast.Var('x'),ast.Var('x')),1),sim_patterns=16)
    assert r.status=='presumed' and r.cex is None
    assert any(a['kind']=='preprocessing' and 'TimeoutExpired' in a['reason'] for a in r.proof_diagnostics['attempts'])


def test_bound_and_nested_checks_keep_separate_traces(monkeypatch):
    @diagnostics.traced
    def inner():
        diagnostics.emit('test',name='inner');return cec.CecResult('presumed')
    @diagnostics.traced
    def outer():
        diagnostics.emit('test',name='outer');child=inner()
        assert child.proof_diagnostics['attempts'][0]['name']=='inner'
        diagnostics.emit('test',name='after');return cec.CecResult('presumed')
    assert [a['name'] for a in outer().proof_diagnostics['attempts']]==['outer','after']
    assert diagnostics._CURRENT.get() is None
    @diagnostics.traced
    def fails():
        with diagnostics.stage('failure'):raise ValueError('expected')
    with pytest.raises(ValueError):fails()
    assert diagnostics._CURRENT.get() is None


def test_trace_limit_and_thread_isolation():
    @diagnostics.traced
    def exercise(name):
        for i in range(80):
            with diagnostics.stage(name) as row:row['status']='unknown'
        return cec.CecResult('presumed')
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(exercise,['left','right']))
    for name,r in zip(['left','right'],results):
        d=r.proof_diagnostics
        assert len(d['attempts'])==diagnostics.MAX_ATTEMPTS==64 and d['omitted_attempts']==16
        assert all(a['stage']==name and a['scope']==[] for a in d['attempts'])
        assert r.status=='presumed'


def test_real_application_mcp_delivery_retains_attempts_and_digest(tmp_path,failing_backend):
    from netx.application.service import Investigation
    from netx.domain.identity import digest
    from benchmarks.bound_mcp import create_server
    source=tmp_path/'input.v';source.write_text('module top(x,y); input [31:0] x; output [31:0] y; assign y=x; endmodule')
    app=Investigation(tmp_path/'workspace');opened=app.open({'path':str(source)});sid=opened['session_id']
    async def run():
        server=create_server(app,sid,time.time()+30,'atomic','compact')
        response=await server.call_tool('invoke',{'operation':'check','arguments':{'po':'y','expr':'x','abc_timeout':5},'timeout':15})
        return response[1] if isinstance(response,tuple) else json.loads(response[0].text)
    record=asyncio.run(run());full=app.ledger.evidence(record['evidence_id'])
    assert record['status']=='proved' and record['result']['method'].startswith('scoped-certified-adder-polynomial(')
    assert record['result']['proof_diagnostics']==full['result']['proof_diagnostics']
    assert any(a.get('stage')=='scoped-polynomial' and a['status']=='proved' for a in record['result']['proof_diagnostics']['attempts'])
    assert digest({k:v for k,v in full.items() if k!='evidence_id'})==record['evidence_id']


def test_replace_reports_final_view_diagnostics_without_changing_admission(tmp_path,failing_backend):
    from netx.api.session import Session
    source=tmp_path/'input.v';source.write_text('module top(x,y); input [31:0] x; output [31:0] y; assign y=x; endmodule')
    session=Session(str(source))
    r=session.replace('copy',[f'y[{i}]' for i in range(32)],'x',abc_timeout=5)
    assert r['status']=='equiv' and r['proof']=='abc' and 'copy' in session.entries
    assert 'selected final bound view' in r['proof_diagnostics']['view_scope']
    assert any(a.get('backend')=='arisca' and a['status']=='unknown' for a in r['proof_diagnostics']['attempts'])
