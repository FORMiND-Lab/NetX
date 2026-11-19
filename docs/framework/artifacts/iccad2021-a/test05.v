module top_eco(\prev_cnt_len[8] , n_335, \prev_state[4] );
output \prev_cnt_len[8] , n_335;
input \prev_state[4] ;
buf (\prev_cnt_len[8] , \prev_state[4] );
not (n_335, \prev_state[4] );
endmodule
