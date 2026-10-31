"""Artifact-side certificates must validate actual emitted bits and interfaces."""
from netx.circuit.verilog import parse_verilog_netlist
from netx.expr import ast
from netx.verify.artifact import verify_export


def test_output_order_and_signedness():
    original=parse_verilog_netlist('''module top(a,b,neg,sum);
input [2:0] a,b; output neg; output [3:0] sum;
assign neg = a[2]; assign sum[0]=b[0]; assign sum[1]=b[1];
assign sum[2]=b[2]; assign sum[3]=a[2]; endmodule''')
    # Output specification order intentionally differs from original interface.
    specs={'sum':(ast.Add(ast.Var('a'),ast.Var('b')),4,False),
           'neg':(ast.Cmp('<',ast.Var('a'),ast.Const(0)),1,False)}
    text=ast.expr_to_verilog('top',original.in_words,specs,{'a'})
    result=verify_export(original,text,specs,{'a'})
    assert result['status']=='proved',result
    assert [p['po'] for p in result['outputs']]==['neg','sum']
    # Interface can be identical while the emitted arithmetic is incorrect.
    wrong=text.replace('a$x + b$x','a$x - b$x')
    result=verify_export(original,wrong,specs,{'a'})
    assert result['status']=='refuted',result
    assert any(p['counterexample'] for p in result['outputs'])
    # Wrong signedness in the actual Verilog must also be rejected.
    unsigned=ast.expr_to_verilog('top',original.in_words,specs,set())
    assert verify_export(original,unsigned,specs,{'a'})['status']=='refuted'


def test_renamed_inputs_nested_concat_and_interface_failure():
    original=parse_verilog_netlist('''module top(netx_a,y);
input [1:0] netx_a; output [3:0] y;
assign y[0]=netx_a[0]; assign y[1]=netx_a[1];
assign y[2]=netx_a[0]; assign y[3]=netx_a[1]; endmodule''')
    expression=ast.Concat(((ast.Var('netx_a'),2),(ast.Var('netx_a'),2)))
    specs={'y':(expression,4,False)}
    text=ast.expr_to_verilog('top',original.in_words,specs)
    assert verify_export(original,text,specs,set())['status']=='proved'
    bad=text.replace('output [3:0] y','output [4:0] y')
    assert verify_export(original,bad,specs,set())['status']=='refuted'


def test_mixed_signed_comparator_recovery(tmp_path):
    from netx.circuit.netlist import Netlist,Word
    from netx.verify.cec import _to_aig
    from netx.circuit.aiger import parse_aiger
    from netx.flow.netxflow import NetxFlow
    words=[Word('a',[0,1,2],True),Word('b',[3,4,5,6],True),Word('c',[7,8,9,10,11],True)]
    expression=ast.Cmp('<',ast.Var('c'),ast.Sub(ast.Var('a'),ast.Var('b')))
    text=ast.expr_to_verilog('top',words,{'y':(expression,1,False)},{'c'})
    v,aig=tmp_path/'original.v',tmp_path/'original.aig';v.write_text(text)
    _to_aig(str(v),str(aig),'top',10)
    result=NetxFlow(parse_aiger(str(aig)),use_egraph=False).run()
    assert result.solved and all(p.status=='verified' for p in result.pos)


def test_arithmetic_backend_sets_protocol_logging(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from netx.verify import arith
    seen=[]
    monkeypatch.setenv('RUST_LOG','warn')
    monkeypatch.setattr(arith,'binary',lambda name:tmp_path/'arisca')
    def execute(argv,work,timeout,env=None):
        seen.append(env)
        return SimpleNamespace(returncode=0,stdout='[INFO] Verification success!')
    monkeypatch.setattr(arith,'execute',execute)
    result=arith.prove_aig(tmp_path/'x.aag','[2]+[2]',False,tmp_path,1,'arisca')
    assert result['status']=='equiv' and seen[0]['RUST_LOG']=='info'
    # A failed process cannot be accepted merely because an earlier log says success.
    monkeypatch.setattr(arith,'execute',lambda *a,**k:SimpleNamespace(returncode=1,stdout='Verification success!'))
    assert arith.prove_aig(tmp_path/'x.aag','[2]+[2]',False,tmp_path,1,'arisca')['status']=='unknown'


def test_finalize_preserves_per_output_signedness(tmp_path):
    from netx.api.session import Session
    from netx.providers.recovery import finalize
    source=tmp_path/'signed-views.v'
    source.write_text('''module top(a,u,s); input [1:0] a; output [2:0] u,s;
assign u[0]=a[0]; assign u[1]=a[1]; assign u[2]=1'b0;
assign s[0]=a[0]; assign s[1]=a[1]; assign s[2]=a[1]; endmodule''')
    session=Session(str(source))
    assert finalize(session)['unresolved_outputs']==['u','s']
    assert session.commit('u','a',signed=[])['status']=='verified'
    assert session.commit('s','a',signed=['a'])['status']=='verified'
    result=finalize(session)
    assert result['status']=='proved',result
    # A corrupted checkpoint label cannot replace rechecking the original graph.
    session.solved['s']['signed']=[]
    assert finalize(session)['status']=='refuted'


def test_finalize_application(tmp_path):
    # Use the real worker/persistence boundary, not just direct Session calls.
    from netx.application.service import Investigation
    source=tmp_path/'copy.v';source.write_text('module top(a,y);input a;output y;buf b(y,a);endmodule')
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(source)})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':10.0})
    assert call('commit',{'po':'y','expr':'a'})['status']=='proved'
    result=call('finalize',{})
    assert result['status']=='proved' and result['result']['artifact_proof']['artifact_sha256']
    audit=result['result']['rtl_cost_audit']
    assert audit['status']=='measured' and audit['original_cost']==1 and audit['candidate_cost']==0
    assert result['result']['quality_accepted'] is True
    assert audit['candidate_sha256']==result['result']['artifact_proof']['artifact_sha256']


