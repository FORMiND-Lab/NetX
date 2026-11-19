module arithmetic_generated(
  arithmetic_input_0, arithmetic_input_1, arithmetic_input_2, arithmetic_input_3, arithmetic_input_4, arithmetic_output_0, arithmetic_output_1, arithmetic_output_2);
  input [15:0] arithmetic_input_0;
  wire signed [34:0] arithmetic_input_0$x = arithmetic_input_0;
  input [15:0] arithmetic_input_1;
  wire signed [34:0] arithmetic_input_1$x = arithmetic_input_1;
  input [15:0] arithmetic_input_2;
  wire signed [34:0] arithmetic_input_2$x = arithmetic_input_2;
  input [15:0] arithmetic_input_3;
  wire signed [34:0] arithmetic_input_3$x = arithmetic_input_3;
  input [15:0] arithmetic_input_4;
  wire signed [34:0] arithmetic_input_4$x = arithmetic_input_4;
  output [16:0] arithmetic_output_0;
  output [16:0] arithmetic_output_1;
  output [33:0] arithmetic_output_2;
  wire signed [34:0] netx_t0 = (arithmetic_input_0$x + arithmetic_input_1$x);
  wire signed [34:0] arithmetic_output_0$full = netx_t0;
  assign arithmetic_output_0 = arithmetic_output_0$full;
  wire signed [34:0] arithmetic_output_1$full = (arithmetic_input_2$x - netx_t0);
  assign arithmetic_output_1 = arithmetic_output_1$full;
  wire signed [34:0] arithmetic_output_2$full = ((((arithmetic_input_2$x + arithmetic_input_3$x) + arithmetic_input_1$x) * arithmetic_input_0$x) + arithmetic_input_4$x);
  assign arithmetic_output_2 = arithmetic_output_2$full;
endmodule
module top(\in1 , \in2 , \in3 , \in4 , \in5 , \out1 , \out2 , \out3 );
input [15:0] \in1 ;
input [15:0] \in2 ;
input [15:0] \in3 ;
input [15:0] \in4 ;
input [15:0] \in5 ;
output [16:0] \out1 ;
output [16:0] \out2 ;
output [33:0] \out3 ;
arithmetic_generated impl(.arithmetic_input_0(\in1 ), .arithmetic_input_1(\in2 ), .arithmetic_input_2(\in3 ), .arithmetic_input_3(\in4 ), .arithmetic_input_4(\in5 ), .arithmetic_output_0(\out1 ), .arithmetic_output_1(\out2 ), .arithmetic_output_2(\out3 ));
endmodule
