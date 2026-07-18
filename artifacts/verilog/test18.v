// case: test18  flow: wolfex
// shared_cost: 6
// out1 [verified] cost=2
// out3 [verified] cost=2
// out5 [verified] cost=2
// out2 [verified] cost=1
// out4 [verified] cost=1
module top(
  in1, in2, in3, in5, in4, in6, out1, out3, out5, out2, out4);
  input [1:0] in1;
  wire signed [127:0] in1$x = {{126{1'b0}}, in1};
  input [1:0] in2;
  wire signed [127:0] in2$x = {{126{1'b0}}, in2};
  input [4:0] in3;
  wire signed [127:0] in3$x = $signed(in3);
  input [4:0] in5;
  wire signed [127:0] in5$x = $signed(in5);
  input [2:0] in4;
  wire signed [127:0] in4$x = {{125{1'b0}}, in4};
  input [2:0] in6;
  wire signed [127:0] in6$x = {{125{1'b0}}, in6};
  output [4:0] out1;
  output [4:0] out3;
  output [4:0] out5;
  output out2;
  output out4;
  wire signed [127:0] out1$full = (in2$x + ((128'sd1 - in1$x) & 128'sd7));
  assign out1 = out1$full[4:0];
  wire signed [127:0] out3$full = (in4$x + ((128'sd1 - in1$x) & 128'sd7));
  assign out3 = out3$full[4:0];
  wire signed [127:0] out5$full = (in6$x + ((128'sd1 - in1$x) & 128'sd7));
  assign out5 = out5$full[4:0];
  wire signed [127:0] out2$full = $signed({{127{1'b0}}, in3$x > (in2$x + ((128'sd1 - in1$x) & 128'sd7))});
  assign out2 = out2$full[0:0];
  wire signed [127:0] out4$full = $signed({{127{1'b0}}, in5$x > (in4$x + ((128'sd1 - in1$x) & 128'sd7))});
  assign out4 = out4$full[0:0];
endmodule
