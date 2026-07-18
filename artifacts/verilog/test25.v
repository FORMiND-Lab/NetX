// case: test25  flow: wolfex
// shared_cost: 19
// out2 [verified] cost=0
// out21 [verified] cost=0
// out18 [verified] cost=1
// out17 [verified] cost=1
// out13 [verified] cost=1
// out14 [verified] cost=1
// out1 [verified] cost=1
// out16 [verified] cost=1
// out15 [verified] cost=1
// out12 [verified] cost=1
// out19 [verified] cost=1
// out4 [verified] cost=1
// out6 [verified] cost=1
// out10 [verified] cost=1
// out20 [verified] cost=1
// out9 [verified] cost=1
// out3 [verified] cost=1
// out5 [verified] cost=1
// out11 [verified] cost=1
// out7 [verified] cost=1
// out8 [verified] cost=1
module top(
  in1, in2, out2, out21, out18, out17, out13, out14, out1, out16, out15, out12, out19, out4, out6, out10, out20, out9, out3, out5, out11, out7, out8);
  input [5:0] in1;
  wire signed [127:0] in1$x = {{122{1'b0}}, in1};
  input [5:0] in2;
  wire signed [127:0] in2$x = {{122{1'b0}}, in2};
  output out2;
  output out21;
  output out18;
  output out17;
  output out13;
  output out14;
  output [6:0] out1;
  output out16;
  output out15;
  output out12;
  output out19;
  output out4;
  output out6;
  output out10;
  output out20;
  output out9;
  output out3;
  output out5;
  output out11;
  output out7;
  output out8;
  wire signed [127:0] out2$full = 128'sd1;
  assign out2 = out2$full[0:0];
  wire signed [127:0] out21$full = 128'sd1;
  assign out21 = out21$full[0:0];
  wire signed [127:0] out18$full = $signed({{127{1'b0}}, (in1$x - in2$x) > 128'sd47});
  assign out18 = out18$full[0:0];
  wire signed [127:0] out17$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) > 128'sd47}));
  assign out17 = out17$full[0:0];
  wire signed [127:0] out13$full = $signed({{127{1'b0}}, (in1$x - in2$x) < 128'sd24});
  assign out13 = out13$full[0:0];
  wire signed [127:0] out14$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) < 128'sd24}));
  assign out14 = out14$full[0:0];
  wire signed [127:0] out1$full = (in1$x - in2$x);
  assign out1 = out1$full[6:0];
  wire signed [127:0] out16$full = $signed({{127{1'b0}}, (in1$x - in2$x) > 128'sd35});
  assign out16 = out16$full[0:0];
  wire signed [127:0] out15$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) > 128'sd35}));
  assign out15 = out15$full[0:0];
  wire signed [127:0] out12$full = $signed({{127{1'b0}}, (in1$x - in2$x) > 128'sd11});
  assign out12 = out12$full[0:0];
  wire signed [127:0] out19$full = $signed({{127{1'b0}}, (in1$x - in2$x) < 128'sd60});
  assign out19 = out19$full[0:0];
  wire signed [127:0] out4$full = $signed({{127{1'b0}}, (in1$x - in2$x) > -128'sd60});
  assign out4 = out4$full[0:0];
  wire signed [127:0] out6$full = $signed({{127{1'b0}}, (in1$x - in2$x) > -128'sd48});
  assign out6 = out6$full[0:0];
  wire signed [127:0] out10$full = $signed({{127{1'b0}}, (in1$x - in2$x) > -128'sd24});
  assign out10 = out10$full[0:0];
  wire signed [127:0] out20$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) < 128'sd60}));
  assign out20 = out20$full[0:0];
  wire signed [127:0] out9$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) > -128'sd24}));
  assign out9 = out9$full[0:0];
  wire signed [127:0] out3$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) > -128'sd60}));
  assign out3 = out3$full[0:0];
  wire signed [127:0] out5$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) > -128'sd48}));
  assign out5 = out5$full[0:0];
  wire signed [127:0] out11$full = $signed({{127{1'b0}}, (in1$x - in2$x) < -128'sd11});
  assign out11 = out11$full[0:0];
  wire signed [127:0] out7$full = $signed({{127{1'b0}}, (in1$x - in2$x) < -128'sd35});
  assign out7 = out7$full[0:0];
  wire signed [127:0] out8$full = (128'sd1 - $signed({{127{1'b0}}, (in1$x - in2$x) < -128'sd35}));
  assign out8 = out8$full[0:0];
endmodule
