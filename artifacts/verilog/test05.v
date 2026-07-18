// case: test05  flow: wolfex
// shared_cost: 6
// out1 [presumed] cost=6
module top(
  in1, in2, in3, in4, out1);
  input [15:0] in1;
  wire signed [34:0] in1$x = {{19{1'b0}}, in1};
  input [15:0] in2;
  wire signed [34:0] in2$x = {{19{1'b0}}, in2};
  input [15:0] in3;
  wire signed [34:0] in3$x = {{19{1'b0}}, in3};
  input [15:0] in4;
  wire signed [34:0] in4$x = {{19{1'b0}}, in4};
  output [33:0] out1;
  wire signed [34:0] out1$full = ((((35'sd123 * in1$x) + (35'sd456 * in2$x)) + in3$x) + (35'sd789 * in4$x));
  assign out1 = out1$full[33:0];
endmodule
