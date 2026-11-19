module arithmetic_generated(
  arithmetic_input_0, arithmetic_input_1, arithmetic_input_2, arithmetic_input_3, arithmetic_input_4, arithmetic_output_0, arithmetic_output_1);
  input [25:0] arithmetic_input_0;
  wire signed [27:0] arithmetic_input_0$x = arithmetic_input_0;
  input [25:0] arithmetic_input_1;
  wire signed [27:0] arithmetic_input_1$x = arithmetic_input_1;
  input arithmetic_input_2;
  wire signed [27:0] arithmetic_input_2$x = arithmetic_input_2;
  input arithmetic_input_3;
  wire signed [27:0] arithmetic_input_3$x = arithmetic_input_3;
  input arithmetic_input_4;
  wire signed [27:0] arithmetic_input_4$x = arithmetic_input_4;
  output [25:0] arithmetic_output_0;
  output [25:0] arithmetic_output_1;
  wire signed [27:0] netx_t0 = (arithmetic_input_0$x + arithmetic_input_2$x);
  wire signed [27:0] arithmetic_output_0$full = netx_t0;
  assign arithmetic_output_0 = arithmetic_output_0$full;
  wire signed [27:0] arithmetic_output_1$full = ((arithmetic_input_3$x ? 28'sd33554431 : netx_t0) + arithmetic_input_1$x);
  assign arithmetic_output_1 = arithmetic_output_1$full;
endmodule
module top(\in1 , \in5 , \in2 , \in3 , \in4 , \out1 , \out2 );
input [25:0] \in1 ;
input [25:0] \in5 ;
input \in2 ;
input \in3 ;
input \in4 ;
output [25:0] \out1 ;
output [25:0] \out2 ;
arithmetic_generated impl(.arithmetic_input_0(\in1 ), .arithmetic_input_1(\in5 ), .arithmetic_input_2(\in2 ), .arithmetic_input_3(\in3 ), .arithmetic_input_4(\in4 ), .arithmetic_output_0(\out1 ), .arithmetic_output_1(\out2 ));
endmodule
