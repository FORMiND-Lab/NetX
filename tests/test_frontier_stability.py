from netx.eco import iccad21
from netx.eco.patch_artifact import verify


def test_prechange_equivalent_target_fanout_is_not_reused(monkeypatch,tmp_path):
    old='module top(a,y);input a;output y;wire d;not g(y,a);not h(d,y);endmodule'
    new='module top(a,y);input a;output y;buf g(y,a);endmodule'
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    case=iccad21.Case2021(str(tmp_path))
    d=next(n for n,name in case.g1.net_names.items() if name=='d')
    root=case.r2.pos[0]
    # d == a before changing y, but y=d would feed y -> d -> y afterward.
    monkeypatch.setattr(iccad21,'_verified_matches',lambda case:{root:(d,False)})
    result=iccad21.frontier_copy_solve(case)
    assert result['cec']=='equiv',result
    assert result['n_verified_matches']==0
    assert verify(case,result['patch_v'])['status']=='proved'
