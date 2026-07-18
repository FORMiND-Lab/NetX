// case: test10  flow: wolfex
// shared_cost: 4
// out1 [presumed] cost=3
// out2 [presumed] cost=1
module top(
  in1, in2, in3, out1, out2);
  input [15:0] in1;
  wire signed [32:0] in1$x = {{17{1'b0}}, in1};
  input [15:0] in2;
  wire signed [32:0] in2$x = {{17{1'b0}}, in2};
  input [15:0] in3;
  wire signed [32:0] in3$x = {{17{1'b0}}, in3};
  output [31:0] out1;
  output [31:0] out2;
  wire signed [32:0] out1$full = ((in3$x + (in1$x * in2$x)) + 33'sd1);
  assign out1 = out1$full[31:0];
  wire signed [32:0] out2$full = (((in3$x + (in1$x * in2$x)) + 33'sd1) - 33'sd2);
  assign out2 = out2$full[31:0];
endmodule
