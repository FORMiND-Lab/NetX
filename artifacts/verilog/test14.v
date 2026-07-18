// case: test14  flow: wolfex
// shared_cost: 2
// out1 [verified] cost=2
module top(
  in1, in2, in3, out1);
  input [2:0] in1;
  wire signed [127:0] in1$x = {{125{1'b0}}, in1};
  input [3:0] in2;
  wire signed [127:0] in2$x = {{124{1'b0}}, in2};
  input [8:0] in3;
  wire signed [127:0] in3$x = $signed(in3);
  output out1;
  wire signed [127:0] out1$full = $signed({{127{1'b0}}, in1$x > (in2$x + in3$x)});
  assign out1 = out1$full[0:0];
endmodule
