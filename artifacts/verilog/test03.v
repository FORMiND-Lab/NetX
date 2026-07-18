// case: test03  flow: wolfex
// shared_cost: 3
// out1 [verified] cost=3
module top(
  in1, in2, in3, out1);
  input [18:0] in1;
  wire signed [20:0] in1$x = {{2{1'b0}}, in1};
  input [18:0] in2;
  wire signed [20:0] in2$x = {{2{1'b0}}, in2};
  input [18:0] in3;
  wire signed [20:0] in3$x = {{2{1'b0}}, in3};
  output [19:0] out1;
  wire signed [20:0] out1$full = (((in1$x + in2$x) + in3$x) + 21'sd102);
  assign out1 = out1$full[19:0];
endmodule
