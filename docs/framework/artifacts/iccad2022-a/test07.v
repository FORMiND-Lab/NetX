module top(
  in1, in2, in3, in4, out1);
  input [15:0] in1;
  wire signed [32:0] in1$x = in1;
  input [15:0] in2;
  wire signed [32:0] in2$x = in2;
  input [15:0] in3;
  wire signed [32:0] in3$x = in3;
  input [1:0] in4;
  wire signed [32:0] in4$x = in4;
  output [31:0] out1;
  wire signed [32:0] netx_t0 = in4$x;
  wire [0:0] netx_t1 = netx_t0[0:0];
  wire signed [32:0] netx_t2 = netx_t1;
  wire signed [32:0] netx_t3 = in4$x;
  wire [0:0] netx_t4 = netx_t3[1:1];
  wire signed [32:0] netx_t5 = netx_t4;
  wire signed [32:0] netx_t6 = netx_t5;
  wire signed [32:0] out1$full = ((netx_t2 ? in2$x : (netx_t6 ? in3$x : 33'sd0)) * (netx_t6 ? in1$x : in3$x));
  assign out1 = out1$full;
endmodule