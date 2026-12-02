from types import SimpleNamespace
import pytest
from exp.rtl_cost import source_cost,gate_reduction
from netx.providers.rtl_cost import audit_result
from benchmarks.preflight import reverse_cost


def bus_buffers():
    return 'module top(input [19:0] a, output [19:0] y);'+''.join(
        f'buf b{i}(y[{i}],a[{i}]);' for i in range(20))+'endmodule'


def test_gate_pin_selections_never_inflate_contest_denominator(tmp_path):
    original=source_cost(bus_buffers(),top='top')
    assert original['cost_by_operator']=={'primitive':20,'select':40}
    assert original['cost']==60
    accepted=gate_reduction(6,original)
    assert accepted['original_gate_count']==20 and accepted['passes_reduction_threshold']
    assert accepted['reduction']==pytest.approx(.7)
    assert not gate_reduction(7,original)['passes_reduction_threshold']
    # Equivalent deliberately verbose RTL: old source-cost denominator admits
    # nine additions, but the official gate-count denominator must reject it.
    candidate='module top(input [19:0] a, output [19:0] y); assign y=a'+'+0'*9+'; endmodule'
    assert source_cost(candidate,top='top')['cost']==9 and 9<=.3*original['cost']
    path=tmp_path/'original.v';path.write_text(bus_buffers())
    r=audit_result(SimpleNamespace(path=path),{'status':'proved','artifact_status':'proved','candidate_verilog':candidate})
    assert r['status']=='proved' and r['quality_accepted'] is False
    assert r['rtl_cost_audit']['original_cost']==60 and r['rtl_cost_audit']['original_gate_count']==20
    assert reverse_cost(candidate,path)['passes_reduction_threshold'] is False


@pytest.mark.parametrize('source',[
    'module top(input [3:0] a,b,output [3:0] y);assign y=a&b;endmodule',
    'module top(input a,output y);assign y=a;endmodule',
    'module inner(input a,output y);buf b(y,a);endmodule module top(input a,output y);inner u(a,y);endmodule',
])
def test_unsupported_input_has_no_invented_gate_denominator(source):
    with pytest.raises(ValueError):gate_reduction(0,source_cost(source,top='top'))


def test_public_input_count_matches_independent_scalar_instance_scan():
    import re
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]/'benchmarks/iccad22/testcase'
    counts=[]
    for path in sorted(root.glob('test*/top_primitive.v')):
        text=path.read_text();audit=source_cost(text,top='top')
        count=len(re.findall(r'^\s*(?:and|or|nand|nor|not|buf|xor|xnor)\s+\w+\s*\(',text,re.M))
        assert gate_reduction(0,audit)['original_gate_count']==count>0
        counts.append(count)
    assert len(counts)==30


def test_repeat_loop_unrolls_constant_count_and_rejects_runtime_count():
    const_repeat = (
        "module top(input [7:0] a, output reg [7:0] y);\n"
        "  always @* begin\n"
        "    y = a;\n"
        "    repeat (4) begin\n"
        "      y = y + 8'd1;\n"
        "    end\n"
        "  end\n"
        "endmodule\n"
    )
    audit = source_cost(const_repeat, top="top")
    assert audit["cost"] == 4 and audit["cost_by_operator"] == {"+": 4}

    zero_repeat = (
        "module top(input [7:0] a, output reg [7:0] y);\n"
        "  always @* begin\n"
        "    y = a;\n"
        "    repeat (0) y = y + 8'd1;\n"
        "  end\n"
        "endmodule\n"
    )
    assert source_cost(zero_repeat, top="top")["cost"] == 0

    runtime_repeat = (
        "module top(input [7:0] a, input [2:0] n, output reg [7:0] y);\n"
        "  always @* begin\n"
        "    y = a;\n"
        "    repeat (n) y = y + 8'd1;\n"
        "  end\n"
        "endmodule\n"
    )
    with pytest.raises(ValueError, match="runtime-dependent loop"):
        source_cost(runtime_repeat, top="top")

