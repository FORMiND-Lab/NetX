"""Bounded unsigned multiplier map for certification, part of the Yosys TCB.

Row i represents A * (B mod 2^i) modulo 2^Y_WIDTH. Explicit ripple
carries expose local gate equations to polynomial proof search.
"""

UNSIGNED_ARRAY_MAP = r"""
(* techmap_celltype = "$mul" *)
module netx_unsigned_mul(A, B, Y);
  parameter A_SIGNED = 0, B_SIGNED = 0, A_WIDTH = 1, B_WIDTH = 1, Y_WIDTH = 1;
  input [A_WIDTH-1:0] A;
  input [B_WIDTH-1:0] B;
  output [Y_WIDTH-1:0] Y;
  generate
    if (!A_SIGNED && !B_SIGNED && A_WIDTH <= 32 && B_WIDTH <= 32 && Y_WIDTH <= 64) begin
      wire [Y_WIDTH-1:0] row [0:B_WIDTH];
      assign row[0] = 0;
      genvar i;
      for (i=0; i<B_WIDTH; i=i+1) begin: partial
        wire [Y_WIDTH-1:0] in = B[i] ? A : 0;
        wire [Y_WIDTH-1:0] x = row[i], y = in << i;
        wire [Y_WIDTH-1:0] c, p = x ^ y;
        wire [Y_WIDTH-1:0] cin = c << 1;
        assign c = (x & y) | (p & cin);
        assign row[i+1] = p ^ cin;
      end
      assign Y = row[B_WIDTH];
    end else begin
      wire _TECHMAP_FAIL_ = 1;
    end
  endgenerate
endmodule
"""
