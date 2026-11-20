module top_eco(n_1769,n_1716,n_1716_in,n_995);
output n_1769;
output n_1716;
input n_1716_in;
input n_995;
wire netx_cut_0;
xor(netx_cut_0,n_1716_in,n_995);
buf(n_1769,1'b1);
buf(n_1716,netx_cut_0);
endmodule
