// case: test16  flow: wolfex
// shared_cost: 6
// out2 [verified] cost=2
// out3 [verified] cost=2
// out1 [verified] cost=1
// out4 [verified] cost=2
module top(
  in1, in2, in3, in4, out2, out3, out1, out4);
  input [33:0] in1;
  wire signed [127:0] in1$x = {{94{1'b0}}, in1};
  input [34:0] in2;
  wire signed [127:0] in2$x = $signed(in2);
  input [34:0] in3;
  wire signed [127:0] in3$x = {{93{1'b0}}, in3};
  input [34:0] in4;
  wire signed [127:0] in4$x = $signed(in4);
  output out2;
  output out3;
  output out1;
  output out4;
  wire signed [127:0] out2$full = $signed({{127{1'b0}}, ((in1$x - in3$x) & 128'sd34359738367) == 128'sd1});
  assign out2 = out2$full[0:0];
  wire signed [127:0] out3$full = $signed({{127{1'b0}}, ((in1$x - in4$x) & 128'sd34359738367) == 128'sd1});
  assign out3 = out3$full[0:0];
  wire signed [127:0] out1$full = $signed({{127{1'b0}}, in1$x > in2$x});
  assign out1 = out1$full[0:0];
  wire signed [127:0] out4$full = $signed({{127{1'b0}}, (in1$x - in4$x) > 128'sd1});
  assign out4 = out4$full[0:0];
endmodule
