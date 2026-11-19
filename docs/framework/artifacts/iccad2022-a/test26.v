module wordblock0(
  in17, in18, in19, in9, value);
  input [12:0] in17;
  wire signed [20:0] in17$x = in17;
  input [4:0] in18;
  wire signed [20:0] in18$x = in18;
  input [4:0] in19;
  wire signed [20:0] in19$x = in19;
  input [15:0] in9;
  wire signed [20:0] in9$x = in9;
  output [15:0] value;
  wire signed [4:0] netx_t0 = in18$x;
  wire signed [20:0] netx_t1 = netx_t0;
  wire signed [4:0] netx_t2 = in19$x;
  wire signed [20:0] netx_t3 = netx_t2;
  wire signed [15:0] netx_t4 = in9$x;
  wire signed [20:0] netx_t5 = netx_t4;
  wire signed [12:0] netx_t6 = in17$x;
  wire signed [20:0] netx_t7 = netx_t6;
  wire signed [20:0] value$full = ((((netx_t1 - netx_t3) * netx_t5) >>> 7) + netx_t7);
  assign value = value$full;
endmodule
module wordblock1(
  in10, in11, in8, in9, value);
  input [4:0] in10;
  wire signed [20:0] in10$x = in10;
  input [4:0] in11;
  wire signed [20:0] in11$x = in11;
  input [12:0] in8;
  wire signed [20:0] in8$x = in8;
  input [15:0] in9;
  wire signed [20:0] in9$x = in9;
  output [15:0] value;
  wire signed [4:0] netx_t0 = in10$x;
  wire signed [20:0] netx_t1 = netx_t0;
  wire signed [4:0] netx_t2 = in11$x;
  wire signed [20:0] netx_t3 = netx_t2;
  wire signed [15:0] netx_t4 = in9$x;
  wire signed [20:0] netx_t5 = netx_t4;
  wire signed [12:0] netx_t6 = in8$x;
  wire signed [20:0] netx_t7 = netx_t6;
  wire signed [20:0] value$full = ((((netx_t1 - netx_t3) * netx_t5) >>> 7) + netx_t7);
  assign value = value$full;
endmodule
module wordblock2(
  in21, in22, in23, in9, value);
  input [12:0] in21;
  wire signed [20:0] in21$x = in21;
  input [4:0] in22;
  wire signed [20:0] in22$x = in22;
  input [4:0] in23;
  wire signed [20:0] in23$x = in23;
  input [15:0] in9;
  wire signed [20:0] in9$x = in9;
  output [15:0] value;
  wire signed [4:0] netx_t0 = in22$x;
  wire signed [20:0] netx_t1 = netx_t0;
  wire signed [4:0] netx_t2 = in23$x;
  wire signed [20:0] netx_t3 = netx_t2;
  wire signed [15:0] netx_t4 = in9$x;
  wire signed [20:0] netx_t5 = netx_t4;
  wire signed [12:0] netx_t6 = in21$x;
  wire signed [20:0] netx_t7 = netx_t6;
  wire signed [20:0] value$full = ((((netx_t1 - netx_t3) * netx_t5) >>> 7) + netx_t7);
  assign value = value$full;
endmodule
module wordblock3(
  in25, in26, in27, in9, value);
  input [12:0] in25;
  wire signed [20:0] in25$x = in25;
  input [4:0] in26;
  wire signed [20:0] in26$x = in26;
  input [4:0] in27;
  wire signed [20:0] in27$x = in27;
  input [15:0] in9;
  wire signed [20:0] in9$x = in9;
  output [15:0] value;
  wire signed [4:0] netx_t0 = in26$x;
  wire signed [20:0] netx_t1 = netx_t0;
  wire signed [4:0] netx_t2 = in27$x;
  wire signed [20:0] netx_t3 = netx_t2;
  wire signed [15:0] netx_t4 = in9$x;
  wire signed [20:0] netx_t5 = netx_t4;
  wire signed [12:0] netx_t6 = in25$x;
  wire signed [20:0] netx_t7 = netx_t6;
  wire signed [20:0] value$full = ((((netx_t1 - netx_t3) * netx_t5) >>> 7) + netx_t7);
  assign value = value$full;
