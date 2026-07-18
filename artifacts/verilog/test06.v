// case: test06  flow: wolfex
// shared_cost: 3
// out1 [presumed] cost=3
module top(
  in1, in2, in3, out1);
  input [31:0] in1;
  wire signed [65:0] in1$x = {{34{1'b0}}, in1};
  input [31:0] in2;
  wire signed [65:0] in2$x = {{34{1'b0}}, in2};
  input [31:0] in3;
  wire signed [65:0] in3$x = {{34{1'b0}}, in3};
  output [64:0] out1;
  wire signed [65:0] out1$full = (((in1$x * in1$x) + in2$x) + in3$x);
  assign out1 = out1$full[64:0];
endmodule