def test_arithmetic_single_worker_default(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from netx.verify import arith
    monkeypatch.delenv('NETX_ARISCA_MODE',raising=False)
    monkeypatch.setattr(arith,'binary',lambda name:tmp_path/'arisca')
    calls=[]
    def execute(argv,*a,**kw):
        calls.append(argv);return SimpleNamespace(returncode=0,stdout='Verification success!')
    monkeypatch.setattr(arith,'execute',execute)
    assert arith.prove_aig(tmp_path/'x.aag','[2]+[2]',False,tmp_path,1,'arisca')['status']=='equiv'
    assert '--portfolio' not in calls[0]
    monkeypatch.setenv('NETX_ARISCA_MODE','portfolio')
    arith.prove_aig(tmp_path/'x.aag','[2]+[2]',False,tmp_path,1,'arisca')
    assert '--portfolio' in calls[1]


def test_declaration_cast_lowering_matches_ast_and_cost():
    from exp.rtl_cost import source_cost
    original=parse_verilog_netlist('''module top(a,b,y);input [2:0] a,b;output [4:0] y;
assign y[0]=a[0];assign y[1]=a[1];assign y[2]=a[2];assign y[3]=b[0];assign y[4]=b[1];endmodule''')
    a,b=ast.Var('a'),ast.Var('b')
    forms=[ast.Mod2k(ast.Sub(a,b),3,True),ast.Mod2k(ast.Sub(a,b),3,False),
           ast.Add(ast.Cmp('<',a,b),ast.Const(-2)),ast.Add(ast.Eq(a,b),ast.Ne(a,b)),
           ast.Concat(((ast.Mod2k(a,2,True),2),(b,3))),ast.Slice(ast.Sub(a,b),3,1)]
    for expr in forms:
        specs={'y':(expr,5,False)}
        text=ast.expr_to_verilog('top',original.in_words,specs,{'a'})
        assert verify_export(original,text,specs,{'a'})['status']=='proved',text
    expr=ast.Cmp('>',a,ast.Add(b,ast.Mod2k(a,3,True)))
    text=ast.expr_to_verilog('top',original.in_words,{'y':(expr,5,False)})
    assert source_cost(text,top='top')['cost']==2


def test_abc_nonzero_exit_is_not_a_certificate(monkeypatch):
    from types import SimpleNamespace
    from netx.verify import cec
    monkeypatch.setattr(cec.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=1,stdout='Networks are equivalent',stderr=''))
    assert cec._abc_cec('a.aig','b.aig',1)[0]=='error'


def test_sca_constant_encoding_preserves_all_input_patterns(tmp_path):
    from itertools import product
    import numpy as np
    from netx.circuit.aiger import parse_aiger
    from netx.circuit.sim import simulate
    from netx.verify.sca import write_aag
    original=parse_verilog_netlist('''module top(a,b,y);input a,b;output [3:0] y;
assign y[0]=1'b0;assign y[1]=1'b1;and g(y[2],a,b);xor h(y[3],a,1'b1);endmodule''')
    file=tmp_path/'constant.aag';outs,_=write_aag(original,original.in_words,original.out_words[0],0,file)
    assert all(o>1 for o in outs)  # backend never sees a literal-constant PO
    rewritten=parse_aiger(str(file))
    for values in product((0,1),repeat=2):
        old=simulate(original,{b:np.array([v],dtype=np.uint64) for b,v in zip(original.pis,values)},1)
        new=simulate(rewritten,{b:np.array([v],dtype=np.uint64) for b,v in zip(rewritten.pis,values)},1)
        assert [int(old[b][0]) & 1 for b in original.pos]==[int(new[b][0]) & 1 for b in rewritten.pos]
