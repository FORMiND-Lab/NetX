// case: benchmarks/iccad22/testcase/test13/top_primitive.v
// shared_cost: 15
// out4 [verified] = (in2 < in7)
// out5 [verified] = (in1 < in2)
// out1 [verified] = ((in3 ? (in2 - in1) : (in1 - in2)) < (in5 ? (in7 - in2) : (in2 - in7)))
// out2 [verified] = ((in10 ? (in2 - in1) : (in1 - in2)) < (in8 ? (in7 - in2) : (in2 - in7)))
// out3 [verified] = ((in14 ? (in2 - in1) : (in1 - in2)) < (in12 ? (in7 - in2) : (in2 - in7)))
module top(
  in1, in2, in7, in3, in4, in5, in6, in8, in9, in10, in11, in12, in13, in14, in15, out4, out5, out1, out2, out3);
  input [11:0] in1;
  wire signed [127:0] in1$x = $signed(in1);
  input [11:0] in2;
  wire signed [127:0] in2$x = $signed(in2);
  input [11:0] in7;
  wire signed [127:0] in7$x = $signed(in7);
  input in3;
  wire signed [127:0] in3$x = {{127{1'b0}}, in3};
  input in4;
  wire signed [127:0] in4$x = {{127{1'b0}}, in4};
  input in5;
  wire signed [127:0] in5$x = {{127{1'b0}}, in5};
  input in6;
  wire signed [127:0] in6$x = {{127{1'b0}}, in6};
  input in8;
  wire signed [127:0] in8$x = {{127{1'b0}}, in8};
  input in9;
  wire signed [127:0] in9$x = {{127{1'b0}}, in9};
  input in10;
  wire signed [127:0] in10$x = {{127{1'b0}}, in10};
  input in11;
  wire signed [127:0] in11$x = {{127{1'b0}}, in11};
  input in12;
  wire signed [127:0] in12$x = {{127{1'b0}}, in12};
  input in13;
  wire signed [127:0] in13$x = {{127{1'b0}}, in13};
  input in14;
  wire signed [127:0] in14$x = {{127{1'b0}}, in14};
  input in15;
  wire signed [127:0] in15$x = {{127{1'b0}}, in15};
  output out4;
  output out5;
  output out1;
  output out2;
  output out3;
  wire signed [127:0] out4$full = $signed({{127{1'b0}}, in2$x < in7$x});
  assign out4 = out4$full[0:0];
  wire signed [127:0] out5$full = $signed({{127{1'b0}}, in1$x < in2$x});
  assign out5 = out5$full[0:0];
  wire signed [127:0] out1$full = $signed({{127{1'b0}}, ((in3$x != 128'sd0) ? (in2$x - in1$x) : (in1$x - in2$x)) < ((in5$x != 128'sd0) ? (in7$x - in2$x) : (in2$x - in7$x))});
  assign out1 = out1$full[0:0];
  wire signed [127:0] out2$full = $signed({{127{1'b0}}, ((in10$x != 128'sd0) ? (in2$x - in1$x) : (in1$x - in2$x)) < ((in8$x != 128'sd0) ? (in7$x - in2$x) : (in2$x - in7$x))});
  assign out2 = out2$full[0:0];
  wire signed [127:0] out3$full = $signed({{127{1'b0}}, ((in14$x != 128'sd0) ? (in2$x - in1$x) : (in1$x - in2$x)) < ((in12$x != 128'sd0) ? (in7$x - in2$x) : (in2$x - in7$x))});
  assign out3 = out3$full[0:0];
endmodule
