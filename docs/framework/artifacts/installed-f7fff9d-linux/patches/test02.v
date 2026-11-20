module top_eco(n_815,n_751,n_546,n_499,n_495,\op[0] );
output n_815;
output n_751;
output n_546;
output n_499;
input n_495;
input \op[0] ;
wire netx_cut_0;
wire netx_cut_1;
not(netx_cut_0,n_495);
not(netx_cut_1,\op[0] );
buf(n_815,netx_cut_0);
buf(n_751,\op[0] );
buf(n_546,\op[0] );
buf(n_499,netx_cut_1);
endmodule
