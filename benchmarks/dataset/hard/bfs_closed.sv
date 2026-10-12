module bfs_closed(input clk,rst,start,input [63:0] nh0,nh1,ed0,ed1,input [7:0] source,
output ready,output reg done,output reg [63:0] result);
reg [1:0] phase;reg [63:0] a,b,c,d;reg [7:0] s;
wire core_done;wire [63:0] value;
assign ready=phase==0;
bfs_runtime core(.clock(clk),.reset(rst),.start_port(phase==1),.nh0(a),.nh1(b),.ed0(c),.ed1(d),.source(s),.done_port(core_done),.return_port(value));
always @(posedge clk) begin
 if(!rst) begin phase<=0;a<=0;b<=0;c<=0;d<=0;s<=0;done<=0;result<=0;end
 else begin
  done<=0;
  case(phase)
   0:if(start) begin a<=nh0;b<=nh1;c<=ed0;d<=ed1;s<=source;phase<=1;end
   1:phase<=2;
   2:if(core_done) begin result<=value;done<=1;phase<=0;end
   default:phase<=0;
  endcase
 end
end
endmodule
