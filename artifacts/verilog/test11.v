// case: test11  flow: wolfex
// shared_cost: 3
// out2 [presumed] cost=1
// out1 [verified] cost=2
module top(
  in1, in2, in3, out2, out1);
  input [7:0] in1;
  wire signed [24:0] in1$x = {{17{1'b0}}, in1};
  input [7:0] in2;
  wire signed [24:0] in2$x = {{17{1'b0}}, in2};
  input [7:0] in3;
  wire signed [24:0] in3$x = {{17{1'b0}}, in3};
  output [15:0] out2;
  output [23:0] out1;
  wire signed [24:0] out2$full = (in3$x * in1$x);
  assign out2 = out2$full[15:0];
  wire signed [24:0] out1$full = (in1$x * in1$x * in1$x);
  assign out1 = out1$full[23:0];
endmodule
