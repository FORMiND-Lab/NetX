module top(
  in1, in2, in3, out1, out2);
  input [7:0] in1;
  wire signed [24:0] in1$x = in1;
  input [7:0] in2;
  wire signed [24:0] in2$x = in2;
  input [7:0] in3;
  wire signed [24:0] in3$x = in3;
  output [15:0] out2;
  output [23:0] out1;
  wire signed [24:0] out2$full = (in1$x * in3$x);
  assign out2 = out2$full;
  wire signed [24:0] out1$full = (in1$x ** 3);
  assign out1 = out1$full;
endmodule