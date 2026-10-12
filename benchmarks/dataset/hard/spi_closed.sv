// Close the upstream command queue/core feedback. No command or data inputs
// are tied off; software reset, backpressure and the queue-full error remain.
module spi_closed (
  input logic clk_i, rst_ni, command_valid_i, en_i,
  input spi_host_cmd_pkg::command_t command_i,
  input logic command_csid_i,
  output logic command_busy_o, error_busy_o,
  output logic [3:0] qd_o,
  input logic [31:0] tx_data_i,
  input logic [3:0] tx_be_i,
  input logic tx_valid_i,
  output logic tx_ready_o, tx_byte_select_full_o,
  output logic [31:0] rx_data_o,
  output logic rx_valid_o,
  input logic rx_ready_i, sw_rst_i,
  output logic sck_o,
  output logic [1:0] csb_o,
  output logic [3:0] sd_o, sd_en_o,
  input logic [3:0] sd_i,
  output logic rx_stall_o, tx_stall_o, active_o
);
  spi_host_cmd_pkg::command_t command;
  logic csid, valid, ready;
  spi_host_command_queue #(.CmdDepth(4), .NumCS(2)) u_queue (
    .clk_i, .rst_ni, .command_i, .command_csid_i, .command_valid_i,
    .command_busy_o, .core_command_o(command), .core_command_csid_o(csid),
    .core_command_valid_o(valid), .core_command_ready_i(ready),
    .qd_o, .error_busy_o, .sw_rst_i
  );
  spi_host_core #(.NumCS(2)) u_core (
    .clk_i, .rst_ni, .command_i(command), .command_csid_i(csid),
    .command_valid_i(valid), .command_ready_o(ready), .en_i,
    .tx_data_i, .tx_be_i, .tx_valid_i, .tx_ready_o, .tx_byte_select_full_o,
    .rx_data_o, .rx_valid_o, .rx_ready_i, .sw_rst_i,
    .sck_o, .csb_o, .sd_o, .sd_en_o, .sd_i,
    .rx_stall_o, .tx_stall_o, .active_o
  );
endmodule
