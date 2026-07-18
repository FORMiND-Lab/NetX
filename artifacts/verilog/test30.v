// case: test30  flow: wolfex
// shared_cost: 18
// out1 [presumed] cost=18
module top(
  in1, in2, in5, in8, in9, in12, in13, in16, in17, in20, in21, in24, in25, in3, in4, in6, in7, in10, in11, in14, in15, in18, in19, in22, in23, out1);
  input [15:0] in1;
  wire signed [127:0] in1$x = {{112{1'b0}}, in1};
  input [15:0] in2;
  wire signed [127:0] in2$x = {{112{1'b0}}, in2};
  input [15:0] in5;
  wire signed [127:0] in5$x = {{112{1'b0}}, in5};
  input [15:0] in8;
  wire signed [127:0] in8$x = {{112{1'b0}}, in8};
  input [15:0] in9;
  wire signed [127:0] in9$x = {{112{1'b0}}, in9};
  input [15:0] in12;
  wire signed [127:0] in12$x = {{112{1'b0}}, in12};
  input [15:0] in13;
  wire signed [127:0] in13$x = {{112{1'b0}}, in13};
  input [15:0] in16;
  wire signed [127:0] in16$x = {{112{1'b0}}, in16};
  input [15:0] in17;
  wire signed [127:0] in17$x = {{112{1'b0}}, in17};
  input [15:0] in20;
  wire signed [127:0] in20$x = {{112{1'b0}}, in20};
  input [15:0] in21;
  wire signed [127:0] in21$x = {{112{1'b0}}, in21};
  input [15:0] in24;
  wire signed [127:0] in24$x = {{112{1'b0}}, in24};
  input [15:0] in25;
  wire signed [127:0] in25$x = {{112{1'b0}}, in25};
  input in3;
  wire signed [127:0] in3$x = {{127{1'b0}}, in3};
  input in4;
  wire signed [127:0] in4$x = {{127{1'b0}}, in4};
  input in6;
  wire signed [127:0] in6$x = {{127{1'b0}}, in6};
  input in7;
  wire signed [127:0] in7$x = {{127{1'b0}}, in7};
  input in10;
  wire signed [127:0] in10$x = {{127{1'b0}}, in10};
  input in11;
  wire signed [127:0] in11$x = {{127{1'b0}}, in11};
  input in14;
  wire signed [127:0] in14$x = {{127{1'b0}}, in14};
  input in15;
  wire signed [127:0] in15$x = {{127{1'b0}}, in15};
  input in18;
  wire signed [127:0] in18$x = {{127{1'b0}}, in18};
  input in19;
  wire signed [127:0] in19$x = {{127{1'b0}}, in19};
  input in22;
  wire signed [127:0] in22$x = {{127{1'b0}}, in22};
  input in23;
  wire signed [127:0] in23$x = {{127{1'b0}}, in23};
  output [31:0] out1;
  wire signed [127:0] out1$full = ((((((((in3$x != 128'sd0) ? 128'sd0 : (in1$x * in2$x)) + ((in6$x != 128'sd0) ? 128'sd0 : (in8$x * in9$x))) + ((in10$x != 128'sd0) ? 128'sd0 : (in12$x * in13$x))) + ((in14$x != 128'sd0) ? 128'sd0 : (in16$x * in17$x))) + ((in18$x != 128'sd0) ? 128'sd0 : (in20$x * in21$x))) + ((in22$x != 128'sd0) ? 128'sd0 : (in24$x * in25$x))) + in5$x);
  assign out1 = out1$full[31:0];
endmodule
