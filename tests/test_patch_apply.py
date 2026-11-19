import pytest
from netx.circuit.verilog import parse_verilog_netlist,parse_verilog_file
from netx.eco.patch_artifact import apply
from netx.sat.equiv import equivalent


def test_official_table5_primary_input_and_old_driver():
    g1=parse_verilog_netlist('module top(a,b,c,o1);input a,b,c;output o1;and g(o1,a,b,c);endmodule')
    r2=parse_verilog_netlist('module top(a,b,c,o1);input a,b,c;output o1;wire n;and g(n,b,c);or h(o1,a,n);endmodule')
    patch='module top_eco(o1,a,o1_in,a_in);output o1,a;input o1_in,a_in;or g(o1,o1_in,a_in);buf h(a,1\'b1);endmodule'
    assert equivalent(apply(g1,patch),r2)


def test_invalid_names_and_cycle_are_rejected():
    g1=parse_verilog_netlist('module top(a,y);input a;output y;buf g(y,a);endmodule')
    with pytest.raises(ValueError):apply(g1,'module top_eco(y,w5);output y;input w5;buf b(y,w5);endmodule')
    with pytest.raises(ValueError):apply(g1,'module top_eco(y);output y;not b(y,y);endmodule')


def test_real_patch_uses_original_signals(tmp_path):
    from pathlib import Path
    from netx.eco import cli21
    from shutil import copytree
    source=Path(__file__).resolve().parents[1]/'benchmarks/iccad21/test08'
    d=tmp_path/'case';copytree(source,d)
    state=cli21._St(str(d));cli21.rectify_all(state,10)
    result=cli21.combine(state,30)
    assert result['cec']=='equiv'
    text=Path(result['patch_v']).read_text()
    assert equivalent(apply(parse_verilog_file(str(d/'g1.v')),text),parse_verilog_file(str(d/'r2.v')))


def test_application_mcp_boundary_validates_actual_patch(tmp_path):
    from pathlib import Path
    from netx.application.service import Investigation
    source=Path(__file__).resolve().parents[1]/'benchmarks/iccad21/test08'
    app=Investigation(tmp_path/'db')
    sid=app.open({'path':str(source/'g1.v'),'task':'eco2021','golden':str(source/'r2.v'),'old_spec':str(source/'r1.v')})['session_id']
    result=app.call({'session_id':sid,'operation':'solve','arguments':{'budget_s':10.0},'timeout':30.0})
    assert result['status']=='proved',result
    proof=result['result']['artifact_application']
    assert proof['status']=='proved' and proof['artifact_sha256']
    assert equivalent(apply(parse_verilog_file(str(source/'g1.v')),result['result']['patch_v']),parse_verilog_file(str(source/'r2.v')))


def test_assign_cost_is_permitted_by_official_qa():
    from netx.domain.patch_cost import eco_patch_cost
    result=eco_patch_cost('module top_eco(a,y);input a;output y;assign y=a;endmodule')
    assert result['cost']==2 and result['primitive_cost']==0


def test_internal_rectification_point_is_exposed_and_realizable(tmp_path):
    from pathlib import Path
    from netx.eco import cli21
    g1='''module top(a,b,y,z);input a,b;output y,z;wire internal;
and g(internal,a,b);buf h(y,internal);not i(z,internal);endmodule'''
    r2=g1.replace('and g','or g')
    for n,text in [('g1.v',g1),('r1.v',g1),('r2.v',r2)]:(tmp_path/n).write_text(text)
    state=cli21._St(str(tmp_path));rows=cli21.targets(state)['targets']
    target=next(r['g1_bit'] for r in rows if r['name']=='internal')
    assert cli21.rectify_target(state,target,10)['ok']
    result=cli21.combine(state,30)
    assert result['cec']=='equiv'
    assert equivalent(apply(parse_verilog_netlist(g1),Path(result['patch_v']).read_text()),parse_verilog_netlist(r2))


def test_unresolved_recovery_dependency_is_unknown(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from netx.api.session import Session
    from netx.expr.ast import Var
    from netx.providers.recovery import recover
    from netx.flow import netxflow
    source=tmp_path/'source.v';source.write_text('module top(a,x,y);input a;output x,y;buf g(x,a);buf h(y,a);endmodule')
    pos=[SimpleNamespace(po='x',expr=None,status='unsolved',method='',cost=0,signed=False),
         SimpleNamespace(po='y',expr=Var('x'),status='presumed',method='',cost=0,signed=False)]
    result=SimpleNamespace(pos=pos,total_cost=0,stats={})
    monkeypatch.setattr(netxflow,'NetxFlow',lambda *a,**k:SimpleNamespace(
        run=lambda:result,signed_words=set(),modular_hypotheses=None))
    answer=recover(Session(str(source)))
    assert answer['status']=='unknown' and answer['outputs'][1]['dependencies']==['x']


def test_provider_rejects_internally_proved_patch_with_invalid_ports(tmp_path,monkeypatch):
    from pathlib import Path
    from shutil import copytree
    from netx.eco import cli21
    from netx.providers.eco import invoke
    source=Path(__file__).resolve().parents[1]/'benchmarks/iccad21/test01'
    directory=tmp_path/'case';copytree(source,directory)
    patch=directory/'bad.v'
    patch.write_text('module top_eco(o,missing);output o;input missing;buf b(o,missing);endmodule')
    monkeypatch.setitem(cli21._OPS,'combine',lambda *a,**k:{'cec':'equiv','patch_v':str(patch)})
    result,state=invoke('eco2021',directory,0,{},'combine',{})
    assert result['cec']!='equiv' and result['artifact_application']['status']=='unknown'
    assert 'solution' not in state


def test_provider_requires_independent_raw_source_proof(tmp_path,monkeypatch):
    from netx.providers.eco import invoke
    from netx.verify import source_patch
    from pathlib import Path
    from shutil import copytree
    source=Path(__file__).resolve().parents[1]/'benchmarks/iccad21/test01';directory=tmp_path/'case';copytree(source,directory)
    monkeypatch.setattr(source_patch,'verify',lambda *a,**k:{'status':'refuted','reason':'injected independent mismatch'})
    result,state=invoke('eco2021',directory,0,{},'solve',{'strategy':'frontier'})
    assert result['cec']=='cex' and result['artifact_application']['status']=='refuted'
    assert result['artifact_application']['raw_source']['status']=='refuted'
    assert 'solution' not in state
