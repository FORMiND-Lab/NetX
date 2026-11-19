module top_eco(n_815,n_752,n_594,n_546,n_498,wc17);
output n_815;
output n_752;
output n_594;
output n_546;
input n_498;
input wc17;
wire netx_cut_0;
not(netx_cut_0,n_498);
buf(n_815,wc17);
buf(n_752,netx_cut_0);
buf(n_594,netx_cut_0);
buf(n_546,netx_cut_0);
endmodule
