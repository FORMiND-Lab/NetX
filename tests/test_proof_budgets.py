import pytest
from jsonschema import ValidationError
from netx.api.ops import run_op
from netx.api.session import Session, OpError, MAX_PROOF_TIMEOUT
from netx.application.registry import validate, operations
from netx.application.service import Investigation


@pytest.mark.parametrize('operation,arguments',[
    ('check',{'po':'y','expr':'a'}),('commit',{'po':'y','expr':'a'}),
    ('replace',{'name':'copy','bits':['y'],'expr':'a'}),
    ('verify_ir',{}),('finalize',{})])
def test_proof_operations_expose_same_bound(operation,arguments):
    schema=operations('reverse')[operation]['schema']['properties']['abc_timeout']
    assert schema['maximum']==MAX_PROOF_TIMEOUT==1800
    validate('reverse',operation,dict(arguments,abc_timeout=600))
    with pytest.raises(ValidationError):validate('reverse',operation,dict(arguments,abc_timeout=1801))


@pytest.mark.parametrize('value',[0,-1,1801,float('nan'),float('inf'),True,'600'])
def test_invalid_kernel_budgets_rejected_before_execution(value):
    class Dummy:
        def check(self,**args):raise AssertionError('must reject before method')
    with pytest.raises(OpError):run_op(Dummy(),'check',{'po':'y','expr':'a','abc_timeout':value})


def test_replace_passes_extended_backend_budget_unchanged(monkeypatch):
    session=object.__new__(Session);received=[]
    monkeypatch.setattr(session,'_replace',lambda *args:received.append(args) or {'status':'undecided'})
    assert session.replace('copy',['y'],'a',abc_timeout=600)['status']=='undecided'
    assert received[0][-1]==600


def test_long_backend_budget_does_not_bypass_hard_worker_deadline(tmp_path):
    p=tmp_path/'top.v';p.write_text('module top(a,y);input a;output y;not g(y,a);endmodule')
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(p)})['session_id'];before=app.ledger.get(sid)[2]
    result=app.call({'session_id':sid,'operation':'replace','arguments':{'name':'inv','bits':['y'],'expr':'~a','abc_timeout':600},'timeout':0.001})
    assert result['status']=='unknown' and app.ledger.get(sid)[2]==before
    assert result['budget_seconds']==0.001 and result['arguments']['abc_timeout']==600


def test_fixed_recovery_baseline_budget_remains_distinct():
    assert operations('reverse')['recover']['schema']['properties']['abc_timeout']['maximum']==120
