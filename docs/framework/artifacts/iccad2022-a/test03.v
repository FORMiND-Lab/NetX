module top(
  in1, in2, in3, out1);
  input [18:0] in1;
  wire signed [20:0] in1$x = in1;
  input [18:0] in2;
  wire signed [20:0] in2$x = in2;
  input [18:0] in3;
  wire signed [20:0] in3$x = in3;
  output [19:0] out1;
  wire signed [20:0] out1$full = ((21'sd102 + in1$x) + (in2$x + in3$x));
  assign out1 = out1$full;
endmodule