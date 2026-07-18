// case: benchmarks/iccad22/testcase/test28/top_primitive.v
// shared_cost: 29
// out1 [presumed] = ((((in2 * in2) + (in3 * in3)) + (in4 * in4)) < (((in5 * in5) + (in6 * in6)) + (in7 * in7)))
// out2 [presumed] = ((((in1 * in1) + (in2 * in2)) + (in3 * in3)) < (((in6 * in6) + (in7 * in7)) + (in8 * in8)))
// out3 [presumed] = ((((in6 * in6) + (in7 * in7)) + (in8 * in8)) > (((in9 * in9) + (in10 * in10)) + (in11 * in11)))
// out4 [presumed] = ((((in2 * in2) + (in3 * in3)) + (in4 * in4)) < (((in10 * in10) + (in11 * in11)) + (in12 * in12)))
// out5 [presumed] = ((((in5 * in5) + (in6 * in6)) + (in7 * in7)) > (((in10 * in10) + (in11 * in11)) + (in12 * in12)))
// out6 [presumed] = ((((in1 * in1) + (in2 * in2)) + (in3 * in3)) < (((in9 * in9) + (in10 * in10)) + (in11 * in11)))
module top(
  in1, in2, in3, in4, in5, in6, in7, in8, in9, in10, in11, in12, out1, out2, out3, out4, out5, out6);
  input [10:0] in1;
  wire signed [127:0] in1$x = {{117{1'b0}}, in1};
  input [10:0] in2;
  wire signed [127:0] in2$x = {{117{1'b0}}, in2};
  input [10:0] in3;
  wire signed [127:0] in3$x = {{117{1'b0}}, in3};
  input [10:0] in4;
  wire signed [127:0] in4$x = {{117{1'b0}}, in4};
  input [10:0] in5;
  wire signed [127:0] in5$x = {{117{1'b0}}, in5};
  input [10:0] in6;
  wire signed [127:0] in6$x = {{117{1'b0}}, in6};
  input [10:0] in7;
  wire signed [127:0] in7$x = {{117{1'b0}}, in7};
  input [10:0] in8;
  wire signed [127:0] in8$x = {{117{1'b0}}, in8};
  input [10:0] in9;
  wire signed [127:0] in9$x = {{117{1'b0}}, in9};
  input [10:0] in10;
  wire signed [127:0] in10$x = {{117{1'b0}}, in10};
  input [10:0] in11;
  wire signed [127:0] in11$x = {{117{1'b0}}, in11};
  input [10:0] in12;
  wire signed [127:0] in12$x = {{117{1'b0}}, in12};
  output out1;
  output out2;
  output out3;
  output out4;
  output out5;
  output out6;
  wire signed [127:0] out1$full = $signed({{127{1'b0}}, (((in2$x * in2$x) + (in3$x * in3$x)) + (in4$x * in4$x)) < (((in5$x * in5$x) + (in6$x * in6$x)) + (in7$x * in7$x))});
  assign out1 = out1$full[0:0];
  wire signed [127:0] out2$full = $signed({{127{1'b0}}, (((in1$x * in1$x) + (in2$x * in2$x)) + (in3$x * in3$x)) < (((in6$x * in6$x) + (in7$x * in7$x)) + (in8$x * in8$x))});
  assign out2 = out2$full[0:0];
  wire signed [127:0] out3$full = $signed({{127{1'b0}}, (((in6$x * in6$x) + (in7$x * in7$x)) + (in8$x * in8$x)) > (((in9$x * in9$x) + (in10$x * in10$x)) + (in11$x * in11$x))});
  assign out3 = out3$full[0:0];
  wire signed [127:0] out4$full = $signed({{127{1'b0}}, (((in2$x * in2$x) + (in3$x * in3$x)) + (in4$x * in4$x)) < (((in10$x * in10$x) + (in11$x * in11$x)) + (in12$x * in12$x))});
  assign out4 = out4$full[0:0];
  wire signed [127:0] out5$full = $signed({{127{1'b0}}, (((in5$x * in5$x) + (in6$x * in6$x)) + (in7$x * in7$x)) > (((in10$x * in10$x) + (in11$x * in11$x)) + (in12$x * in12$x))});
  assign out5 = out5$full[0:0];
  wire signed [127:0] out6$full = $signed({{127{1'b0}}, (((in1$x * in1$x) + (in2$x * in2$x)) + (in3$x * in3$x)) < (((in9$x * in9$x) + (in10$x * in10$x)) + (in11$x * in11$x))});
  assign out6 = out6$full[0:0];
endmodule
