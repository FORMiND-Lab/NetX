// case: test09  flow: wolfex
// shared_cost: 3
// out2 [presumed] cost=3
module top(
  in1, in2, in3, out2);
  input [31:0] in1;
  wire signed [127:0] in1$x = {{96{1'b0}}, in1};
  input [31:0] in2;
  wire signed [127:0] in2$x = {{96{1'b0}}, in2};
  input [31:0] in3;
  wire signed [127:0] in3$x = {{96{1'b0}}, in3};
  output [40:0] out2;
  wire signed [127:0] out2$full = (((in1$x * in3$x) + in2$x) >>> 5);
  assign out2 = out2$full[40:0];
endmodule
