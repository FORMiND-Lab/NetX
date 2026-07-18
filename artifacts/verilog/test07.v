// case: test07  flow: wolfex
// shared_cost: 8
// out1 [presumed] cost=8
module top(
  in1, in2, in3, in4, out1);
  input [15:0] in1;
  wire signed [127:0] in1$x = {{112{1'b0}}, in1};
  input [15:0] in2;
  wire signed [127:0] in2$x = {{112{1'b0}}, in2};
  input [15:0] in3;
  wire signed [127:0] in3$x = {{112{1'b0}}, in3};
  input [1:0] in4;
  wire signed [127:0] in4$x = {{126{1'b0}}, in4};
  output [31:0] out1;
  wire signed [127:0] out1$full = (($signed({{127{1'b0}}, in4$x == 128'sd0}) != 128'sd0) ? 128'sd0 : (($signed({{127{1'b0}}, in4$x == 128'sd1}) != 128'sd0) ? (in3$x * in2$x) : ((($signed({{127{1'b0}}, in4$x == 128'sd2}) != 128'sd0) ? in3$x : in2$x) * in1$x)));
  assign out1 = out1$full[31:0];
endmodule
