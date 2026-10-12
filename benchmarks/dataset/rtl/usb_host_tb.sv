module tb;
reg  clk_i=0;
reg  rst_i=0;
reg  cfg_awvalid_i=0;
reg [31:0] cfg_awaddr_i=0;
reg  cfg_wvalid_i=0;
reg [31:0] cfg_wdata_i=0;
reg [3:0] cfg_wstrb_i=0;
reg  cfg_bready_i=0;
reg  cfg_arvalid_i=0;
reg [31:0] cfg_araddr_i=0;
reg  cfg_rready_i=0;
reg [7:0] utmi_data_in_i=0;
reg  utmi_txready_i=0;
reg  utmi_rxvalid_i=0;
reg  utmi_rxactive_i=0;
reg  utmi_rxerror_i=0;
reg [1:0] utmi_linestate_i=0;
wire  cfg_awready_o;
wire  cfg_wready_o;
wire  cfg_bvalid_o;
wire [1:0] cfg_bresp_o;
wire  cfg_arready_o;
wire  cfg_rvalid_o;
wire [31:0] cfg_rdata_o;
wire [1:0] cfg_rresp_o;
wire  intr_o;
wire [7:0] utmi_data_out_o;
wire  utmi_txvalid_o;
wire [1:0] utmi_op_mode_o;
wire [1:0] utmi_xcvrselect_o;
wire  utmi_termselect_o;
wire  utmi_dppulldown_o;
wire  utmi_dmpulldown_o;
usbh_host dut(.clk_i(clk_i),.rst_i(rst_i),.cfg_awvalid_i(cfg_awvalid_i),.cfg_awaddr_i(cfg_awaddr_i),.cfg_wvalid_i(cfg_wvalid_i),.cfg_wdata_i(cfg_wdata_i),.cfg_wstrb_i(cfg_wstrb_i),.cfg_bready_i(cfg_bready_i),.cfg_arvalid_i(cfg_arvalid_i),.cfg_araddr_i(cfg_araddr_i),.cfg_rready_i(cfg_rready_i),.utmi_data_in_i(utmi_data_in_i),.utmi_txready_i(utmi_txready_i),.utmi_rxvalid_i(utmi_rxvalid_i),.utmi_rxactive_i(utmi_rxactive_i),.utmi_rxerror_i(utmi_rxerror_i),.utmi_linestate_i(utmi_linestate_i),.cfg_awready_o(cfg_awready_o),.cfg_wready_o(cfg_wready_o),.cfg_bvalid_o(cfg_bvalid_o),.cfg_bresp_o(cfg_bresp_o),.cfg_arready_o(cfg_arready_o),.cfg_rvalid_o(cfg_rvalid_o),.cfg_rdata_o(cfg_rdata_o),.cfg_rresp_o(cfg_rresp_o),.intr_o(intr_o),.utmi_data_out_o(utmi_data_out_o),.utmi_txvalid_o(utmi_txvalid_o),.utmi_op_mode_o(utmi_op_mode_o),.utmi_xcvrselect_o(utmi_xcvrselect_o),.utmi_termselect_o(utmi_termselect_o),.utmi_dppulldown_o(utmi_dppulldown_o),.utmi_dmpulldown_o(utmi_dmpulldown_o));
always #5 clk_i=~clk_i;
integer count=0;reg [7:0] tx[0:255];reg [31:0] status;integer i;
reg last_tx=0,last_rx=0;integer eop=0;
always @(negedge clk_i) begin
 if((last_tx && !utmi_txvalid_o) || (last_rx && !utmi_rxactive_i)) eop=8;
 last_tx=utmi_txvalid_o;last_rx=utmi_rxactive_i;
 if(eop>0) begin utmi_linestate_i=0;eop=eop-1;end else utmi_linestate_i=1;
end
always @(posedge clk_i) if(utmi_txvalid_o && utmi_txready_i) begin tx[count]=utmi_data_out_o;$display("TX %02x",utmi_data_out_o);count=count+1;end
task wr(input [31:0] addr,input [31:0] data);begin
 @(negedge clk_i);cfg_awaddr_i=addr;cfg_wdata_i=data;cfg_awvalid_i=1;cfg_wvalid_i=1;
 fork
  begin @(posedge clk_i);while(!cfg_awready_o) @(posedge clk_i);@(negedge clk_i);cfg_awvalid_i=0;end
  begin @(posedge clk_i);while(!cfg_wready_o) @(posedge clk_i);@(negedge clk_i);cfg_wvalid_i=0;end
 join
 repeat(4) @(negedge clk_i);
end endtask
task rd(input [31:0] addr,output [31:0] data);begin
 @(negedge clk_i);cfg_araddr_i=addr;cfg_arvalid_i=1;
 @(posedge clk_i);while(!cfg_arready_o) @(posedge clk_i);
 @(negedge clk_i);cfg_arvalid_i=0;
 @(posedge clk_i);while(!cfg_rvalid_o) @(posedge clk_i);data=cfg_rdata_o;
 @(negedge clk_i);
end endtask
task rx(input [7:0] b);begin @(negedge clk_i);utmi_rxactive_i=1;utmi_rxvalid_i=1;utmi_data_in_i=b;end endtask
initial begin #1000000;$fatal(1,"timeout");end
initial begin
 rst_i=1;cfg_bready_i=1;cfg_rready_i=1;cfg_wstrb_i=15;utmi_txready_i=1;utmi_linestate_i=1;
 repeat(6) @(negedge clk_i);rst_i=0;repeat(6)@(negedge clk_i);
 wr(0,32'h68);wr(32'h10,15);
 wr(32'h20,8'h11);wr(32'h20,8'h22);wr(32'h20,8'h33);wr(32'h20,8'h44);
 wr(32'h14,4);wr(32'h18,32'ha0e10200);
 wait(count==10);repeat(12)@(negedge clk_i);rx(8'hd2);@(negedge clk_i);utmi_rxactive_i=0;utmi_rxvalid_i=0;
 repeat(80)@(negedge clk_i);rd(32'h1c,status);$display("OUT_STATUS %08x",status);
 if(status[31:28]!==4'b0001 || status[23:16]!==8'hd2) $fatal(1,"OUT status");
 wr(32'h18,32'he0690200);wait(count==13);repeat(12)@(negedge clk_i);
rx(8'hc3);rx(8'h12);rx(8'h34);rx(8'h56);rx(8'h78);rx(8'h9a);rx(8'h2f);rx(8'hb7);@(negedge clk_i);utmi_rxactive_i=0;utmi_rxvalid_i=0;
 wait(count==14);repeat(80)@(negedge clk_i);rd(32'h1c,status);$display("IN_STATUS %08x",status);
 if(status[31:28]!==4'b0001 || status[15:0]!==5) $fatal(1,"IN status");
rd(32'h20,status);if(status[7:0]!==8'h12) $fatal(1,"payload");
rd(32'h20,status);if(status[7:0]!==8'h34) $fatal(1,"payload");
rd(32'h20,status);if(status[7:0]!==8'h56) $fatal(1,"payload");
rd(32'h20,status);if(status[7:0]!==8'h78) $fatal(1,"payload");
rd(32'h20,status);if(status[7:0]!==8'h9a) $fatal(1,"payload");
wr(32'h18,32'he0690200);wait(count==17);repeat(3000)@(negedge clk_i);rd(32'h1c,status);
$display("TIMEOUT_STATUS %08x",status);if(!status[29]) $fatal(1,"response timeout");
$display("PASS USB");$finish;end endmodule
