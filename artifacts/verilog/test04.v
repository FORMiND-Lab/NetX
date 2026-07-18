// case: test04  flow: wolfex
// shared_cost: 6
// out1 [verified] cost=1
// out2 [verified] cost=2
// out3 [presumed] cost=4
module top(
  in1, in2, in3, in4, in5, out1, out2, out3);
  input [15:0] in1;
  wire signed [34:0] in1$x = {{19{1'b0}}, in1};
  input [15:0] in2;
  wire signed [34:0] in2$x = {{19{1'b0}}, in2};
  input [15:0] in3;
  wire signed [34:0] in3$x = {{19{1'b0}}, in3};
  input [15:0] in4;
  wire signed [34:0] in4$x = {{19{1'b0}}, in4};
  input [15:0] in5;
  wire signed [34:0] in5$x = {{19{1'b0}}, in5};
  output [16:0] out1;
  output [16:0] out2;
  output [33:0] out3;
  wire signed [34:0] out1$full = (in1$x + in2$x);
  assign out1 = out1$full[16:0];
  wire signed [34:0] out2$full = (in3$x - (in1$x + in2$x));
  assign out2 = out2$full[16:0];
  wire signed [34:0] out3$full = ((in1$x * ((in3$x + in2$x) + in4$x)) + in5$x);
  assign out3 = out3$full[33:0];
endmodule
