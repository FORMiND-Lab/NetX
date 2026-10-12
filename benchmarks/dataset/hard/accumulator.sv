// A bounded iterative engine. EARLY_EXIT changes the specified function;
// it is not an equivalence-preserving implementation transformation.
module accumulator #(
  parameter EARLY_EXIT = 0
)(
  input clk, rst, start, pause, cancel, out_ready,
  input [15:0] initial_value, step, limit,
  input [4:0] count,
  output ready, busy,
  output reg out_valid,
  output reg [15:0] result,
  output reg [4:0] iterations
);
  reg active;
  reg [15:0] acc, delta, threshold;
  reg [4:0] remaining;
  wire [16:0] wide_sum = {1'b0, acc} + {1'b0, delta};
  wire [15:0] next_acc = wide_sum[16] ? 16'hffff : wide_sum[15:0];
  assign busy = active;
  assign ready = !active && !out_valid;
  always @(posedge clk) begin
    if (rst) begin
      active <= 0; out_valid <= 0; result <= 0; iterations <= 0;
      acc <= 0; delta <= 0; threshold <= 0; remaining <= 0;
    end else if (cancel) begin
      active <= 0; out_valid <= 0;
    end else begin
      if (out_valid && out_ready) out_valid <= 0;
      if (start && ready) begin
        active <= 1; acc <= initial_value; delta <= step;
        threshold <= limit; remaining <= count == 0 ? 5'd1 : count;
        iterations <= 0;
      end else if (active && !pause) begin
        acc <= next_acc;
        remaining <= remaining - 1'b1;
        iterations <= iterations + 1'b1;
        if (remaining == 1 || (EARLY_EXIT && next_acc >= threshold)) begin
          active <= 0; out_valid <= 1; result <= next_acc;
        end
      end
    end
  end
endmodule
