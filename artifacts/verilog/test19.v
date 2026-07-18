// case: test19  flow: wolfex
// shared_cost: 51
// out7 [verified] cost=8
// out1 [verified] cost=8
// out4 [verified] cost=8
// out6 [verified] cost=8
// out9 [verified] cost=8
// out15 [verified] cost=8
// out18 [verified] cost=8
// out20 [verified] cost=8
// out43 [verified] cost=8
// out3 [verified] cost=8
// out12 [verified] cost=8
// out13 [verified] cost=8
// out14 [verified] cost=8
// out25 [verified] cost=8
// out27 [verified] cost=8
// out29 [verified] cost=8
// out31 [verified] cost=8
// out35 [verified] cost=8
// out2 [verified] cost=8
// out11 [verified] cost=8
// out21 [verified] cost=8
// out22 [verified] cost=8
// out23 [verified] cost=8
// out33 [verified] cost=8
// out34 [verified] cost=8
// out36 [verified] cost=8
// out37 [verified] cost=8
// out41 [verified] cost=8
// out42 [verified] cost=8
// out10 [verified] cost=8
// out16 [verified] cost=8
// out19 [verified] cost=8
// out24 [verified] cost=8
// out26 [verified] cost=8
// out28 [verified] cost=8
// out30 [verified] cost=8
// out32 [verified] cost=8
// out38 [verified] cost=8
// out39 [verified] cost=8
// out40 [verified] cost=8
// out5 [verified] cost=8
// out8 [verified] cost=8
// out17 [verified] cost=8
module top(
  in1, in3, in4, in6, in7, in9, in10, in11, in12, in13, in14, in15, in16, in17, in18, in19, in20, in21, in22, in23, in24, in25, in26, in27, in28, in29, in30, in31, in32, in33, in34, in35, in36, in37, in38, in39, in40, in41, in42, in43, in44, in45, in46, in47, in48, in49, in50, in51, in52, in53, in54, in55, in56, in57, in58, in59, in60, in61, in62, in63, in64, in65, in66, in67, in68, in69, in70, in71, in72, in73, in74, in75, in76, in77, in78, in79, in80, in81, in82, in83, in84, in85, in86, in87, in88, in89, in90, in2, in8, in5, out7, out1, out4, out6, out9, out15, out18, out20, out43, out3, out12, out13, out14, out25, out27, out29, out31, out35, out2, out11, out21, out22, out23, out33, out34, out36, out37, out41, out42, out10, out16, out19, out24, out26, out28, out30, out32, out38, out39, out40, out5, out8, out17);
  input in1;
  wire signed [127:0] in1$x = {{127{1'b0}}, in1};
  input in3;
  wire signed [127:0] in3$x = {{127{1'b0}}, in3};
  input in4;
  wire signed [127:0] in4$x = {{127{1'b0}}, in4};
  input in6;
  wire signed [127:0] in6$x = {{127{1'b0}}, in6};
  input in7;
  wire signed [127:0] in7$x = {{127{1'b0}}, in7};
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
  input in16;
  wire signed [127:0] in16$x = {{127{1'b0}}, in16};
  input in17;
  wire signed [127:0] in17$x = {{127{1'b0}}, in17};
  input in18;
  wire signed [127:0] in18$x = {{127{1'b0}}, in18};
  input in19;
  wire signed [127:0] in19$x = {{127{1'b0}}, in19};
  input in20;
  wire signed [127:0] in20$x = {{127{1'b0}}, in20};
  input in21;
  wire signed [127:0] in21$x = {{127{1'b0}}, in21};
  input in22;
  wire signed [127:0] in22$x = {{127{1'b0}}, in22};
  input in23;
  wire signed [127:0] in23$x = {{127{1'b0}}, in23};
  input in24;
  wire signed [127:0] in24$x = {{127{1'b0}}, in24};
  input in25;
  wire signed [127:0] in25$x = {{127{1'b0}}, in25};
  input in26;
  wire signed [127:0] in26$x = {{127{1'b0}}, in26};
  input in27;
  wire signed [127:0] in27$x = {{127{1'b0}}, in27};
  input in28;
  wire signed [127:0] in28$x = {{127{1'b0}}, in28};
  input in29;
  wire signed [127:0] in29$x = {{127{1'b0}}, in29};
  input in30;
  wire signed [127:0] in30$x = {{127{1'b0}}, in30};
  input in31;
  wire signed [127:0] in31$x = {{127{1'b0}}, in31};
  input in32;
  wire signed [127:0] in32$x = {{127{1'b0}}, in32};
  input in33;
  wire signed [127:0] in33$x = {{127{1'b0}}, in33};
  input in34;
  wire signed [127:0] in34$x = {{127{1'b0}}, in34};
  input in35;
  wire signed [127:0] in35$x = {{127{1'b0}}, in35};
  input in36;
  wire signed [127:0] in36$x = {{127{1'b0}}, in36};
  input in37;
  wire signed [127:0] in37$x = {{127{1'b0}}, in37};
  input in38;
  wire signed [127:0] in38$x = {{127{1'b0}}, in38};
  input in39;
  wire signed [127:0] in39$x = {{127{1'b0}}, in39};
  input in40;
  wire signed [127:0] in40$x = {{127{1'b0}}, in40};
  input in41;
  wire signed [127:0] in41$x = {{127{1'b0}}, in41};
  input in42;
  wire signed [127:0] in42$x = {{127{1'b0}}, in42};
  input in43;
  wire signed [127:0] in43$x = {{127{1'b0}}, in43};
  input in44;
  wire signed [127:0] in44$x = {{127{1'b0}}, in44};
  input in45;
  wire signed [127:0] in45$x = {{127{1'b0}}, in45};
  input in46;
  wire signed [127:0] in46$x = {{127{1'b0}}, in46};
  input in47;
  wire signed [127:0] in47$x = {{127{1'b0}}, in47};
  input in48;
  wire signed [127:0] in48$x = {{127{1'b0}}, in48};
  input in49;
  wire signed [127:0] in49$x = {{127{1'b0}}, in49};
  input in50;
  wire signed [127:0] in50$x = {{127{1'b0}}, in50};
  input in51;
  wire signed [127:0] in51$x = {{127{1'b0}}, in51};
  input in52;
  wire signed [127:0] in52$x = {{127{1'b0}}, in52};
  input in53;
  wire signed [127:0] in53$x = {{127{1'b0}}, in53};
  input in54;
  wire signed [127:0] in54$x = {{127{1'b0}}, in54};
  input in55;
  wire signed [127:0] in55$x = {{127{1'b0}}, in55};
  input in56;
  wire signed [127:0] in56$x = {{127{1'b0}}, in56};
  input in57;
  wire signed [127:0] in57$x = {{127{1'b0}}, in57};
  input in58;
  wire signed [127:0] in58$x = {{127{1'b0}}, in58};
  input in59;
  wire signed [127:0] in59$x = {{127{1'b0}}, in59};
  input in60;
  wire signed [127:0] in60$x = {{127{1'b0}}, in60};
  input in61;
  wire signed [127:0] in61$x = {{127{1'b0}}, in61};
  input in62;
  wire signed [127:0] in62$x = {{127{1'b0}}, in62};
  input in63;
  wire signed [127:0] in63$x = {{127{1'b0}}, in63};
  input in64;
  wire signed [127:0] in64$x = {{127{1'b0}}, in64};
  input in65;
  wire signed [127:0] in65$x = {{127{1'b0}}, in65};
  input in66;
  wire signed [127:0] in66$x = {{127{1'b0}}, in66};
  input in67;
  wire signed [127:0] in67$x = {{127{1'b0}}, in67};
  input in68;
  wire signed [127:0] in68$x = {{127{1'b0}}, in68};
  input in69;
  wire signed [127:0] in69$x = {{127{1'b0}}, in69};
  input in70;
  wire signed [127:0] in70$x = {{127{1'b0}}, in70};
  input in71;
  wire signed [127:0] in71$x = {{127{1'b0}}, in71};
  input in72;
  wire signed [127:0] in72$x = {{127{1'b0}}, in72};
  input in73;
  wire signed [127:0] in73$x = {{127{1'b0}}, in73};
  input in74;
  wire signed [127:0] in74$x = {{127{1'b0}}, in74};
  input in75;
  wire signed [127:0] in75$x = {{127{1'b0}}, in75};
  input in76;
  wire signed [127:0] in76$x = {{127{1'b0}}, in76};
  input in77;
  wire signed [127:0] in77$x = {{127{1'b0}}, in77};
  input in78;
  wire signed [127:0] in78$x = {{127{1'b0}}, in78};
  input in79;
  wire signed [127:0] in79$x = {{127{1'b0}}, in79};
  input in80;
  wire signed [127:0] in80$x = {{127{1'b0}}, in80};
  input in81;
  wire signed [127:0] in81$x = {{127{1'b0}}, in81};
  input in82;
  wire signed [127:0] in82$x = {{127{1'b0}}, in82};
  input in83;
  wire signed [127:0] in83$x = {{127{1'b0}}, in83};
  input in84;
  wire signed [127:0] in84$x = {{127{1'b0}}, in84};
  input in85;
  wire signed [127:0] in85$x = {{127{1'b0}}, in85};
  input in86;
  wire signed [127:0] in86$x = {{127{1'b0}}, in86};
  input in87;
  wire signed [127:0] in87$x = {{127{1'b0}}, in87};
  input in88;
  wire signed [127:0] in88$x = {{127{1'b0}}, in88};
  input in89;
  wire signed [127:0] in89$x = {{127{1'b0}}, in89};
  input in90;
  wire signed [127:0] in90$x = {{127{1'b0}}, in90};
  input [1:0] in2;
  wire signed [127:0] in2$x = {{126{1'b0}}, in2};
  input [1:0] in8;
  wire signed [127:0] in8$x = {{126{1'b0}}, in8};
  input [4:0] in5;
  wire signed [127:0] in5$x = {{123{1'b0}}, in5};
  output [6:0] out7;
  output [6:0] out1;
  output [6:0] out4;
  output [6:0] out6;
  output [6:0] out9;
  output [6:0] out15;
  output [6:0] out18;
  output [6:0] out20;
  output [5:0] out43;
  output [6:0] out3;
  output [6:0] out12;
  output [6:0] out13;
  output [6:0] out14;
  output [6:0] out25;
  output [6:0] out27;
  output [5:0] out29;
  output [5:0] out31;
  output [5:0] out35;
  output [6:0] out2;
  output [6:0] out11;
  output [6:0] out21;
  output [6:0] out22;
  output [6:0] out23;
  output [5:0] out33;
  output [5:0] out34;
  output [5:0] out36;
  output [5:0] out37;
  output [5:0] out41;
  output [5:0] out42;
  output [6:0] out10;
  output [6:0] out16;
  output [6:0] out19;
  output [6:0] out24;
  output [6:0] out26;
  output [5:0] out28;
  output [5:0] out30;
  output [5:0] out32;
  output [5:0] out38;
  output [5:0] out39;
  output [5:0] out40;
  output [6:0] out5;
  output [6:0] out8;
  output [6:0] out17;
  wire signed [127:0] out7$full = ((in19$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out7 = out7$full[6:0];
  wire signed [127:0] out1$full = ((in6$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out1 = out1$full[6:0];
  wire signed [127:0] out4$full = ((in13$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out4 = out4$full[6:0];
  wire signed [127:0] out6$full = ((in17$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out6 = out6$full[6:0];
  wire signed [127:0] out9$full = ((in23$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out9 = out9$full[6:0];
  wire signed [127:0] out15$full = ((in35$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out15 = out15$full[6:0];
  wire signed [127:0] out18$full = ((in41$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out18 = out18$full[6:0];
  wire signed [127:0] out20$full = ((in45$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out20 = out20$full[6:0];
  wire signed [127:0] out43$full = ((in89$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out43 = out43$full[5:0];
  wire signed [127:0] out3$full = ((in11$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out3 = out3$full[6:0];
  wire signed [127:0] out12$full = ((in29$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out12 = out12$full[6:0];
  wire signed [127:0] out13$full = ((in31$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out13 = out13$full[6:0];
  wire signed [127:0] out14$full = ((in33$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out14 = out14$full[6:0];
  wire signed [127:0] out25$full = ((in55$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out25 = out25$full[6:0];
  wire signed [127:0] out27$full = ((in59$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out27 = out27$full[6:0];
  wire signed [127:0] out29$full = ((in3$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out29 = out29$full[5:0];
  wire signed [127:0] out31$full = ((in65$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out31 = out31$full[5:0];
  wire signed [127:0] out35$full = ((in73$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out35 = out35$full[5:0];
  wire signed [127:0] out2$full = ((in9$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out2 = out2$full[6:0];
  wire signed [127:0] out11$full = ((in27$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out11 = out11$full[6:0];
  wire signed [127:0] out21$full = ((in47$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out21 = out21$full[6:0];
  wire signed [127:0] out22$full = ((in49$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out22 = out22$full[6:0];
  wire signed [127:0] out23$full = ((in51$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out23 = out23$full[6:0];
  wire signed [127:0] out33$full = ((in69$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out33 = out33$full[5:0];
  wire signed [127:0] out34$full = ((in71$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out34 = out34$full[5:0];
  wire signed [127:0] out36$full = ((in75$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out36 = out36$full[5:0];
  wire signed [127:0] out37$full = ((in77$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out37 = out37$full[5:0];
  wire signed [127:0] out41$full = ((in85$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out41 = out41$full[5:0];
  wire signed [127:0] out42$full = ((in87$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out42 = out42$full[5:0];
  wire signed [127:0] out10$full = ((in25$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out10 = out10$full[6:0];
  wire signed [127:0] out16$full = ((in37$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out16 = out16$full[6:0];
  wire signed [127:0] out19$full = ((in43$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out19 = out19$full[6:0];
  wire signed [127:0] out24$full = ((in53$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out24 = out24$full[6:0];
  wire signed [127:0] out26$full = ((in57$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out26 = out26$full[6:0];
  wire signed [127:0] out28$full = ((in61$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out28 = out28$full[5:0];
  wire signed [127:0] out30$full = ((in63$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out30 = out30$full[5:0];
  wire signed [127:0] out32$full = ((in67$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out32 = out32$full[5:0];
  wire signed [127:0] out38$full = ((in79$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out38 = out38$full[5:0];
  wire signed [127:0] out39$full = ((in81$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out39 = out39$full[5:0];
  wire signed [127:0] out40$full = ((in83$x != 128'sd0) ? (in5$x + ((in8$x * 128'sd12) + (in1$x + in2$x))) : ((in8$x * 128'sd12) + (in1$x + in2$x)));
  assign out40 = out40$full[5:0];
  wire signed [127:0] out5$full = ((in15$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out5 = out5$full[6:0];
  wire signed [127:0] out8$full = ((in21$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out8 = out8$full[6:0];
  wire signed [127:0] out17$full = ((in39$x != 128'sd0) ? (((in1$x + in2$x) + (128'sd24 * in8$x)) + in5$x) : ((in1$x + in2$x) + (128'sd24 * in8$x)));
  assign out17 = out17$full[6:0];
endmodule
