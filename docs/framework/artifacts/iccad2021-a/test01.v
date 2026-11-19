module top_eco(o,a,a_in,o_in);
output o;
output a;
input a_in;
input o_in;
wire netx_cut_0;
wire netx_cut_3;
not(netx_cut_0,a_in);
or(netx_cut_3,o_in,a_in);
buf(o,netx_cut_3);
buf(a,netx_cut_0);
endmodule
