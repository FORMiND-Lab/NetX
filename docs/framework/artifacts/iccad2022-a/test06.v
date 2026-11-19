module top(
  in1, in2, in3, out1);
  input [31:0] in1;
  wire signed [65:0] in1$x = in1;
  input [31:0] in2;
  wire signed [65:0] in2$x = in2;
  input [31:0] in3;
  wire signed [65:0] in3$x = in3;
  output [64:0] out1;
  wire [63:0] netx_t0 = in1 * in1;
  wire signed [65:0] netx_t1 = netx_t0;
  wire signed [65:0] out1$full = ((netx_t1 + in3$x) + in2$x);
  assign out1 = out1$full;
endmodule