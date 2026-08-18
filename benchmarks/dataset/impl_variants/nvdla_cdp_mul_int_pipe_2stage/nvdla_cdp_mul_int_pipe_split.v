/*
 * Two-stage elastic NVDLA integer multiplier implementation.
 *
 * Stage 0 stores the accepted operands. Stage 1 stores the low product bits.
 * Both stages implement ready/valid backpressure, so the block can accept one
 * transaction per cycle while the downstream remains ready.
 */

module nvdla_cdp_mul_int_dataset(
  nvdla_core_clk,
  nvdla_core_rstn,
  datin_pd,
  intp2mul_pd_0,
  intp2mul_pd_1,
  mul_unit_rdy,
  mul_vld,
  mul_rdy,
  mul_unit_lsb,
  mul_unit_vld
);
  input nvdla_core_clk;
  input nvdla_core_rstn;
  input [17:0] datin_pd;
  input [16:0] intp2mul_pd_0;
  input [16:0] intp2mul_pd_1;
  input mul_unit_rdy;
  input mul_vld;
  output mul_rdy;
  output [7:0] mul_unit_lsb;
  output mul_unit_vld;

  reg int8_en_f;
  reg mul_int_vld_d0;
  reg mul_int_vld_d1;
  wire mul_int_rdy_d1;
  wire mul_int_rdy_d0;
  wire mul_int_load_d0;
  wire mul_int_load_d1;
  wire [8:0] datin_pd_lsb;

  assign mul_int_rdy_d1 = ~mul_int_vld_d1 | mul_unit_rdy;
  assign mul_int_rdy_d0 = ~mul_int_vld_d0 | mul_int_rdy_d1;
  assign mul_int_load_d0 = mul_vld & mul_int_rdy_d0;
  assign mul_int_load_d1 = mul_int_vld_d0 & mul_int_rdy_d1;
  assign datin_pd_lsb = int8_en_f ? datin_pd[8:0] : 9'h000;

  always @(posedge nvdla_core_clk, negedge nvdla_core_rstn)
    if (!nvdla_core_rstn)
      int8_en_f <= 1'b0;
    else
      int8_en_f <= 1'b1;

  always @(posedge nvdla_core_clk, negedge nvdla_core_rstn)
    if (!nvdla_core_rstn)
      mul_int_vld_d0 <= 1'b0;
    else if (mul_int_rdy_d0)
      mul_int_vld_d0 <= mul_vld;

  always @(posedge nvdla_core_clk, negedge nvdla_core_rstn)
    if (!nvdla_core_rstn)
      mul_int_vld_d1 <= 1'b0;
    else if (mul_int_rdy_d1)
      mul_int_vld_d1 <= mul_int_vld_d0;

  nvdla_cdp_mul_int_pipe_arith u_arith (
    .nvdla_core_clk(nvdla_core_clk),
    .nvdla_core_rstn(nvdla_core_rstn),
    .intp2mul_pd_0(intp2mul_pd_0),
    .datin_pd_lsb(datin_pd_lsb),
    .mul_int_load_d0(mul_int_load_d0),
    .mul_int_load_d1(mul_int_load_d1),
    .mul_int_lsb(mul_unit_lsb)
  );

  assign mul_rdy = mul_int_rdy_d0;
  assign mul_unit_vld = mul_int_vld_d1;

  wire _unused = &{1'b0, intp2mul_pd_1};
endmodule

module nvdla_cdp_mul_int_pipe_arith(
  nvdla_core_clk,
  nvdla_core_rstn,
  intp2mul_pd_0,
  datin_pd_lsb,
  mul_int_load_d0,
  mul_int_load_d1,
  mul_int_lsb
);
  input nvdla_core_clk;
  input nvdla_core_rstn;
  input [16:0] intp2mul_pd_0;
  input [8:0] datin_pd_lsb;
  input mul_int_load_d0;
  input mul_int_load_d1;
  output [7:0] mul_int_lsb;

  reg signed [15:0] operand_a_d0;
  reg signed [8:0] operand_b_d0;
  reg [7:0] product_d1;

  always @(posedge nvdla_core_clk, negedge nvdla_core_rstn)
    if (!nvdla_core_rstn) begin
      operand_a_d0 <= 16'sh0000;
      operand_b_d0 <= 9'sh000;
      product_d1 <= 8'h00;
    end else begin
      if (mul_int_load_d0) begin
        operand_a_d0 <= $signed(intp2mul_pd_0[15:0]);
        operand_b_d0 <= $signed(datin_pd_lsb);
      end
      if (mul_int_load_d1)
        product_d1 <= $signed(operand_a_d0) * $signed(operand_b_d0);
    end

  assign mul_int_lsb = product_d1;
endmodule
