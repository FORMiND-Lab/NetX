// case: test12  flow: wolfex
// shared_cost: 23
// out1 [presumed] cost=23
module top(
  in1, in2, in3, in4, in5, in6, in7, in8, in9, in10, in11, in12, in13, in14, in15, in16, in17, in18, in19, in20, in21, in22, in23, in24, out1);
  input [10:0] in1;
  wire signed [26:0] in1$x = $signed(in1);
  input [10:0] in2;
  wire signed [26:0] in2$x = $signed(in2);
  input [10:0] in3;
  wire signed [26:0] in3$x = $signed(in3);
  input [10:0] in4;
  wire signed [26:0] in4$x = $signed(in4);
  input [10:0] in5;
  wire signed [26:0] in5$x = $signed(in5);
  input [10:0] in6;
  wire signed [26:0] in6$x = $signed(in6);
  input [10:0] in7;
  wire signed [26:0] in7$x = $signed(in7);
  input [10:0] in8;
  wire signed [26:0] in8$x = $signed(in8);
  input [10:0] in9;
  wire signed [26:0] in9$x = $signed(in9);
  input [10:0] in10;
  wire signed [26:0] in10$x = $signed(in10);
  input [10:0] in11;
  wire signed [26:0] in11$x = $signed(in11);
  input [10:0] in12;
  wire signed [26:0] in12$x = $signed(in12);
  input [10:0] in13;
  wire signed [26:0] in13$x = $signed(in13);
  input [10:0] in14;
  wire signed [26:0] in14$x = $signed(in14);
  input [10:0] in15;
  wire signed [26:0] in15$x = $signed(in15);
  input [10:0] in16;
  wire signed [26:0] in16$x = $signed(in16);
  input [10:0] in17;
  wire signed [26:0] in17$x = $signed(in17);
  input [10:0] in18;
  wire signed [26:0] in18$x = $signed(in18);
  input [10:0] in19;
  wire signed [26:0] in19$x = $signed(in19);
  input [10:0] in20;
  wire signed [26:0] in20$x = $signed(in20);
  input [10:0] in21;
  wire signed [26:0] in21$x = $signed(in21);
  input [10:0] in22;
  wire signed [26:0] in22$x = $signed(in22);
  input [10:0] in23;
  wire signed [26:0] in23$x = $signed(in23);
  input [10:0] in24;
  wire signed [26:0] in24$x = $signed(in24);
  output [25:0] out1;
  wire signed [26:0] out1$full = ((((((((((((in1$x * in2$x) + (in3$x * in4$x)) + (in5$x * in6$x)) + (in7$x * in8$x)) + (in9$x * in10$x)) + (in11$x * in12$x)) + (in13$x * in14$x)) + (in15$x * in16$x)) + (in17$x * in18$x)) + (in19$x * in20$x)) + (in21$x * in22$x)) + (in23$x * in24$x));
  assign out1 = out1$full[25:0];
endmodule
