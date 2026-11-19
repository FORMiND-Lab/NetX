module top(
  in1, in2, in3, out1, out2);
  input [15:0] in1;
  wire signed [32:0] in1$x = in1;
  input [15:0] in2;
  wire signed [32:0] in2$x = in2;
  input [15:0] in3;
  wire signed [32:0] in3$x = in3;
  output [31:0] out1;
  output [31:0] out2;
  wire signed [32:0] netx_t0 = (in1$x * in2$x);
  wire signed [32:0] netx_t1 = (netx_t0 + in3$x);
  wire signed [32:0] out1$full = (netx_t1 + 33'sd1);
  assign out1 = out1$full;
  wire signed [32:0] out2$full = (netx_t1 - 33'sd1);
  assign out2 = out2$full;
endmodule