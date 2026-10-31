"""Shared lowering must bind actual source and retain every proof boundary."""
import pytest
from netx.expr import ast
from netx.verify.affine_rtl import ComponentFrontend, prove, Unsupported
from netx.verify.cec import check_expr, _to_aig
from netx.circuit.aiger import parse_aiger

TEXT = """module first(a,y);input [3:0] a;output [7:0] y;assign y=a+3;endmodule
module second(a,b,y);input [3:0] a,b;output [7:0] y;assign y=a*b;endmodule"""


def test_shared_source_affine_and_nonlinear_actual_components(tmp_path):
    frontend = ComponentFrontend(TEXT)
    e = ast.Add(ast.Var('a'), ast.Const(3))
    result = prove(TEXT, 'first', 'y', 8, {'a': 4}, e, frontend=frontend)
    assert result['status'] == 'proved'
    assert result['artifact_sha256'] == frontend.artifact_sha256
    # One cached parse also lowers a nonlinear module for the real fallback.
    aig = tmp_path / 'second.aig'
    frontend.to_aig(TEXT, 'second', aig, 10)
    nl = parse_aiger(str(aig))
    assert check_expr(nl, nl.out_words[0], ast.Mul(ast.Var('a'), ast.Var('b'))).status == 'equiv'
    wrong = prove(TEXT, 'first', 'y', 8, {'a': 4}, ast.Add(ast.Var('a'), ast.Const(2)), frontend=frontend)
    assert wrong['status'] == 'refuted'
    assert frontend.shared_lowerings == 1 and frontend.standalone_lowerings == 0


def test_changed_source_cannot_reuse_cached_module(tmp_path):
    frontend = ComponentFrontend(TEXT)
    frontend.module(TEXT, 'first', 10)
    changed = TEXT.replace('a+3', 'a+4')
    e = ast.Add(ast.Var('a'), ast.Const(3))
    assert prove(changed, 'first', 'y', 8, {'a': 4}, e, frontend=frontend)['status'] == 'unknown'
    with pytest.raises(Unsupported, match='source mismatch'):
        frontend.to_aig(changed, 'first', tmp_path / 'wrong.aig', 10)
    assert not (tmp_path / 'wrong.aig').exists()
    assert prove(changed, 'first', 'y', 8, {'a': 4}, e, frontend=ComponentFrontend(changed))['status'] == 'refuted'


def test_parameterized_hierarchy_retains_elaboration(tmp_path):
    text = """module leaf #(parameter K=1)(a,y);input [3:0] a;output [7:0] y;assign y=K*a;endmodule
module outer(a,y);input [3:0] a;output [7:0] y;leaf #(.K(7)) instance0(a,y);endmodule"""
    frontend = ComponentFrontend(text)
    e = ast.Mul(ast.Const(7), ast.Var('a'))
    result = prove(text, 'outer', 'y', 8, {'a':4}, e, frontend=frontend)
    assert result['status'] == 'proved', result
    aig = tmp_path / 'outer.aig';frontend.to_aig(text, 'outer', aig, 10)
    nl = parse_aiger(str(aig))
    assert check_expr(nl,nl.out_words[0],e).status == 'equiv'
    assert frontend.shared_lowerings == 1 and frontend.standalone_lowerings == 1


@pytest.mark.parametrize('body', [
    "assign y=8'bxxxxxxxx;",
    'reg [7:0] state;always @(posedge a[0]) state<=a;assign y=state;',
    'wire [7:0] feedback;assign feedback=feedback+a;assign y=feedback;',
])
def test_shared_frontend_does_not_accept_unsupported_semantics(body):
    text = 'module top(a,y);input [3:0] a;output [7:0] y;' + body + 'endmodule'
    result = prove(text, 'top', 'y', 8, {'a':4}, ast.Var('a'), frontend=ComponentFrontend(text))
    assert result['status'] == 'unknown', result


def test_json_lowering_rejects_unknown_format(tmp_path):
    with pytest.raises(ValueError, match='input format'):
        _to_aig('unused', str(tmp_path/'out.aig'), 'top', 1, source_format='untrusted-command')