endmodule
module wordblock4(
  in13, in14, in15, in9, value);
  input [12:0] in13;
  wire signed [20:0] in13$x = in13;
  input [4:0] in14;
  wire signed [20:0] in14$x = in14;
  input [4:0] in15;
  wire signed [20:0] in15$x = in15;
  input [15:0] in9;
  wire signed [20:0] in9$x = in9;
  output [15:0] value;
  wire signed [4:0] netx_t0 = in14$x;
  wire signed [20:0] netx_t1 = netx_t0;
  wire signed [4:0] netx_t2 = in15$x;
  wire signed [20:0] netx_t3 = netx_t2;
  wire signed [15:0] netx_t4 = in9$x;
  wire signed [20:0] netx_t5 = netx_t4;
  wire signed [12:0] netx_t6 = in13$x;
  wire signed [20:0] netx_t7 = netx_t6;
  wire signed [20:0] value$full = ((((netx_t1 - netx_t3) * netx_t5) >>> 7) + netx_t7);
  assign value = value$full;
endmodule
module wordblock5(
  in1, in2, in3, in4, value);
  input [6:0] in1;
  wire signed [22:0] in1$x = in1;
  input [6:0] in2;
  wire signed [22:0] in2$x = in2;
  input [15:0] in3;
  wire signed [22:0] in3$x = in3;
  input [14:0] in4;
  wire signed [22:0] in4$x = in4;
  output [15:0] value;
  wire signed [6:0] netx_t0 = in1$x;
  wire signed [22:0] netx_t1 = netx_t0;
  wire signed [6:0] netx_t2 = in2$x;
  wire signed [22:0] netx_t3 = netx_t2;
  wire signed [15:0] netx_t4 = in3$x;
  wire signed [22:0] netx_t5 = netx_t4;
  wire signed [14:0] netx_t6 = in4$x;
  wire signed [22:0] netx_t7 = netx_t6;
  wire signed [22:0] value$full = ((((netx_t1 - netx_t3) * netx_t5) >>> 7) + netx_t7);
  assign value = value$full;
endmodule
module wordblock6(
  in7, tap1, value);
  input [8:0] in7;
  wire signed [25:0] in7$x = in7;
  input [15:0] tap1;
  wire signed [25:0] tap1$x = tap1;
  output [15:0] value;
  wire signed [25:0] value$full = ((in7$x * tap1$x) >>> 8);
  assign value = value$full;
endmodule
module wordblock7(
  in20, tap2, value);
  input [8:0] in20;
  wire signed [25:0] in20$x = in20;
  input [15:0] tap2;
  wire signed [25:0] tap2$x = tap2;
  output [15:0] value;
  wire signed [25:0] value$full = ((in20$x * tap2$x) >>> 8);
  assign value = value$full;
endmodule
module wordblock8(
  in24, tap3, value);
  input [8:0] in24;
  wire signed [25:0] in24$x = in24;
  input [15:0] tap3;
  wire signed [25:0] tap3$x = tap3;
  output [15:0] value;
  wire signed [25:0] value$full = ((in24$x * tap3$x) >>> 8);
  assign value = value$full;
endmodule
module wordblock9(
  in12, tap4, value);
  input [8:0] in12;
  wire signed [25:0] in12$x = in12;
  input [15:0] tap4;
  wire signed [25:0] tap4$x = tap4;
  output [15:0] value;
  wire signed [25:0] value$full = ((in12$x * tap4$x) >>> 8);
  assign value = value$full;
endmodule
module wordblock10(
  cut6, cut7, cut8, cut9, in16, tap0, value);
  input [15:0] cut6;
  wire signed [25:0] cut6$x = cut6;
  input [15:0] cut7;
  wire signed [25:0] cut7$x = cut7;
  input [15:0] cut8;
  wire signed [25:0] cut8$x = cut8;
  input [15:0] cut9;
  wire signed [25:0] cut9$x = cut9;
  input [8:0] in16;
  wire signed [25:0] in16$x = in16;
  input [15:0] tap0;
  wire signed [25:0] tap0$x = tap0;
  output [15:0] value;
  wire signed [25:0] value$full = ((((((in16$x * tap0$x) >>> 8) + cut6$x) + cut7$x) + cut8$x) + cut9$x);
  assign value = value$full;
endmodule
module wordblock11(
  in32, in33, value);
  input [3:0] in32;
  wire signed [5:0] in32$x = in32;
  input [3:0] in33;
  wire signed [5:0] in33$x = in33;
  output [4:0] value;
  wire signed [5:0] value$full = (in32$x - in33$x);
  assign value = value$full;
