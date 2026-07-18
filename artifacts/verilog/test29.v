// case: benchmarks/iccad22/testcase/test29/top_primitive.v
// shared_cost: 43
// out1 [verified] = (in3 ? (in8 ? ((in6 ? ((-6 * in13) - 8) : (in7 ? -1 : ((in1 - in14) - in15))) + in2) : ((in7 ? (in6 ? ((-6 * in13) - 8) : -1) : (in6 ? ((-6 * in13) - 8) : (in9 ? ((in1 - in15) - in16) : (in1 - (in10 ?
module top(
  in1, in2, in4, in3, in5, in6, in7, in8, in9, in10, in12, in11, in13, in14, in15, in16, in17, out1);
  input [3:0] in1;
  wire signed [127:0] in1$x = {{124{1'b0}}, in1};
  input [25:0] in2;
  wire signed [127:0] in2$x = {{102{1'b0}}, in2};
  input [25:0] in4;
  wire signed [127:0] in4$x = {{102{1'b0}}, in4};
  input in3;
  wire signed [127:0] in3$x = {{127{1'b0}}, in3};
  input in5;
  wire signed [127:0] in5$x = {{127{1'b0}}, in5};
  input in6;
  wire signed [127:0] in6$x = {{127{1'b0}}, in6};
  input in7;
  wire signed [127:0] in7$x = {{127{1'b0}}, in7};
  input in8;
  wire signed [127:0] in8$x = {{127{1'b0}}, in8};
  input in9;
  wire signed [127:0] in9$x = {{127{1'b0}}, in9};
  input in10;
  wire signed [127:0] in10$x = {{127{1'b0}}, in10};
  input in12;
  wire signed [127:0] in12$x = {{127{1'b0}}, in12};
  input [6:0] in11;
  wire signed [127:0] in11$x = {{121{1'b0}}, in11};
  input [2:0] in13;
  wire signed [127:0] in13$x = {{125{1'b0}}, in13};
  input [2:0] in14;
  wire signed [127:0] in14$x = {{125{1'b0}}, in14};
  input [2:0] in15;
  wire signed [127:0] in15$x = {{125{1'b0}}, in15};
  input [2:0] in16;
  wire signed [127:0] in16$x = {{125{1'b0}}, in16};
  input [2:0] in17;
  wire signed [127:0] in17$x = {{125{1'b0}}, in17};
  output [25:0] out1;
  wire signed [127:0] out1$full = ((in3$x != 128'sd0) ? ((in8$x != 128'sd0) ? (((in6$x != 128'sd0) ? ((-128'sd6 * in13$x) - 128'sd8) : ((in7$x != 128'sd0) ? -128'sd1 : ((in1$x - in14$x) - in15$x))) + in2$x) : (((in7$x != 128'sd0) ? ((in6$x != 128'sd0) ? ((-128'sd6 * in13$x) - 128'sd8) : -128'sd1) : ((in6$x != 128'sd0) ? ((-128'sd6 * in13$x) - 128'sd8) : ((in9$x != 128'sd0) ? ((in1$x - in15$x) - in16$x) : (in1$x - ((in10$x != 128'sd0) ? (in15$x + in17$x) : in11$x))))) + in2$x)) : (((in10$x != 128'sd0) ? ((in8$x != 128'sd0) ? ((in6$x != 128'sd0) ? ((in1$x + (128'sd6 * in13$x)) + 128'sd8) : ((in7$x != 128'sd0) ? (in1$x + 128'sd1) : (in14$x + in15$x))) : ((in6$x != 128'sd0) ? ((in1$x + (128'sd6 * in13$x)) + 128'sd8) : ((in9$x != 128'sd0) ? ((in7$x != 128'sd0) ? (in1$x + 128'sd1) : (in15$x + in16$x)) : ((in7$x != 128'sd0) ? (in1$x + 128'sd1) : (in15$x + in17$x))))) : ((in7$x != 128'sd0) ? (in1$x + ((in6$x != 128'sd0) ? ((128'sd6 * in13$x) + 128'sd8) : 128'sd1)) : ((in8$x != 128'sd0) ? ((in6$x != 128'sd0) ? ((in1$x + (128'sd6 * in13$x)) + 128'sd8) : (in14$x + in15$x)) : ((in9$x != 128'sd0) ? ((in6$x != 128'sd0) ? ((in1$x + (128'sd6 * in13$x)) + 128'sd8) : (in15$x + in16$x)) : ((in6$x != 128'sd0) ? ((in1$x + (128'sd6 * in13$x)) + 128'sd8) : in11$x))))) + in4$x));
  assign out1 = out1$full[25:0];
endmodule
