// case: test23  flow: wolfex
// shared_cost: 7
// out1 [verified] cost=1
// out2 [verified] cost=7
module top(
  in1, in5, in2, in3, in4, out1, out2);
  input [25:0] in1;
  wire signed [127:0] in1$x = {{102{1'b0}}, in1};
  input [25:0] in5;
  wire signed [127:0] in5$x = {{102{1'b0}}, in5};
  input in2;
  wire signed [127:0] in2$x = {{127{1'b0}}, in2};
  input in3;
  wire signed [127:0] in3$x = {{127{1'b0}}, in3};
  input in4;
  wire signed [127:0] in4$x = {{127{1'b0}}, in4};
  output [25:0] out1;
  output [25:0] out2;
  wire signed [127:0] out1$full = (in2$x + in1$x);
  assign out1 = out1$full[25:0];
  wire signed [127:0] out2$full = (in5$x + ((in2$x != 128'sd0) ? ((in3$x != 128'sd0) ? -128'sd33554433 : (in2$x + in1$x)) : ((in3$x != 128'sd0) ? (-128'sd33554433 + ((in3$x != 128'sd0) ? 128'sd0 : in1$x)) : ((in3$x != 128'sd0) ? 128'sd0 : in1$x))));
  assign out2 = out2$full[25:0];
endmodule
