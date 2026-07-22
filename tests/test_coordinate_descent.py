"""Gauss-Seidel coordinate-descent joint rectification (netx/eco/coordinate_descent.py).

A fast synthetic 2-target fixture exercises the full mechanics end to end
(bootstrap seeding, per-round splicing via emit_full, patch-internal-wire
uniquification across targets, final joint CEC) without depending on the
external ICCAD-2017 benchmark clone (only unit1/unit4 are vendored in this
repo; the units that motivated this module -- unit6/10/19/20 -- are not)."""
import subprocess

import pytest

from netx.eco.session import EcoSession
from netx.eco.coordinate_descent import coordinate_descent_solve

have_abc = subprocess.run(["which", "yosys-abc"],
                          capture_output=True).returncode == 0
have_yosys = subprocess.run(["which", "yosys"],
                            capture_output=True).returncode == 0

IMPL = """\
module top ( y0 , y1 , a , b );
input a , b ;
output y0 , y1 ;
wire g1 ;
wire t_0 ;
wire t_1 ;

and ( g1 , a , b );
or ( y0 , t_0 , 1'b0 );
xor ( y1 , t_1 , a );

endmodule
"""

GOLDEN = """\
module top ( y0 , y1 , a , b );
input a , b ;
output y0 , y1 ;

xor ( y0 , a , b );
buf ( y1 , b );

endmodule
"""


@pytest.mark.skipif(not (have_abc and have_yosys),
                    reason="yosys/yosys-abc not available")
def test_coordinate_descent_two_independent_targets(tmp_path):
    impl = tmp_path / "F.v"; impl.write_text(IMPL)
    golden = tmp_path / "G.v"; golden.write_text(GOLDEN)
    s = EcoSession(str(impl), str(golden))
    assert sorted(s.targets) == ["t_0", "t_1"]
    r = coordinate_descent_solve(s, budget_s=60.0, per_target_budget_s=15.0,
                                 max_rounds=3)
    assert r["ok"], r
    assert set(r["patches"]) == {"t_0", "t_1"}
    assert r["resource_cost"] >= 0