endmodule
module wordblock12(
  cut11, in31, value);
  input [4:0] cut11;
  wire signed [20:0] cut11$x = cut11;
  input [15:0] in31;
  wire signed [20:0] in31$x = in31;
  output [13:0] value;
  wire signed [4:0] netx_t0 = cut11$x;
  wire signed [20:0] netx_t1 = netx_t0;
  wire signed [15:0] netx_t2 = in31$x;
  wire signed [20:0] netx_t3 = netx_t2;
  wire signed [20:0] value$full = ((netx_t1 * netx_t3) >>> 7);
  assign value = value$full;
endmodule
module wordblock13(
  cut12, in30, value);
  input [13:0] cut12;
  wire signed [16:0] cut12$x = cut12;
  input [11:0] in30;
  wire signed [16:0] in30$x = in30;
  output [15:0] value;
  wire signed [13:0] netx_t0 = cut12$x;
  wire signed [16:0] netx_t1 = netx_t0;
  wire [14:0] netx_t2 = netx_t1;
  wire signed [16:0] netx_t3 = netx_t2;
  wire signed [16:0] value$full = (netx_t3 + in30$x);
  assign value = value$full;
endmodule
module top(in1, in2, in3, in4, in5, in6, in7, in8, in9, in10, in11, in12, in13, in14, in15, in16, in17, in18, in19, in20, in21, in22, in23, in24, in25, in26, in27, in28, in29, in30, in31, in32, in33, out1, out2);
input [6:0] in1;
input [6:0] in2;
input [15:0] in3;
input [15:0] in9;
input [15:0] in31;
input [14:0] in4;
input in5;
input in6;
input in28;
input in29;
input [8:0] in7;
input [8:0] in12;
input [8:0] in16;
input [8:0] in20;
input [8:0] in24;
input [12:0] in8;
input [12:0] in13;
input [12:0] in17;
input [12:0] in21;
input [12:0] in25;
input [4:0] in10;
input [4:0] in11;
input [4:0] in14;
input [4:0] in15;
input [4:0] in18;
input [4:0] in19;
input [4:0] in22;
input [4:0] in23;
input [4:0] in26;
input [4:0] in27;
input [11:0] in30;
input [3:0] in32;
input [3:0] in33;
output [15:0] out1;
output [15:0] out2;
wire [15:0] tap0;
wordblock0 wordinst0(.in17(in17), .in18(in18), .in19(in19), .in9(in9), .value(tap0));
wire [15:0] tap1;
wordblock1 wordinst1(.in10(in10), .in11(in11), .in8(in8), .in9(in9), .value(tap1));
wire [15:0] tap2;
wordblock2 wordinst2(.in21(in21), .in22(in22), .in23(in23), .in9(in9), .value(tap2));
wire [15:0] tap3;
wordblock3 wordinst3(.in25(in25), .in26(in26), .in27(in27), .in9(in9), .value(tap3));
wire [15:0] tap4;
wordblock4 wordinst4(.in13(in13), .in14(in14), .in15(in15), .in9(in9), .value(tap4));
wire [15:0] tap5;
wordblock5 wordinst5(.in1(in1), .in2(in2), .in3(in3), .in4(in4), .value(tap5));
wire [15:0] cut6;
wordblock6 wordinst6(.in7(in7), .tap1(tap1), .value(cut6));
wire [15:0] cut7;
wordblock7 wordinst7(.in20(in20), .tap2(tap2), .value(cut7));
wire [15:0] cut8;
wordblock8 wordinst8(.in24(in24), .tap3(tap3), .value(cut8));
wire [15:0] cut9;
wordblock9 wordinst9(.in12(in12), .tap4(tap4), .value(cut9));
wire [15:0] cut10;
wordblock10 wordinst10(.cut6(cut6), .cut7(cut7), .cut8(cut8), .cut9(cut9), .in16(in16), .tap0(tap0), .value(cut10));
wire [4:0] cut11;
wordblock11 wordinst11(.in32(in32), .in33(in33), .value(cut11));
wire [13:0] cut12;
wordblock12 wordinst12(.cut11(cut11), .in31(in31), .value(cut12));
wire [15:0] cut13;
wordblock13 wordinst13(.cut12(cut12), .in30(in30), .value(cut13));
assign out1 = tap5;
assign out2 = ((tap5 + (in5 ? cut10 : 16'd0)) + (in28 ? cut13 : 16'd0));
endmodule
