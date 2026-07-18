// case: test02  flow: wolfex
// shared_cost: 2
// out1 [verified] cost=2
module top(
  in1, in2, in3, out1);
  input [3:0] in1;
  wire signed [4:0] in1$x = {{1{1'b0}}, in1};
  input [3:0] in2;
  wire signed [4:0] in2$x = {{1{1'b0}}, in2};
  input [3:0] in3;
  wire signed [4:0] in3$x = {{1{1'b0}}, in3};
  output [3:0] out1;
  wire signed [4:0] out1$full = ((in2$x * in1$x) + in3$x);
  assign out1 = out1$full[3:0];
endmodule
