module top(
  in1, in2, in3, out1);
  input [2:0] in1;
  wire signed [9:0] in1$x = in1;
  input [3:0] in2;
  wire signed [9:0] in2$x = in2;
  input [8:0] in3;
  wire signed [8:0] in3$s = in3;
  wire signed [9:0] in3$x = in3$s;
  output out1;
  wire signed [9:0] netx_t0 = (in1$x > (in2$x + in3$x));
  wire signed [9:0] out1$full = netx_t0;
  assign out1 = out1$full;
endmodule