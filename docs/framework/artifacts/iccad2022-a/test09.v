module top(
  in1, in2, in3, out2);
  input [31:0] in1;
  wire signed [64:0] in1$x = in1;
  input [31:0] in2;
  wire signed [64:0] in2$x = in2;
  input [31:0] in3;
  wire signed [64:0] in3$x = in3;
  output [40:0] out2;
  wire [31:0] netx_t0 = in1$x;
  wire signed [64:0] netx_t1 = netx_t0;
  wire [31:0] netx_t2 = in3$x;
  wire signed [64:0] netx_t3 = netx_t2;
  wire [31:0] netx_t4 = in2$x;
  wire signed [64:0] netx_t5 = netx_t4;
  wire signed [64:0] out2$full = (((netx_t1 * netx_t3) + netx_t5) >>> 5);
  assign out2 = out2$full;
endmodule