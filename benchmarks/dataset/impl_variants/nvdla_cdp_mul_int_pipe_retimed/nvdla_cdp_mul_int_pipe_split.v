/*
 * NVDLA integer multiplier pipeline with latency-preserving retiming.
 *
 * The surrounding ready/valid control is intentionally identical to the
 * generated reference RTL.  Only nvdla_cdp_mul_int_pipe_arith differs: the
 * enabled result register after the multiplier is replaced by enabled input
 * registers before the multiplier.  Both inputs reset to zero, so the
 * externally visible output data, valid, ready, and latency are unchanged.
 */

module nvdla_cdp_mul_int_dataset(nvdla_core_clk, nvdla_core_rstn, datin_pd, intp2mul_pd_0, intp2mul_pd_1, mul_unit_rdy, mul_vld, mul_rdy, mul_unit_lsb, mul_unit_vld);
  input nvdla_core_clk;
  wire nvdla_core_clk;
  input nvdla_core_rstn;
  wire nvdla_core_rstn;
  input [17:0] datin_pd;
  wire [17:0] datin_pd;
  input [16:0] intp2mul_pd_0;
  wire [16:0] intp2mul_pd_0;
  input [16:0] intp2mul_pd_1;
  wire [16:0] intp2mul_pd_1;
  input mul_unit_rdy;
  wire mul_unit_rdy;
  input mul_vld;
  wire mul_vld;
  output mul_rdy;
  wire mul_rdy;
  output [7:0] mul_unit_lsb;
  wire [7:0] mul_unit_lsb;
  output mul_unit_vld;
  wire mul_unit_vld;
  wire [7:0] _00_;
  wire _01_;
  wire _02_;
  wire _03_;
  wire [49:0] full_product;
  wire [17:0] \upstream.datin_pd ;
  wire [16:9] \upstream.datin_pd_lsb[16:9] ;
  wire [8:0] \upstream.datin_pd_lsb[8:0] ;
  wire \upstream.fp16_en ;
  wire \upstream.fp16_en_sync ;
  wire \upstream.fp_mul_a_vld ;
  wire \upstream.fp_mul_b_vld ;
  wire \upstream.fp_mul_rdy ;
  wire \upstream.int16_en_use ;
  reg \upstream.int8_en_f ;
  wire [16:0] \upstream.intp2mul_msb ;
  wire [16:0] \upstream.intp2mul_pd_0 ;
  wire [16:0] \upstream.intp2mul_pd_1 ;
  wire \upstream.mul_fp_vld ;
  wire \upstream.mul_int_load ;
  wire [32:8] \upstream.mul_int_lsb[32:8] ;
  wire [7:0] \upstream.mul_int_lsb[7:0] ;
  wire [24:0] \upstream.mul_int_msb ;
  wire \upstream.mul_int_rdy ;
  wire \upstream.mul_int_rdy_d0 ;
  wire \upstream.mul_int_vld ;
  reg \upstream.mul_int_vld_d0 ;
  wire \upstream.mul_rdy ;
  wire [49:0] \upstream.mul_unit_pd ;
  wire \upstream.mul_unit_rdy ;
  wire \upstream.mul_unit_vld ;
  wire \upstream.mul_vld ;
  wire \upstream.nvdla_core_clk ;
  wire \upstream.nvdla_core_rstn ;
  wire \upstream.nvdla_op_gated_clk_fp16 ;
  wire \upstream.nvdla_op_gated_clk_int ;
  wire [1:0] \upstream.reg2dp_input_data_type ;
  assign \upstream.mul_int_load  = mul_vld & \upstream.mul_int_rdy ;
  assign _02_ = ~ \upstream.mul_int_vld_d0 ;
  assign \upstream.mul_int_rdy  = _02_ | mul_unit_rdy;
  assign \upstream.datin_pd_lsb[8:0]  = \upstream.int8_en_f  ? datin_pd[8:0] : 9'h000;
  always @(posedge nvdla_core_clk, negedge nvdla_core_rstn)
    if (!nvdla_core_rstn) \upstream.int8_en_f  <= 1'h0;
    else \upstream.int8_en_f  <= 1'h1;
  always @(posedge nvdla_core_clk, negedge nvdla_core_rstn)
    if (!nvdla_core_rstn) \upstream.mul_int_vld_d0  <= 1'h0;
    else \upstream.mul_int_vld_d0  <= _01_;
  assign _03_ = mul_unit_rdy ? 1'h0 : \upstream.mul_int_vld_d0 ;
  assign _01_ = _03_ | mul_vld;
  nvdla_cdp_mul_int_pipe_arith nvdla_cdp_mul_int_pipe_arith (
    .intp2mul_pd_0(intp2mul_pd_0),
    .nvdla_core_clk(nvdla_core_clk),
    .nvdla_core_rstn(nvdla_core_rstn),
    .\upstream.datin_pd_lsb[8:0] (\upstream.datin_pd_lsb[8:0] ),
    .\upstream.mul_int_load (\upstream.mul_int_load ),
    .\upstream.mul_int_lsb[7:0] (mul_unit_lsb)
  );
  assign \upstream.datin_pd_lsb[16:9]  = { \upstream.datin_pd_lsb[8:0] [8], \upstream.datin_pd_lsb[8:0] [8], \upstream.datin_pd_lsb[8:0] [8], \upstream.datin_pd_lsb[8:0] [8], \upstream.datin_pd_lsb[8:0] [8], \upstream.datin_pd_lsb[8:0] [8], \upstream.datin_pd_lsb[8:0] [8], \upstream.datin_pd_lsb[8:0] [8] };
  assign \upstream.mul_int_vld  = mul_vld;
  assign \upstream.intp2mul_pd_1  = intp2mul_pd_1;
  assign \upstream.intp2mul_pd_0  = intp2mul_pd_0;
  assign \upstream.fp16_en  = 1'h0;
  assign \upstream.datin_pd  = datin_pd;
  assign \upstream.nvdla_core_rstn  = nvdla_core_rstn;
  assign \upstream.nvdla_op_gated_clk_int  = nvdla_core_clk;
  assign \upstream.nvdla_core_clk  = nvdla_core_clk;
  assign \upstream.mul_unit_rdy  = mul_unit_rdy;
  assign \upstream.mul_vld  = mul_vld;
  assign \upstream.nvdla_op_gated_clk_fp16  = nvdla_core_clk;
  assign \upstream.reg2dp_input_data_type  = 2'h0;
  assign \upstream.mul_rdy  = \upstream.mul_int_rdy ;
  assign \upstream.mul_fp_vld  = 1'h0;
  assign \upstream.mul_unit_pd  = { 25'hxxxxxxx, full_product[24:8], \upstream.mul_int_lsb[7:0]  };
  assign \upstream.mul_unit_vld  = \upstream.mul_int_vld_d0 ;
  assign \upstream.fp16_en_sync  = 1'h0;
  assign \upstream.int16_en_use  = 1'h0;
  assign \upstream.mul_int_rdy_d0  = mul_unit_rdy;
  assign \upstream.mul_int_msb  = 25'hxxxxxxx;
  assign \upstream.mul_int_lsb[32:8] [24:8] = full_product[24:8];
  assign \upstream.intp2mul_msb  = intp2mul_pd_1;
  assign \upstream.fp_mul_a_vld  = 1'h0;
  assign \upstream.fp_mul_b_vld  = 1'h0;
  assign \upstream.fp_mul_rdy  = 1'h1;
  assign { full_product[49:25], full_product[7:0] } = { 25'hxxxxxxx, \upstream.mul_int_lsb[7:0]  };
  assign mul_unit_vld = \upstream.mul_int_vld_d0 ;
  assign mul_unit_lsb = \upstream.mul_int_lsb[7:0] ;
  assign mul_rdy = \upstream.mul_int_rdy ;
endmodule

module nvdla_cdp_mul_int_pipe_arith(nvdla_core_clk, nvdla_core_rstn, intp2mul_pd_0, \upstream.datin_pd_lsb[8:0] , \upstream.mul_int_load , \upstream.mul_int_lsb[7:0] );
  input nvdla_core_clk;
  wire nvdla_core_clk;
  input nvdla_core_rstn;
  wire nvdla_core_rstn;
  input [16:0] intp2mul_pd_0;
  wire [16:0] intp2mul_pd_0;
  input [8:0] \upstream.datin_pd_lsb[8:0] ;
  wire [8:0] \upstream.datin_pd_lsb[8:0] ;
  input \upstream.mul_int_load ;
  wire \upstream.mul_int_load ;
  output [7:0] \upstream.mul_int_lsb[7:0] ;
  wire [7:0] \upstream.mul_int_lsb[7:0] ;

  reg signed [15:0] retimed_intp2mul_pd_0;
  reg signed [8:0] retimed_datin_pd_lsb;

  always @(posedge nvdla_core_clk, negedge nvdla_core_rstn)
    if (!nvdla_core_rstn) begin
      retimed_intp2mul_pd_0 <= 16'sh0000;
      retimed_datin_pd_lsb <= 9'sh000;
    end else if (\upstream.mul_int_load ) begin
      retimed_intp2mul_pd_0 <= $signed(intp2mul_pd_0[15:0]);
      retimed_datin_pd_lsb <= $signed(\upstream.datin_pd_lsb[8:0] );
    end

  assign \upstream.mul_int_lsb[7:0]  =
      $signed(retimed_intp2mul_pd_0) * $signed(retimed_datin_pd_lsb);
endmodule
