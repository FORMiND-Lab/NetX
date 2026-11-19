module top(
  in1, in2, in3, in4, in5, out1);
  input [31:0] in1;
  wire signed [64:0] in1$x = in1;
  input [31:0] in2;
  wire signed [64:0] in2$x = in2;
  input [31:0] in3;
  wire signed [64:0] in3$x = in3;
  input [5:0] in4;
  wire signed [64:0] in4$x = in4;
  input [5:0] in5;
  wire signed [64:0] in5$x = in5;
  output [63:0] out1;
  wire signed [64:0] out1$full = (((in2$x << in5$x) + in3$x) + (in1$x << in4$x));
  assign out1 = out1$full;
endmodule