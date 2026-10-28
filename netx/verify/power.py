"""Exact finite-width lowering of Yosys $pow with constant nonnegative B.

Binary exponentiation is performed modulo 2^Y_WIDTH, after extending A using
its declared signedness. A dynamic or negative exponent leaves $pow unmapped.
This changes the verification circuit, never the submitted source RTL/cost.
"""
CONSTANT_POWER_MAP = r'''
(* techmap_celltype = "$pow" *)
module netx_constant_power (A, B, Y);
  parameter A_SIGNED = 0;
  parameter B_SIGNED = 0;
  parameter A_WIDTH = 1;
  parameter B_WIDTH = 1;
  parameter Y_WIDTH = 1;
  parameter [B_WIDTH-1:0] _TECHMAP_CONSTMSK_B_ = 0;
  parameter [B_WIDTH-1:0] _TECHMAP_CONSTVAL_B_ = 0;
  input [A_WIDTH-1:0] A;
  input [B_WIDTH-1:0] B;
  output [Y_WIDTH-1:0] Y;
  wire _TECHMAP_FAIL_ =
      (_TECHMAP_CONSTMSK_B_ != {B_WIDTH{1'b1}}) ||
      (B_SIGNED && _TECHMAP_CONSTVAL_B_[B_WIDTH-1]);
  wire [Y_WIDTH-1:0] base [0:B_WIDTH];
  wire [Y_WIDTH-1:0] product [0:B_WIDTH];
  generate
    if (A_SIGNED) assign base[0] = $signed(A);
    else assign base[0] = A;
  endgenerate
  assign product[0] = 1;
  genvar i;
  generate for (i=0; i<B_WIDTH; i=i+1) begin: stage
    assign base[i+1] = base[i] * base[i];
    if (_TECHMAP_CONSTVAL_B_[i])
      assign product[i+1] = product[i] * base[i];
    else assign product[i+1] = product[i];
  end endgenerate
  assign Y = product[B_WIDTH];
endmodule
'''
