from types import SimpleNamespace
import numpy as np
import pytest
from netx.sat import learn


@pytest.mark.parametrize('kind',[learn.Resynthesizer,learn.JointResynthesizer])
def test_time_limited_cover_incumbent_is_not_claimed_optimal(monkeypatch,kind):
    options=[]
    def milp(**kwargs):
        options.append(kwargs['options'])
        return SimpleNamespace(x=np.array([1.]),status=1,success=False,mip_gap=.5)
    monkeypatch.setattr(learn,'milp',milp)
    r=kind.__new__(kind);r.cands=[0];r.weight=lambda x:1;r._sel={0:1}
    r.feasible=lambda *args:(True,None)
    r.validate=lambda support,*args,**kwargs:(True,None,None) if support else (False,{0},None)
    support,optimal=r.min_support(budget_s=1)
    assert support==[0] and not optimal
    assert 0<options[0]['time_limit']<=1 and options[0]['mip_rel_gap']==0


def test_cover_optimality_requires_closed_gap_and_valid_rounded_cover(monkeypatch):
    result=SimpleNamespace(x=np.array([1.,0.]),status=0,success=True,mip_gap=0.)
    monkeypatch.setattr(learn,'milp',lambda **kwargs:result)
    assert learn._set_cover(['a','b'],lambda _:1,[{0,1}])==(['a'],True)
    result.mip_gap=.00001
    assert learn._set_cover(['a','b'],lambda _:1,[{0,1}])==(['a'],False)
    result.x=np.array([0.,0.])
    assert learn._set_cover(['a','b'],lambda _:1,[{0,1}])==(None,False)
    with pytest.raises(ValueError):learn._set_cover(['a'],lambda _:-1,[])


@pytest.mark.parametrize('kind',[learn.Resynthesizer,learn.JointResynthesizer])
def test_budget_expiry_never_returns_a_known_invalid_support(monkeypatch,kind):
    clock=[0.]
    monkeypatch.setattr(learn.time,'time',lambda:clock[0])
    monkeypatch.setattr(learn,'_set_cover',lambda *args,**kwargs:([0],True))
    r=kind.__new__(kind);r.cands=[0,1];r.weight=lambda x:1;r._sel={0:1,1:2}
    r.feasible=lambda *args:(True,None)
    def reject(*args,**kwargs):clock[0]=100.;return False,{1},None
    r.validate=reject
    assert r.min_support(budget_s=1)==(None,False)
