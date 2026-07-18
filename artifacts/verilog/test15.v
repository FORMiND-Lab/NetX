// case: test15  flow: wolfex
// shared_cost: 11
// out1 [presumed] cost=2
// out2 [presumed] cost=3
// out3 [presumed] cost=9
module top(
  in1, in2, in3, in7, in9, in4, in5, in6, in8, in10, in11, out1, out2, out3);
  input [12:0] in1;
  wire signed [127:0] in1$x = {{115{1'b0}}, in1};
  input [17:0] in2;
  wire signed [127:0] in2$x = {{110{1'b0}}, in2};
  input [31:0] in3;
  wire signed [127:0] in3$x = {{96{1'b0}}, in3};
  input [31:0] in7;
  wire signed [127:0] in7$x = {{96{1'b0}}, in7};
  input [31:0] in9;
  wire signed [127:0] in9$x = {{96{1'b0}}, in9};
  input in4;
  wire signed [127:0] in4$x = {{127{1'b0}}, in4};
  input in5;
  wire signed [127:0] in5$x = {{127{1'b0}}, in5};
  input in6;
  wire signed [127:0] in6$x = {{127{1'b0}}, in6};
  input in8;
  wire signed [127:0] in8$x = {{127{1'b0}}, in8};
  input [4:0] in10;
  wire signed [127:0] in10$x = {{123{1'b0}}, in10};
  input [15:0] in11;
  wire signed [127:0] in11$x = {{112{1'b0}}, in11};
  output [32:0] out1;
  output [31:0] out2;
  output [31:0] out3;
  wire signed [127:0] out1$full = ((in2$x * in1$x) + in3$x);
  assign out1 = out1$full[32:0];
  wire signed [127:0] out2$full = (128'sd64 + ((in2$x * in1$x) + in3$x));
  assign out2 = out2$full[31:0];
  wire signed [127:0] out3$full = (in11$x + ((in5$x != 128'sd0) ? ((in4$x != 128'sd0) ? (128'sd64 + ((in2$x * in1$x) + in3$x)) : ((in2$x * in1$x) + in3$x)) : ((in4$x != 128'sd0) ? (128'sd64 + ((in2$x * in1$x) + in3$x)) : ((in6$x != 128'sd0) ? ((in1$x * in10$x) + in9$x) : in7$x))));
  assign out3 = out3$full[31:0];
endmodule
