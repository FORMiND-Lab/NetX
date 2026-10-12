// Collect a bounded variable-length packet, then emit it under backpressure.
// RETRY adds an externally requested replay with priority over consumption.
module packet #(
  parameter RETRY = 0
)(
  input clk, rst, start, cancel, retry,
  input [2:0] length,
  input [7:0] in_data,
  input in_valid, out_ready,
  output ready, in_ready, out_valid, out_last,
  output [7:0] out_data,
  output reg [15:0] checksum
);
  reg collecting, sending;
  reg [2:0] size;
  reg [1:0] write_ptr, read_ptr;
  reg [7:0] buffer [0:3];
  integer i;
  assign ready = !collecting && !sending;
  assign in_ready = collecting;
  assign out_valid = sending;
  assign out_last = sending && ({1'b0,read_ptr} + 3'd1 == size);
  assign out_data = sending ? buffer[read_ptr] : 8'd0;
  always @(posedge clk) begin
    if (rst) begin
      collecting <= 0; sending <= 0; size <= 0;
      write_ptr <= 0; read_ptr <= 0; checksum <= 0;
      for (i=0; i<4; i=i+1) buffer[i] <= 0;
    end else if (cancel) begin
      collecting <= 0; sending <= 0;
    end else if (start && ready) begin
      collecting <= 1; write_ptr <= 0; read_ptr <= 0; checksum <= 0;
      size <= length == 0 ? 3'd1 : length > 4 ? 3'd4 : length;
    end else begin
      if (collecting && in_valid) begin
        buffer[write_ptr] <= in_data;
        checksum <= checksum + {8'd0,in_data};
        write_ptr <= write_ptr + 1'b1;
        if ({1'b0,write_ptr} + 3'd1 == size) begin
          collecting <= 0; sending <= 1;
        end
      end
      if (sending) begin
        if (RETRY && retry) read_ptr <= 0;
        else if (out_ready) begin
          read_ptr <= read_ptr + 1'b1;
          if (out_last) sending <= 0;
        end
      end
    end
  end
endmodule
