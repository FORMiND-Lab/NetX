// Close the real mult/div unit's ALU and intermediate-register feedback.
// The adder and slice match ibex_alu's multdiv_sel_i branch. All request,
// timing and downstream-stall controls remain external inputs.
module ibex_closed (
  input logic clk_i, rst_ni, mult_en_i, div_en_i, mult_sel_i, div_sel_i,
  input logic [1:0] operator_i, signed_mode_i,
  input logic [31:0] op_a_i, op_b_i,
  input logic data_ind_timing_i, multdiv_ready_id_i,
  output logic [31:0] multdiv_result_o,
  output logic valid_o
);
  logic [32:0] a, b;
  logic [33:0] sum;
  logic [33:0] imd_q [2], imd_d [2];
  logic [1:0] imd_we;
  assign sum = {1'b0,a} + {1'b0,b};
  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin imd_q[0] <= 0; imd_q[1] <= 0; end
    else begin
      if (imd_we[0]) imd_q[0] <= imd_d[0];
      if (imd_we[1]) imd_q[1] <= imd_d[1];
    end
  end
  ibex_multdiv_slow u_unit (
    .clk_i, .rst_ni, .mult_en_i, .div_en_i, .mult_sel_i, .div_sel_i,
    .operator_i(ibex_pkg::md_op_e'(operator_i)), .signed_mode_i, .op_a_i, .op_b_i,
    .alu_adder_ext_i(sum), .alu_adder_i(sum[32:1]), .equal_to_zero_i(sum[32:1] == 0),
    .data_ind_timing_i, .alu_operand_a_o(a), .alu_operand_b_o(b),
    .imd_val_q_i(imd_q), .imd_val_d_o(imd_d), .imd_val_we_o(imd_we),
    .multdiv_ready_id_i, .multdiv_result_o, .valid_o
  );
endmodule
