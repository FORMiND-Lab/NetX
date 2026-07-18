// case: benchmarks/iccad22/testcase/test17/top_primitive.v
// shared_cost: 7
// out1 [verified] = (in2 - (2 + in1))
// out4 [verified] = (in3 - (2 + in1))
// out2 [verified] = (out1 > 7)
// out5 [verified] = (out4 > 7)
// out3 [verified] = (out1 < -4)
// out6 [verified] = (out4 < -4)
module top(
  in1, in2, in3, out1, out4, out2, out5, out3, out6);
  input [30:0] in1;
  wire signed [127:0] in1$x = {{97{1'b0}}, in1};
  input [31:0] in2;
  wire signed [127:0] in2$x = {{96{1'b0}}, in2};
  input [31:0] in3;
  wire signed [127:0] in3$x = {{96{1'b0}}, in3};
  output [32:0] out1;
  output [32:0] out4;
  output out2;
  output out5;
  output out3;
  output out6;
  wire signed [127:0] out1$full = (in2$x - (128'sd2 + in1$x));
  assign out1 = out1$full[32:0];
  wire signed [127:0] out4$full = (in3$x - (128'sd2 + in1$x));
  assign out4 = out4$full[32:0];
  wire signed [127:0] out2$full = $signed({{127{1'b0}}, (in2$x - (128'sd2 + in1$x)) > 128'sd7});
  assign out2 = out2$full[0:0];
  wire signed [127:0] out5$full = $signed({{127{1'b0}}, (in3$x - (128'sd2 + in1$x)) > 128'sd7});
  assign out5 = out5$full[0:0];
  wire signed [127:0] out3$full = $signed({{127{1'b0}}, (in2$x - (128'sd2 + in1$x)) < -128'sd4});
  assign out3 = out3$full[0:0];
  wire signed [127:0] out6$full = $signed({{127{1'b0}}, (in3$x - (128'sd2 + in1$x)) < -128'sd4});
  assign out6 = out6$full[0:0];
endmodule
